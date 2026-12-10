"""Regression tests for bounded worker diagnostics; no browser or network access."""
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "deploy/van-browser-core/browser/harness_service.py"
SPEC = importlib.util.spec_from_file_location("harness_failure_diagnostics", SOURCE)
hs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hs)


class FailureDiagnosticsTests(unittest.TestCase):
    def test_known_network_error_and_landing_categories(self):
        d = hs.failure_diagnostic(phase="landing", action_error="BROWSER_HARNESS_TIMEOUT",
                                  landing={"landed_scheme": "https", "landed_source": "document",
                                           "closed": True, "network_error_code": "ERR_TIMED_OUT"})
        self.assertEqual(d["network_error_code"], "ERR_TIMED_OUT")
        self.assertEqual(d["action_error_code"], "BROWSER_HARNESS_TIMEOUT")
        self.assertEqual(d["landed_scheme"], "https")
        self.assertEqual(d["landed_source"], "document")
        self.assertIs(d["page_blanked"], True)
        self.assertEqual(d["worker_source_sha256"], hs.WORKER_SOURCE_SHA256)

    def test_unknown_values_and_page_text_never_exported(self):
        marker = "synthetic-private-page-content"
        d = hs.failure_diagnostic(phase="landing", action_error=marker,
                                  landing={"landed_scheme": marker, "landed_source": marker,
                                           "network_error_code": marker, "url": marker,
                                           "text": marker, "closed": "true"})
        self.assertNotIn(marker, json.dumps(d))
        self.assertEqual(d["action_error_code"], "WORKER_ACTION_FAILED")
        self.assertEqual(d["landed_scheme"], "other")
        self.assertEqual(d["landed_source"], "unknown")
        self.assertIs(d["page_blanked"], False)
        self.assertNotIn("network_error_code", d)

    def test_frozen_guard_refusal_is_not_replaced(self):
        original = hs.WorkerError("NETWORK_WRITE_BLOCKED:POST", 409)
        with patch.object(hs, "_run", side_effect=original), patch.object(hs, "_landing_check") as landing:
            with self.assertRaises(hs.WorkerError) as caught:
                hs._act_then_land("public_research", "", {}, {})
        self.assertIs(caught.exception, original)
        self.assertEqual(caught.exception.status, 409)
        landing.assert_not_called()

    def test_landing_refusal_preserves_original_network_category(self):
        original = hs.WorkerError("BROWSER_HARNESS_REQUEST_FAILED", 502,
                                 diagnostic=hs.failure_diagnostic(phase="actuation", network_error="ERR_CONNECTION_RESET"))
        denied = hs.WorkerError("TASK_SCOPE_LANDED_URL_UNKNOWN", 409)
        with patch.object(hs, "_run", side_effect=original), patch.object(hs, "_landing_check", side_effect=denied):
            with self.assertRaises(hs.WorkerError) as caught:
                hs._act_then_land("public_research", "", {}, {})
        self.assertIs(caught.exception, denied)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.diagnostic["network_error_code"], "ERR_CONNECTION_RESET")
        self.assertEqual(caught.exception.diagnostic["action_error_code"], "BROWSER_HARNESS_REQUEST_FAILED")


if __name__ == "__main__":
    unittest.main()
