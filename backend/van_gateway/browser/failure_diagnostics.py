"""Bounded, non-secret browser failure metadata. Never a verification verdict.

Private worker replies are projected again at the gateway boundary. Free-form
exceptions, URLs, page text, headers and unknown keys cannot enter the task ledger.
"""

from __future__ import annotations

import re
from typing import Any

NETWORK_FAILURE_CODES = frozenset({
    "ERR_ABORTED", "ERR_FAILED", "ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED",
    "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED",
    "ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT", "ERR_ADDRESS_UNREACHABLE",
    "ERR_NETWORK_CHANGED", "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_NO_SUPPORTED_PROXIES", "ERR_CERT_AUTHORITY_INVALID", "ERR_CERT_DATE_INVALID",
    "ERR_CERT_COMMON_NAME_INVALID", "ERR_SSL_PROTOCOL_ERROR", "ERR_SSL_VERSION_OR_CIPHER_MISMATCH",
    "ERR_BLOCKED_BY_CLIENT", "ERR_BLOCKED_BY_RESPONSE", "ERR_UNSAFE_REDIRECT",
    "ERR_TOO_MANY_REDIRECTS", "ERR_INVALID_RESPONSE", "ERR_EMPTY_RESPONSE", "ERR_OTHER",
})
ACTION_FAILURE_CODES = frozenset({
    "BROWSER_HARNESS_TIMEOUT", "BROWSER_HARNESS_REQUEST_FAILED", "BROWSER_HARNESS_RESPONSE_INVALID",
    "BROWSER_HARNESS_RESPONSE_MISSING", "TARGET_MOVED_DURING_ACTUATION", "TARGET_NOT_ACTIVATED",
    "WORKER_ACTION_FAILED",
})
_VOCABULARY = {
    "phase": frozenset({"navigation", "actuation", "landing"}),
    "action_error_code": ACTION_FAILURE_CODES,
    "landed_scheme": frozenset({"http", "https", "about", "chrome-error", "data", "file", "blob", "javascript", "other"}),
    "landed_source": frozenset({"frame", "document", "unknown"}),
    "network_error_code": NETWORK_FAILURE_CODES,
}


def safe_failure_diagnostic(value: Any) -> dict[str, Any] | None:
    """Project a versioned failure; arbitrary payloads cannot add evidence fields."""
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        return None
    phase = value.get("phase")
    if not isinstance(phase, str) or phase not in _VOCABULARY["phase"]:
        return None
    result: dict[str, Any] = {"schema_version": 1}
    for key, allowed in _VOCABULARY.items():
        item = value.get(key)
        if isinstance(item, str) and item in allowed:
            result[key] = item
    if type(value.get("page_blanked")) is bool:
        result["page_blanked"] = value["page_blanked"]
    source = value.get("worker_source_sha256")
    if isinstance(source, str) and re.fullmatch(r"[a-f0-9]{64}", source):
        result["worker_source_sha256"] = source
    return result
