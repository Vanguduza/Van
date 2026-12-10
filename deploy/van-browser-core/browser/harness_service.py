#!/usr/bin/env python3
"""Private VAN Browser Harness HTTP worker.

The worker exposes only the fixed operations required by the gateway Browser Harness
adapter and delegates browser mechanics to browser-harness 0.1.13. It never accepts
Python, JavaScript, raw CDP, shell, helper source, cookies, or literal credentials over
HTTP. Authority remains in VAN Gateway.
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

HARNESS_VERSION = "0.1.13"
SERVICE_VERSION = "van-browser-harness-worker/1"
try:
    WORKER_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
except OSError:
    WORKER_SOURCE_SHA256 = None

# Diagnostics contain categories only. Never retain a URL, header, credential, page
# text or the free-form error returned by Chromium/the harness.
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
FAILURE_SCHEMES = frozenset({"http", "https", "about", "chrome-error", "data", "file", "blob", "javascript"})
ACTION_FAILURE_CODES = frozenset({
    "BROWSER_HARNESS_TIMEOUT", "BROWSER_HARNESS_REQUEST_FAILED", "BROWSER_HARNESS_RESPONSE_INVALID",
    "BROWSER_HARNESS_RESPONSE_MISSING", "TARGET_MOVED_DURING_ACTUATION", "TARGET_NOT_ACTIVATED",
})


def failure_diagnostic(*, phase: str, action_error: str | None = None,
                       landing: Any = None, network_error: Any = None) -> dict[str, Any]:
    """Bounded worker evidence; it never changes the refusal or any guard verdict."""
    result: dict[str, Any] = {"schema_version": 1, "phase": phase,
                              "worker_source_sha256": WORKER_SOURCE_SHA256}
    if action_error is not None:
        result["action_error_code"] = action_error if isinstance(action_error, str) and action_error in ACTION_FAILURE_CODES else "WORKER_ACTION_FAILED"
    if isinstance(landing, dict):
        scheme = landing.get("landed_scheme")
        result["landed_scheme"] = scheme if isinstance(scheme, str) and scheme in FAILURE_SCHEMES else "other"
        source = landing.get("landed_source")
        result["landed_source"] = source if isinstance(source, str) and source in {"frame", "document"} else "unknown"
        result["page_blanked"] = landing.get("closed") is True
        network_error = landing.get("network_error_code") or network_error
    if isinstance(network_error, str) and network_error in NETWORK_FAILURE_CODES:
        result["network_error_code"] = network_error
    return result

MAX_BODY_BYTES = 131072
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SECRET_RE = re.compile(r"^secretref://browser/([A-Za-z0-9._-]{1,128})$")
FILE_RE = re.compile(r"^fileref://downloads/([A-Za-z0-9._-]{1,180})$")

BIND = os.getenv("VAN_HARNESS_BIND", "127.0.0.1")
PORT = int(os.getenv("VAN_HARNESS_PORT", "9141"))
HARNESS_BIN = os.getenv(
    "VAN_BROWSER_HARNESS_BIN",
    "/opt/van-browser-core/runtime/harness-venv/bin/browser-harness",
)
CHROMIUM = os.getenv("VAN_CHROMIUM_EXECUTABLE", "")
PROFILE_ROOT = Path(
    os.getenv("VAN_BROWSER_PROFILE_ROOT", "/var/lib/van-browser-core/profiles")
)
DOWNLOAD_ROOT = Path(
    os.getenv("VAN_BROWSER_DOWNLOAD_ROOT", "/var/lib/van-browser-core/downloads")
)
SECRET_ROOT = Path(
    os.getenv("VAN_BROWSER_SECRET_ROOT", "/var/lib/van-browser-core/secrets")
)
RUNTIME_ROOT = Path(os.getenv("VAN_BROWSER_RUNTIME_ROOT", "/run/van-browser-core"))
#: Review I4 MINOR-A — where the lease fence persists the newest generation per profile.
HARNESS_STATE_ROOT = Path(
    os.getenv("VAN_HARNESS_STATE_ROOT", "/var/lib/van-browser-core/harness-state")
)
#: Review I5 F2 — written by bootstrap.sh when it creates the fence state directory. While it
#: exists, a missing fence manifest means the state was lost (not a first boot): fenced
#: calls are refused rather than the fence silently restarting at "nothing seen".
HARNESS_FENCE_INSTALL_MARKER = Path(
    os.getenv("VAN_HARNESS_FENCE_INSTALL_MARKER", "/etc/van-browser-core/harness-fence-installed")
)
#: Review I5 F3 — the key the gateway MACs each lease fence with (shared with the gateway's
#: VAN_BROWSER_HARNESS_FENCE_KEY_FILE). A file path; the key never appears in env or repo.
HARNESS_FENCE_KEY_FILE = os.getenv("VAN_HARNESS_FENCE_KEY_FILE", "")
#: Owner decision 2026-09-29 §1 — the trust zone this worker was installed into, written by
#: deploy/van-browser-core/bootstrap.sh. Reported, never inferred; the gateway's placement
#: gate refuses production Stagehand unless the zone is van-browser-core.
TRUST_ZONE = os.getenv("VAN_TRUST_ZONE", "")
REQUEST_TIMEOUT_SECONDS = float(
    os.getenv("VAN_BROWSER_WORKER_TIMEOUT_SECONDS", "45")
)
#: Unit G12 (owner answer 2026-09-30 after review I7, "Egress proxy (Recommended)") — the
#: control socket of the zone's egress proxy (deploy/van-browser-core/browser/egress_proxy.py).
#: With a trust zone configured it is required: Chromium does not start without its proxy.
EGRESS_CONTROL_SOCKET = os.getenv("VAN_BROWSER_EGRESS_CONTROL_SOCKET", "")

if BIND not in {"127.0.0.1", "::1", "localhost"}:
    raise SystemExit("browser harness worker refuses a non-loopback bind")


class WorkerError(RuntimeError):
    def __init__(self, code: str, status: int = 400, *, diagnostic: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.diagnostic = diagnostic


def safe_alias(value: Any) -> str:
    alias = str(value or "").strip()
    if not PROFILE_RE.fullmatch(alias):
        raise WorkerError("PROFILE_ALIAS_INVALID", 422)
    return alias


def safe_domain(value: Any) -> str:
    domain = str(value or "").strip().lower().rstrip(".")
    if not domain or len(domain) > 253:
        raise WorkerError("TARGET_DOMAIN_REQUIRED", 422)
    if any(not re.fullmatch(r"[a-z0-9-]{1,63}", part) for part in domain.split(".")):
        raise WorkerError("TARGET_DOMAIN_INVALID", 422)
    return domain


def assert_url_in_domain(url: str, domain: str) -> str:
    """The URL's host, as the browser parses it (review I6 M3: the shared ``_vs_parse``
    below, not ``urlparse``), is the task's domain or a subdomain of it."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise WorkerError("URL_SCHEME_FORBIDDEN", 422)
    parts = _vs_parse(url)
    if parts is None:
        raise WorkerError("URL_INVALID", 422)
    host = parts[1]
    if host != domain and not host.endswith("." + domain):
        raise WorkerError("URL_OUTSIDE_TASK_DOMAIN", 403)
    return url


def safe_child(root: Path, name: str) -> Path:
    root = root.resolve()
    candidate = (root / name).resolve()
    if candidate.parent != root:
        raise WorkerError("REFERENCE_PATH_INVALID", 422)
    return candidate


def resolve_secret(value_ref: Any) -> str:
    match = SECRET_RE.fullmatch(str(value_ref or ""))
    if not match:
        raise WorkerError("SECRET_REFERENCE_REQUIRED", 422)
    path = safe_child(SECRET_ROOT, match.group(1))
    if not path.is_file():
        raise WorkerError("SECRET_REFERENCE_UNAVAILABLE", 409)
    if path.stat().st_size > 16384:
        raise WorkerError("SECRET_REFERENCE_TOO_LARGE", 409)
    return path.read_text(encoding="utf-8").rstrip("\r\n")


def resolve_upload(file_ref: Any) -> Path:
    match = FILE_RE.fullmatch(str(file_ref or ""))
    if not match:
        raise WorkerError("UPLOAD_FILE_REFERENCE_REQUIRED", 422)
    path = safe_child(DOWNLOAD_ROOT, match.group(1))
    if not path.is_file():
        raise WorkerError("UPLOAD_FILE_REFERENCE_UNAVAILABLE", 409)
    return path


def merge_disable_features(flags: list[str] | tuple[str, ...]) -> list[str]:
    """Chromium honours only the *last* ``--disable-features`` (review I7 minor 4): every one is
    merged, in order and without duplicates, into a single flag at the first one's place."""
    out: list[str | None] = []
    features: list[str] = []
    slot: int | None = None
    for flag in flags:
        if flag.startswith("--disable-features="):
            for name in flag.split("=", 1)[1].split(","):
                name = name.strip()
                if name and name not in features:
                    features.append(name)
            if slot is None:
                slot = len(out)
                out.append(None)
            continue
        out.append(flag)
    if slot is not None:
        out[slot] = "--disable-features=" + ",".join(features)
    return [flag for flag in out if flag is not None]


def chromium_argv(profile_dir: Path, extra: tuple[str, ...] = ()) -> list[str]:
    """The Harness-owned Chromium's command line — the one place it is assembled.

    ``extra`` is for launch flags a later change adds in code (an egress proxy's
    ``--proxy-server``, for example); a ``--disable-features`` among them is merged, never
    appended, so it cannot switch the guard's features back on."""
    flags = [
        "--headless=new",
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=0",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-dev-shm-usage",
        "--disable-background-networking",
        "--disable-component-update",
        # Network-effect guard (unit G9c): keepalive requests and shared workers otherwise
        # escape CDP Fetch interception.
        *NETWORK_GUARD_CHROMIUM_FLAGS,
        *extra,
    ]
    return [CHROMIUM, *merge_disable_features(flags), "about:blank"]


class ChromeSession:
    def __init__(self, alias: str) -> None:
        self.alias = alias
        self.profile_dir = safe_child(PROFILE_ROOT, alias)
        self.runtime_dir = safe_child(RUNTIME_ROOT, alias)
        self.process: subprocess.Popen[str] | None = None
        self.cdp_url: str | None = None
        self.lock = threading.RLock()

    def ensure(self) -> str:
        with self.lock:
            if self.process is not None and self.process.poll() is None and self.cdp_url:
                self._publish_cdp()
                return self.cdp_url
            if not CHROMIUM or not Path(CHROMIUM).is_file():
                raise WorkerError("CHROMIUM_EXECUTABLE_UNAVAILABLE", 503)
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.runtime_dir, 0o750)  # review I8 MINOR-4: see _publish_cdp
            # Retain the current sandbox and give Chromium private writable XDG paths.
            chrome_paths = {
                "XDG_CONFIG_HOME": self.profile_dir / "xdg-config",
                "XDG_DATA_HOME": self.profile_dir / "xdg-data",
                "XDG_CACHE_HOME": self.runtime_dir / "xdg-cache",
            }
            for directory in chrome_paths.values():
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(directory, 0o700)
            chrome_env = {
                **os.environ,
                **{key: str(directory) for key, directory in chrome_paths.items()},
            }
            active = self.profile_dir / "DevToolsActivePort"
            active.unlink(missing_ok=True)
            self.process = subprocess.Popen(
                chromium_argv(self.profile_dir, extra=egress_proxy_flags(self.alias)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                env=chrome_env,
            )
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise WorkerError("CHROMIUM_START_FAILED", 503)
                if active.is_file():
                    lines = active.read_text(encoding="utf-8").splitlines()
                    if lines and lines[0].isdigit():
                        self.cdp_url = f"http://127.0.0.1:{int(lines[0])}"
                        self._publish_cdp()
                        return self.cdp_url
                time.sleep(0.1)
            self.stop()
            raise WorkerError("CHROMIUM_START_TIMEOUT", 503)

    def _publish_cdp(self) -> None:
        if not self.cdp_url or self.process is None:
            return
        target = self.runtime_dir / "cdp-endpoint.json"
        tmp = self.runtime_dir / ".cdp-endpoint.json.tmp"
        tmp.write_text(
            json.dumps(
                {
                    "profile_alias": self.alias,
                    "cdp_url": self.cdp_url,
                    "pid": self.process.pid,
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        # Review I8 MINOR-4: readable by group van-browser, where the Stagehand user (its own uid,
        # without the fence key or the proxy's control socket) finds the CDP endpoint.
        os.chmod(tmp, 0o640)
        os.replace(tmp, target)

    def stop(self) -> None:
        with self.lock:
            proc, self.process = self.process, None
            self.cdp_url = None
            (self.runtime_dir / "cdp-endpoint.json").unlink(missing_ok=True)
            if proc is None or proc.poll() is not None:
                return
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)


class BrowserPool:
    def __init__(self) -> None:
        self.sessions: dict[str, ChromeSession] = {}
        self.lock = threading.RLock()

    def get(self, alias: str) -> ChromeSession:
        with self.lock:
            return self.sessions.setdefault(alias, ChromeSession(alias))

    def close(self) -> None:
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            session.stop()


POOL = BrowserPool()
atexit.register(POOL.close)


def harness_env(alias: str, cdp_url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    runtime = safe_child(RUNTIME_ROOT, alias)
    paths = {
        "BH_HOME": runtime / "harness-home",
        "BH_RUNTIME_DIR": runtime / "harness-runtime",
        "BH_TMP_DIR": runtime / "harness-tmp",
        "BH_AGENT_WORKSPACE": runtime / "fixed-agent-workspace",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        **{key: str(value) for key, value in paths.items()},
        "BU_NAME": f"van_{alias}",
        "BU_CDP_URL": cdp_url,
        "BH_DOMAIN_SKILLS": "0",
        "BH_OPEN_LIVE_URL": "0",
        "BH_TAB_MARKER": "0",
    }
    if extra:
        env.update(extra)
    return env


def run_harness(alias: str, script: str, extra: dict[str, str] | None = None) -> Any:
    if not Path(HARNESS_BIN).is_file():
        raise WorkerError("BROWSER_HARNESS_EXECUTABLE_UNAVAILABLE", 503)
    session = POOL.get(alias)
    cdp_url = session.ensure()
    with session.lock:
        try:
            completed = subprocess.run(
                [HARNESS_BIN],
                input=script,
                text=True,
                capture_output=True,
                env=harness_env(alias, cdp_url, extra),
                timeout=REQUEST_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkerError("BROWSER_HARNESS_TIMEOUT", 504) from exc
    if completed.returncode != 0:
        raise WorkerError("BROWSER_HARNESS_REQUEST_FAILED", 502)
    marker = "__VAN_JSON__"
    for line in reversed(completed.stdout.splitlines()):
        if line.startswith(marker):
            try:
                return json.loads(line[len(marker):])
            except json.JSONDecodeError as exc:
                raise WorkerError("BROWSER_HARNESS_RESPONSE_INVALID", 502) from exc
    raise WorkerError("BROWSER_HARNESS_RESPONSE_MISSING", 502)


# --------------------------------------------------------------------- element reporting
#
# Review I4 root cause: page_info returned no ``elements``, so the gateway's
# HarnessTargetResolver resolved nothing, the router's lane 1 classified on locator words
# alone and B2 (jev_eligibility) denied every page. The Harness now reports a bounded list of
# interactive and landmark elements, computed in the page (the same Chromium the Harness acts
# on) by ELEMENTS_JS below, then re-bounded and re-redacted here by sanitize_elements().
#
# Element shape (one dict per element; unit G5a's classifier and the gateway adapters read it):
#   locator       CSS selector the Harness executes back verbatim (/click, /fill, /describe);
#                 verified in-page to match exactly this element. Stable forms first:
#                 #id, tag[data-testid=...], tag[name=...], then an nth-of-type path.
#   locator_kind  "id" | "test_id" | "name" | "path" ("given" from /describe)
#   role          explicit role attribute, else the implicit ARIA role of the tag
#   name          accessible name (aria-labelledby > aria-label > label/alt/value-of-button >
#                 contents for name-from-content roles > title > placeholder)
#   description   aria-describedby text, else a title not already used as the name
#   attributes    {id, name, type, class, role, href, action, formaction, aria-label, title,
#                 alt, target, data-*}; href/action/formaction keep origin+path and query
#                 *names* only; data-* values under a sensitive name are "[REDACTED]"
#   type, autocomplete, placeholder, inputmode, maxlength (int|None), pattern, hidden (bool)
#   tag, landmark (bool), disabled (bool), checked (bool|None), sensitive (bool),
#   value_present (bool)
# Review I5 (unit G6a) — what the element *shows* and *does*, not only its accessible name:
#   text          the visible text content, its own field (MAJOR-1): aria-hidden text, text
#                 in an open shadow root, img alt and button-like input values included;
#                 for a form field, its label text. Never a field's value or contenteditable
#                 contents. Classified by the gateway like the name, and a name-from-content
#                 role whose name differs from its text is A4.
#   media         img alt/src/srcset file names, background-image file names, CSS ::before/
#                 ::after content, svg title/desc, descendant aria-label/title (MAJOR-5)
#   effective_type el.type (a <button> with no type is "submit")
#   submits       the element submits a form when activated (MAJOR-4)
#   form          {action, method, formaction, formmethod, target, id, name} of the form
#                 owner (origin+path and query names only), or None
#   frame         the element is an iframe/frame/object/embed (never a resolved target)
#   occluded      /describe only: the hit test at its centre lands on something else
#   shadow_host   /describe only: it hosts a shadow root (open or closed)
# /describe also returns ``binding`` {backend_node_id, digest}: the CDP backendNodeId of the
# very node described and a digest of what was classified. /click, /press and /fill act on
# that node (never a re-queried selector) and refuse when it is gone, changed, not the node
# at the click point, or outside the task scope (MAJOR-2, owner decision 2026-09-30).
#
# Redaction: no element ever carries a ``value``. Input, textarea, select and contenteditable
# contents are never read into a name or description (a textarea's text is its value). Every
# field B2 would treat as sensitive (type=password; autocomplete cc-*, *-password,
# one-time-code; a name/id/label/placeholder naming a password, PIN, OTP, card, CVC, IBAN,
# account or sort code) is marked ``sensitive``; whether any field holds a value is reported
# only as the boolean ``value_present``. No cookie or storage content is read: page_info
# reports ``cookies_present`` and ``authenticated`` as booleans or None (unknown) only.

MAX_ELEMENTS = 200
#: Review I5: each element now also reports text, media, form and effective type.
MAX_ELEMENTS_BYTES = 98304
MAX_ELEMENT_TEXT = 256
MAX_LOCATOR_LEN = 1024
MAX_ELEMENT_ATTRIBUTES = 32
REDACTED = "[REDACTED]"
ELEMENT_STRING_KEYS = (
    "locator", "locator_kind", "role", "name", "description", "type", "autocomplete",
    "placeholder", "inputmode", "pattern", "tag", "text", "effective_type",
)
ELEMENT_BOOL_KEYS = ("hidden", "landmark", "disabled", "sensitive", "value_present", "submits", "frame")
#: Review I5 — the element's form owner, reported as these string keys only.
ELEMENT_FORM_KEYS = ("action", "method", "formaction", "formmethod", "target", "id", "name")
MAX_ELEMENT_MEDIA = 16
ATTRIBUTE_NAME_RE = re.compile(r"^(?:id|name|type|class|role|href|action|formaction|aria-label|title|alt|target|data-[a-z0-9_.:-]{1,48})$")
SENSITIVE_NAME_RE = re.compile(
    r"pass(?:word|code|phrase)?|pwd|secret|token|otp|one[-_ ]?time|2fa|mfa|\bpin\b|cvv|cvc|csc|"
    r"security[-_ ]?code|card|cc[-_]?(?:num|number|exp|csc|name)|iban|sort[-_ ]?code|routing|"
    r"account[-_ ]?(?:no|num|number)|acct|ssn|social[-_ ]?security|passport|expiry|"
    r"auth|session|csrf|xsrf|api[-_ ]?key|private[-_ ]?key|credential",
    re.IGNORECASE,
)

#: Review I5 E1 — the Python half of the value redaction (the page script also compares with
#: the page's field values, which never leave the page). Digit-heavy values (6+ digits: card,
#: account, phone, SSN) and token-like runs are redacted from data-*, aria-label/title/alt
#: copies and URL path segments.
_TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9_\-+/=.~%]{16,}")
_PROTOCOL_ONLY_RE = re.compile(r"^[a-z][a-z0-9+.-]*:$")
VALUE_REDACTED_ATTRIBUTES = frozenset({"aria-label", "title", "alt"})
URL_ATTRIBUTES = frozenset({"href", "action", "formaction"})


def secret_like(value: str) -> bool:
    if sum(ch.isdigit() for ch in value) >= 6:
        return True
    for run in _TOKEN_RUN_RE.findall(value):
        if len(run) >= 32 or (re.search(r"\d", run) and re.search(r"[A-Za-z]", run)):
            return True
    return False


_DIGIT_RUN_RE = re.compile(r"\d[\d \-./]*\d")


def mask_digit_runs(value: str) -> str:
    """Replace a run carrying 6+ digits (a card or account number in a title copied into a
    description) and leave the words around it."""
    return _DIGIT_RUN_RE.sub(lambda m: REDACTED if sum(c.isdigit() for c in m.group()) >= 6 else m.group(), value)


def redact_url(value: str) -> str:
    """origin + path (secret-like segments replaced) + query *names*; never values."""
    from urllib.parse import unquote, urlsplit

    if _PROTOCOL_ONLY_RE.fullmatch(value):
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return REDACTED
    if parts.scheme and parts.scheme not in {"http", "https"}:
        return f"{parts.scheme}:"
    origin = ""
    if parts.netloc:
        host = parts.hostname or ""
        origin = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    segments = []
    for segment in parts.path.split("/"):
        decoded = unquote(segment)
        segments.append(REDACTED if segment and (secret_like(decoded) or len(decoded) >= 32) else segment)
    names = [item.split("=", 1)[0] for item in parts.query.split("&") if item]
    return _clip(origin + "/".join(segments) + ("?" + "&".join(names) if names else ""))


def mask_secret_runs(value: str) -> str:
    """Integration G8 — mask_digit_runs plus token-like runs (the secret_like rules), words kept.

    Applied to the G6a fields that carry page text (``text``, ``media``, the form owner's
    names). The gateway reads a masked text/media entry as A4 (action_risk ``R11``)."""
    value = mask_digit_runs(value)
    return _TOKEN_RUN_RE.sub(
        lambda m: REDACTED if len(m.group()) >= 32 or (re.search(r"\d", m.group()) and re.search(r"[A-Za-z]", m.group())) else m.group(),
        value,
    )


#: el.type values the Harness reports as ``effective_type`` (a page can redefine el.type).
EFFECTIVE_TYPES = frozenset({
    "button", "checkbox", "color", "date", "datetime-local", "email", "file", "hidden", "image",
    "month", "number", "password", "radio", "range", "reset", "search", "select-multiple",
    "select-one", "submit", "tel", "text", "textarea", "time", "url", "week",
})
FORM_METHODS = frozenset({"get", "post", "dialog", "other"})


def sanitize_form(form: Any) -> dict[str, str] | None:
    if not isinstance(form, dict):
        return None
    out = {k: _clip(form.get(k) if isinstance(form.get(k), str) else "") for k in ELEMENT_FORM_KEYS}
    for key in ("action", "formaction"):
        out[key] = redact_url(out[key]) if out[key] else ""
    for key in ("method", "formmethod"):
        out[key] = out[key].lower() if out[key].lower() in FORM_METHODS else ("other" if out[key] else "")
    for key in ("target", "id", "name"):
        out[key] = mask_secret_runs(out[key])
    return out


def sanitize_attribute(name: str, value: str) -> str:
    if name in URL_ATTRIBUTES:
        return redact_url(value)
    if name.startswith("data-"):
        return REDACTED if SENSITIVE_NAME_RE.search(name) or secret_like(value) else _clip(value)
    if name in VALUE_REDACTED_ATTRIBUTES and secret_like(value):
        return REDACTED
    return _clip(value)


ELEMENTS_JS = r"""
(async (mode, target) => {
  const MAX = 200, MAX_BYTES = 92000, TEXT = 256, SCAN = 3000;
  const SENSITIVE = /pass(word|code|phrase)?|pwd|secret|token|otp|one[-_ ]?time|2fa|mfa|\bpin\b|cvv|cvc|csc|security[-_ ]?code|card|cc[-_]?(num|number|exp|csc|name)|iban|sort[-_ ]?code|routing|account[-_ ]?(no|num|number)|acct|ssn|social[-_ ]?security|passport|expiry|auth|session|csrf|xsrf|api[-_ ]?key|private[-_ ]?key|credential/i;
  const SENSITIVE_AUTOCOMPLETE = /^(cc-|current-password|new-password|one-time-code)/;
  const SIGN_OUT = /^\s*(sign|log)[\s-]?out\b|^\s*logout\b/i;
  const INTERACTIVE = 'a[href],button,input:not([type="hidden" i]),select,textarea,summary,[role],[contenteditable=""],[contenteditable="true" i],[tabindex]:not([tabindex="-1"]),[onclick]';
  const LANDMARK_SEL = 'nav,main,header,footer,aside,form,section[aria-label],section[aria-labelledby],dialog';
  const ROLE_INTERACTIVE = new Set(['button','link','textbox','searchbox','combobox','checkbox','radio','tab','menuitem','menuitemcheckbox','menuitemradio','option','listbox','switch','slider','spinbutton','treeitem','gridcell','generic']);
  const ROLE_LANDMARK = new Set(['navigation','main','banner','contentinfo','complementary','form','region','search','dialog','alertdialog']);
  const NAME_FROM_CONTENT = new Set(['button','link','menuitem','menuitemcheckbox','menuitemradio','tab','option','checkbox','radio','switch','treeitem','gridcell','heading','tooltip']);
  const SKIP_TEXT = new Set(['SCRIPT','STYLE','NOSCRIPT','TEXTAREA','SELECT','OPTION','INPUT','TEMPLATE']);
  const clip = (s) => { s = String(s == null ? '' : s).replace(/\s+/g, ' ').trim(); return s.length > TEXT ? s.slice(0, TEXT) : s; };
  // Review I5 E1 — values a page mirrors out of its fields (data-value, data-pan...) or carries
  // as secrets (card numbers, reset tokens) are redacted wherever an attribute or URL path
  // would otherwise report them. Field values are read only to compare; never reported.
  const VALUELESS = new Set(['button', 'submit', 'reset', 'image', 'checkbox', 'radio', 'file', 'color', 'range']);
  const digitsOf = (v) => String(v).replace(/\D+/g, '');
  const FIELD_VALUES = (() => {
    const out = [];
    try {
      for (const f of document.querySelectorAll('input,textarea,select,[contenteditable=""],[contenteditable="true" i]')) {
        if (out.length >= 400) break;
        const tag = f.localName, type = (f.getAttribute('type') || '').toLowerCase();
        if (tag === 'input' && VALUELESS.has(type)) continue;
        const vals = [];
        try { vals.push(f.isContentEditable && tag !== 'input' && tag !== 'textarea' ? f.textContent : f.value); } catch (e) { /* unreadable */ }
        vals.push(f.getAttribute('value'));
        for (let v of vals) { v = String(v == null ? '' : v).trim(); if (v.length >= 3) out.push(v.toLowerCase()); }
      }
    } catch (e) { /* no fields */ }
    return out;
  })();
  function secretLike(v) {
    v = String(v == null ? '' : v);
    if (digitsOf(v).length >= 6) return true;
    for (const run of v.match(/[A-Za-z0-9_\-+\/=.~%]{16,}/g) || []) {
      if (run.length >= 32 || (/\d/.test(run) && /[A-Za-z]/.test(run))) return true;
    }
    const low = v.toLowerCase().trim(), dv = digitsOf(v);
    for (const f of FIELD_VALUES) {
      if (low === f || (f.length >= 4 && low.includes(f))) return true;
      const df = digitsOf(f);
      if (df.length >= 4 && dv.includes(df)) return true;
    }
    return false;
  }
  // Integration G8 — G6b's E1 redaction extended to the G6a fields that carry page text
  // (text, media, the form owner's names): a card/account digit run, a token-like run or a
  // field's value is replaced where it appears, and the words around it are kept. The
  // gateway treats a redacted text/media entry as A4 (R11), so a redaction can never hide
  // a risk word from the classifier.
  const DIGIT_RUN = /\d[\d \-.\/]*\d/g;
  const TOKEN_RUN = /[A-Za-z0-9_\-+\/=.~%]{16,}/g;
  const reEsc = (v) => v.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  function maskSecrets(v) {
    let s = String(v == null ? '' : v);
    if (!s) return s;
    s = s.replace(DIGIT_RUN, (m) => digitsOf(m).length >= 6 ? '[REDACTED]' : m);
    s = s.replace(TOKEN_RUN, (m) => (m.length >= 32 || (/\d/.test(m) && /[A-Za-z]/.test(m))) ? '[REDACTED]' : m);
    for (const f of FIELD_VALUES) {
      if (f.length < 4) continue;
      s = s.replace(new RegExp(reEsc(f), 'gi'), '[REDACTED]');
    }
    return s;
  }
  const esc = (s) => (window.CSS && CSS.escape) ? CSS.escape(s) : String(s).replace(/[^a-zA-Z0-9_-]/g, (c) => '\\' + c);
  const unique = (sel, el) => { try { const n = document.querySelectorAll(sel); return n.length === 1 && n[0] === el; } catch (e) { return false; } };
  function locatorFor(el) {
    if (el.id) { const s = '#' + esc(el.id); if (unique(s, el)) return [s, 'id']; }
    for (const a of ['data-testid', 'data-test', 'data-qa', 'data-cy']) {
      const v = el.getAttribute(a);
      if (v) { const s = el.localName + '[' + a + '="' + esc(v) + '"]'; if (unique(s, el)) return [s, 'test_id']; }
    }
    const nm = el.getAttribute('name');
    if (nm) { const s = el.localName + '[name="' + esc(nm) + '"]'; if (unique(s, el)) return [s, 'name']; }
    const parts = []; let n = el;
    while (n && n.nodeType === 1 && n !== document.documentElement) {
      if (n !== el && n.id && unique('#' + esc(n.id), n)) { parts.unshift('#' + esc(n.id)); n = null; break; }
      let i = 1, s = n; while ((s = s.previousElementSibling)) if (s.localName === n.localName) i++;
      parts.unshift(n.localName + ':nth-of-type(' + i + ')');
      n = n.parentElement;
    }
    if (n === document.documentElement) parts.unshift('html');
    const s = parts.join(' > ');
    return unique(s, el) ? [s, 'path'] : [null, null];
  }
  function implicitRole(el) {
    const tag = el.localName, type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'a' || tag === 'area') return el.hasAttribute('href') ? 'link' : 'generic';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'input') {
      if (['button', 'submit', 'reset', 'image', 'file', 'color'].includes(type)) return 'button';
      if (type === 'checkbox') return 'checkbox';
      if (type === 'radio') return 'radio';
      if (type === 'range') return 'slider';
      if (type === 'number') return 'spinbutton';
      if (type === 'search') return el.hasAttribute('list') ? 'combobox' : 'searchbox';
      return el.hasAttribute('list') ? 'combobox' : 'textbox';
    }
    if (tag === 'select') return (el.multiple || el.size > 1) ? 'listbox' : 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'nav') return 'navigation';
    if (tag === 'main') return 'main';
    if (tag === 'aside') return 'complementary';
    if (tag === 'form') return 'form';
    if (tag === 'section') return 'region';
    if (tag === 'dialog') return 'dialog';
    if (tag === 'header' || tag === 'footer') {
      if (el.closest('article,aside,main,nav,section') && el.closest('article,aside,main,nav,section') !== el) return 'generic';
      return tag === 'header' ? 'banner' : 'contentinfo';
    }
    if (el.isContentEditable) return 'textbox';
    return 'generic';
  }
  function roleOf(el) {
    const r = (el.getAttribute('role') || '').trim().toLowerCase().split(/\s+/)[0];
    return r || implicitRole(el);
  }
  function textOf(node, depth) {
    if (!node || depth > 12) return '';
    if (node.nodeType === 3) return node.nodeValue || '';
    if (node.nodeType !== 1) return '';
    if (SKIP_TEXT.has(node.tagName) || node.isContentEditable) {
      if (node.tagName === 'INPUT') {
        const t = (node.getAttribute('type') || '').toLowerCase();
        if (['button', 'submit', 'reset'].includes(t)) return ' ' + (node.getAttribute('value') || '') + ' ';
        if (t === 'image') return ' ' + (node.getAttribute('alt') || '') + ' ';
      }
      return ' ';
    }
    if (node.getAttribute('aria-hidden') === 'true') return '';
    if (node.tagName === 'IMG') return ' ' + (node.getAttribute('alt') || '') + ' ';
    let out = '';
    for (const c of node.childNodes) { out += textOf(c, depth + 1); if (out.length > TEXT * 2) break; }
    return out;
  }
  // Review I5 MAJOR-1/-5 — what the element shows: text content (aria-hidden and open
  // shadow content included, field values and contenteditable contents never), and the
  // file names / alt text of the images it renders.
  function rawText(node, depth) {
    if (!node || depth > 12) return '';
    if (node.nodeType === 3) return node.nodeValue || '';
    if (node.nodeType === 11) { let o = ''; for (const c of node.childNodes) { o += rawText(c, depth + 1); if (o.length > TEXT * 2) break; } return o; }
    if (node.nodeType !== 1) return '';
    const tag = node.tagName;
    // OUTPUT: its content is its value (review I5 probe OUTVAL; integration G8).
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'OPTION' || tag === 'OUTPUT') return ' ';
    if (tag === 'INPUT') {
      const t = (node.getAttribute('type') || '').toLowerCase();
      if (['button', 'submit', 'reset'].includes(t)) return ' ' + (node.getAttribute('value') || (t === 'submit' ? 'Submit' : t === 'reset' ? 'Reset' : '')) + ' ';
      if (t === 'image') return ' ' + (node.getAttribute('alt') || '') + ' ';
      return ' ';
    }
    if (node.isContentEditable) return ' ';
    // An ARIA field's content is its value (integration G8): never a container's text either.
    if (FIELD_ROLES.has((node.getAttribute('role') || '').trim().toLowerCase().split(/\s+/)[0])) return ' ';
    if (tag === 'IMG') return ' ' + (node.getAttribute('alt') || '') + ' ';
    let out = '';
    const kids = node.shadowRoot ? [node.shadowRoot, ...node.childNodes] : node.childNodes;
    for (const c of kids) { out += rawText(c, depth + 1); if (out.length > TEXT * 2) break; }
    return out;
  }
  // An ARIA field (role textbox/searchbox/spinbutton/combobox) shows its value as its text
  // content: rawText() reads it as nothing, on its own or inside a container (integration G8,
  // E1 x MAJOR-1).
  const FIELD_ROLES = new Set(['textbox', 'searchbox', 'spinbutton', 'combobox']);
  function isFieldEl(el) {
    const tag = el.localName, t = (el.getAttribute('type') || '').toLowerCase();
    return (tag === 'input' && !['button', 'submit', 'reset', 'image'].includes(t)) || tag === 'textarea' || tag === 'select' || el.isContentEditable;
  }
  function contentText(el) {
    if (isFieldEl(el)) return clip(maskSecrets(el.labels && el.labels.length ? Array.from(el.labels).map((l) => rawText(l, 0)).join(' ') : ''));
    return clip(maskSecrets(String(rawText(el, 0)).replace(/\s+/g, ' ').trim()));
  }
  function fileName(u) {
    try {
      if (/^\s*data:/i.test(u)) return 'data-url';
      const x = new URL(u, location.href);
      const seg = x.pathname.split('/').filter(Boolean).pop() || x.hostname;
      try { return clip(decodeURIComponent(seg)); } catch (e) { return clip(seg); }
    } catch (e) { return clip(String(u).slice(-64)); }
  }
  function cssNames(node, pseudo) {
    const out = [];
    try {
      const cs = getComputedStyle(node, pseudo);
      (cs.backgroundImage || '').replace(/url\(\s*(['"]?)(.*?)\1\s*\)/g, (m, q, u) => { out.push(fileName(u)); return m; });
      if (pseudo) { const c = cs.content || ''; if (c && c !== 'none' && c !== 'normal') out.push(clip(c.replace(/^["']|["']$/g, ''))); }
    } catch (e) { /* unreadable style: nothing */ }
    return out;
  }
  function mediaOf(el) {
    const out = []; let seen = 0;
    const visit = (node, depth) => {
      if (!node || depth > 8 || seen > 60 || out.length >= 32) return;
      if (node.nodeType === 11) { for (const c of node.children) visit(c, depth + 1); return; }
      if (node.nodeType !== 1) return;
      seen++;
      const tag = node.localName;
      if (tag === 'img' || (tag === 'input' && (node.getAttribute('type') || '').toLowerCase() === 'image')) {
        const alt = node.getAttribute('alt'); if (alt) out.push(clip(alt));
        const src = node.getAttribute('src'); if (src) out.push(fileName(src));
        const set = node.getAttribute('srcset');
        if (set) set.split(',').forEach((part) => { const u = part.trim().split(/\s+/)[0]; if (u) out.push(fileName(u)); });
      }
      if ((tag === 'title' || tag === 'desc') && node.namespaceURI === 'http://www.w3.org/2000/svg') out.push(clip(node.textContent));
      if (tag === 'use') { const h = node.getAttribute('href') || node.getAttribute('xlink:href'); if (h) out.push(fileName(h)); }
      if (node !== el) {
        const al = node.getAttribute('aria-label'); if (al) out.push(clip(al));
        const ti = node.getAttribute('title'); if (ti) out.push(clip(ti));
      }
      for (const pseudo of [null, '::before', '::after']) out.push(...cssNames(node, pseudo));
      if (node.shadowRoot) visit(node.shadowRoot, depth + 1);
      for (const c of node.children) visit(c, depth + 1);
    };
    visit(el, 0);
    return Array.from(new Set(out.filter(Boolean).map((m) => clip(maskSecrets(m))))).slice(0, 16);
  }
  const FRAME_TAGS = new Set(['iframe', 'frame', 'object', 'embed', 'portal', 'fencedframe']);
  // Review I5 MAJOR-4 — the element's effective type and what activating it submits.
  function submitsOf(el) {
    const tag = el.localName, t = String(el.type || '').toLowerCase();
    return !!el.form && ((tag === 'button' && t === 'submit') || (tag === 'input' && (t === 'submit' || t === 'image')));
  }
  // Only the enumerated values are reported (a page can put anything in these attributes, or
  // redefine el.type): anything else is ''.
  const FORM_METHODS = new Set(['get', 'post', 'dialog']);
  const formMethod = (v) => { v = String(v || '').trim().toLowerCase(); return FORM_METHODS.has(v) ? v : (v ? 'other' : ''); };
  const EFFECTIVE_TYPES = new Set(__EFFECTIVE_TYPES__);
  const effectiveType = (el) => { let t = ''; try { t = String(el.type || '').toLowerCase(); } catch (e) { t = ''; } return EFFECTIVE_TYPES.has(t) ? t : ''; };
  function formOf(el) {
    const f = el.form;
    if (!f || typeof HTMLFormElement === 'undefined' || !(f instanceof HTMLFormElement)) return null;
    const attr = (n, a) => HTMLElement.prototype.getAttribute.call(n, a);
    const abs = (v) => { try { return new URL(v == null ? location.href : v, document.baseURI).href; } catch (e) { return ''; } };
    const sub = submitsOf(el);
    return {
      action: safeUrl(abs(attr(f, 'action'))), method: formMethod(attr(f, 'method') || 'get'),
      formaction: sub && el.hasAttribute('formaction') ? safeUrl(abs(el.getAttribute('formaction'))) : '',
      formmethod: sub ? formMethod(el.getAttribute('formmethod') || '') : '',
      target: clip(maskSecrets(attr(f, 'target') || '')), id: clip(maskSecrets(attr(f, 'id') || '')), name: clip(maskSecrets(attr(f, 'name') || '')),
    };
  }
  const byIds = (el, attr) => (el.getAttribute(attr) || '').split(/\s+/).filter(Boolean).map((id) => {
    const r = document.getElementById(id); return r ? (r.getAttribute('aria-label') || textOf(r, 0)) : '';
  }).join(' ');
  function nameOf(el, role) {
    let n = clip(byIds(el, 'aria-labelledby')); if (n) return [n, false];
    n = clip(el.getAttribute('aria-label')); if (n) return [n, false];
    const tag = el.localName, type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && ['button', 'submit', 'reset'].includes(type)) {
      n = clip(el.getAttribute('value') || (type === 'submit' ? 'Submit' : type === 'reset' ? 'Reset' : '')); if (n) return [n, false];
    }
    if (tag === 'input' && type === 'image') { n = clip(el.getAttribute('alt')); if (n) return [n, false]; }
    if (el.labels && el.labels.length) { n = clip(Array.from(el.labels).map((l) => textOf(l, 0)).join(' ')); if (n) return [n, false]; }
    if (tag === 'fieldset') { const lg = el.querySelector('legend'); n = clip(lg ? textOf(lg, 0) : ''); if (n) return [n, false]; }
    if ((NAME_FROM_CONTENT.has(role) || tag === 'button' || tag === 'a' || tag === 'summary') && !el.isContentEditable) {
      n = clip(textOf(el, 0)); if (n) return [n, false];
    }
    n = clip(el.getAttribute('title')); if (n) return [n, true];
    n = clip(el.getAttribute('placeholder')); if (n) return [n, false];
    return ['', false];
  }
  function isHidden(el) {
    if (el.closest('[hidden],[aria-hidden="true"],[inert]')) return true;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse' || parseFloat(cs.opacity) === 0) return true;
    if (typeof el.checkVisibility === 'function' && !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return true;
    const r = el.getBoundingClientRect();
    return !(r.width > 0 && r.height > 0);
  }
  function safeUrl(raw) {
    if (!raw) return '';
    try {
      const u = new URL(raw, location.href);
      if (!/^https?:$/.test(u.protocol)) return clip(u.protocol);
      const keys = Array.from(u.searchParams.keys());
      // Review I5 E1 — a path segment that is a token, a long identifier or a field's value
      // (/reset/tok_9f8e7d6c5b4a/confirm) is replaced; query values are already dropped.
      const path = u.pathname.split('/').map((seg) => {
        let d = seg; try { d = decodeURIComponent(seg); } catch (e) { /* keep raw */ }
        return seg && (secretLike(d) || d.length >= 32) ? '[REDACTED]' : seg;
      }).join('/');
      return clip(u.origin + path + (keys.length ? '?' + keys.join('&') : ''));
    } catch (e) { return ''; }
  }
  function attrsOf(el) {
    const out = {}; let data = 0;
    for (const a of ['id', 'name', 'type', 'class', 'role', 'aria-label', 'title', 'alt', 'target']) {
      const v = el.getAttribute(a);
      if (v != null && v !== '') out[a] = (['aria-label', 'title', 'alt'].includes(a) && secretLike(v)) ? '[REDACTED]' : clip(v);
    }
    for (const a of ['href', 'action', 'formaction']) { const v = el.getAttribute(a); if (v) out[a] = safeUrl(v); }
    for (const a of el.attributes) {
      if (!a.name.startsWith('data-') || data >= 16) continue;
      data++;
      out[a.name] = (SENSITIVE.test(a.name) || secretLike(a.value)) ? '[REDACTED]' : clip(a.value);
    }
    return out;
  }
  function describe(el, given) {
    const [locator, kind] = given ? [given, 'given'] : locatorFor(el);
    if (!locator) return null;
    const role = roleOf(el);
    // Review I6 m3 — the accessible name and description are masked like the visible text
    // (a token or account number in link text never leaves the page as a label).
    const [rawName, titleUsed] = nameOf(el, role);
    const name = clip(maskSecrets(rawName));
    let description = clip(byIds(el, 'aria-describedby'));
    if (!description && !titleUsed) description = clip(el.getAttribute('title'));
    description = clip(maskSecrets(description));
    const tag = el.localName, type = (el.getAttribute('type') || (tag === 'input' ? 'text' : '')).toLowerCase();
    const autocomplete = clip((el.getAttribute('autocomplete') || '').toLowerCase());
    const placeholder = clip(el.getAttribute('placeholder'));
    const ml = parseInt(el.getAttribute('maxlength') || '', 10);
    const isField = tag === 'input' || tag === 'textarea' || tag === 'select' || el.isContentEditable;
    const valueless = tag === 'input' && ['button', 'submit', 'reset', 'image', 'checkbox', 'radio'].includes(type);
    let valuePresent = false;
    if (isField && !valueless) {
      try {
        if (tag === 'select') valuePresent = el.selectedIndex >= 0 && !!el.value;
        else if (el.isContentEditable && tag !== 'input' && tag !== 'textarea') valuePresent = (el.textContent || '').trim().length > 0;
        else valuePresent = String(el.value || '').length > 0;
      } catch (e) { valuePresent = true; }
    }
    const sensitive = isField && !valueless && (
      type === 'password' || SENSITIVE_AUTOCOMPLETE.test(autocomplete) ||
      SENSITIVE.test([el.getAttribute('name'), el.id, name, placeholder, autocomplete, el.getAttribute('aria-label')].filter(Boolean).join(' '))
    );
    const isCtl = ['button', 'input', 'select', 'textarea'].includes(tag);
    return {
      locator, locator_kind: kind, role, name, description,
      text: contentText(el), media: mediaOf(el),
      effective_type: isCtl ? effectiveType(el) : '',
      submits: submitsOf(el), form: formOf(el), frame: FRAME_TAGS.has(tag),
      attributes: attrsOf(el), type, autocomplete, placeholder,
      inputmode: clip((el.getAttribute('inputmode') || '').toLowerCase()),
      maxlength: Number.isFinite(ml) && ml >= 0 ? ml : null,
      pattern: clip(el.getAttribute('pattern')),
      hidden: isHidden(el), tag, landmark: ROLE_LANDMARK.has(role),
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      checked: (type === 'checkbox' || type === 'radio') ? !!el.checked : null,
      sensitive: !!sensitive, value_present: !!valuePresent,
    };
  }
  if (mode === 'element') {
    // Review I5 MAJOR-2 — the node itself (CDP-bound, ``this`` of Runtime.callFunctionOn),
    // never a re-queried selector. ``_box`` is the centre the Harness hit-tests and clicks.
    if (!target || !target.isConnected) return { element: null };
    const d = describe(target, '(bound)');
    const r = target.getBoundingClientRect();
    d._box = { x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height,
               in_viewport: r.width > 0 && r.height > 0 && r.left + r.width / 2 >= 0 && r.top + r.height / 2 >= 0 &&
                            r.left + r.width / 2 < innerWidth && r.top + r.height / 2 < innerHeight };
    d._url = String(location.href);
    return { element: d };
  }
  if (mode === 'describe') {
    let matches = 0, el = null;
    try { const all = document.querySelectorAll(target); matches = all.length; el = all[0] || null; } catch (e) { return { error: 'LOCATOR_INVALID' }; }
    if (!el) return { element: null, matches: 0 };
    // The element the Harness would act on for this locator (querySelector's first match),
    // reported under the locator exactly as given.
    return { element: describe(el, target), matches };
  }
  const seen = new Set(), visible = [], landmarks = [], hidden = [];
  let scanned = 0, signOut = false;
  const cands = document.querySelectorAll(INTERACTIVE + ',' + LANDMARK_SEL + ',[role]');
  for (const el of cands) {
    if (scanned++ >= SCAN) break;
    if (seen.has(el)) continue; seen.add(el);
    const role = roleOf(el);
    const isLandmark = ROLE_LANDMARK.has(role);
    const explicit = el.hasAttribute('role');
    if (explicit && !isLandmark && !ROLE_INTERACTIVE.has(role)) continue;
    if (role === 'region' && !el.hasAttribute('aria-label') && !el.hasAttribute('aria-labelledby')) continue;
    const d = describe(el);
    if (!d) continue;
    if (!d.hidden && (d.role === 'button' || d.role === 'link' || d.role === 'menuitem') && SIGN_OUT.test(d.name)) signOut = true;
    (d.hidden ? hidden : isLandmark ? landmarks : visible).push(d);
  }
  const out = []; let bytes = 2, truncated = cands.length > SCAN;
  for (const d of visible.concat(landmarks, hidden)) {
    const size = JSON.stringify(d).length + 1;
    if (out.length >= MAX || bytes + size > MAX_BYTES) { truncated = true; break; }
    out.push(d); bytes += size;
  }
  let storage = null;
  try { storage = (localStorage.length || 0) + (sessionStorage.length || 0); } catch (e) { storage = null; }
  let idb = null;
  try { if (indexedDB && indexedDB.databases) { idb = (await indexedDB.databases()).length; } } catch (e) { idb = null; }
  let docCookie = null;
  try { docCookie = document.cookie.length > 0; } catch (e) { docCookie = null; }
  return {
    elements: out, elements_total: visible.length + landmarks.length + hidden.length,
    elements_truncated: truncated, sign_out_control: signOut,
    storage_entries: storage, indexeddb_databases: idb, document_cookie_present: docCookie,
  };
})
""".replace("__EFFECTIVE_TYPES__", json.dumps(sorted(EFFECTIVE_TYPES)))


def elements_expression(mode: str, target: str | None = None) -> str:
    """The in-page expression for ``mode`` ("list" | "describe"); ``target`` is data only."""
    return ELEMENTS_JS.strip() + "(" + json.dumps(mode) + "," + json.dumps(target) + ")"


def _clip(value: Any, limit: int = MAX_ELEMENT_TEXT) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text[:limit]


def sanitize_element(raw: Any) -> dict[str, Any] | None:
    """Re-bound one in-page element record to the published shape.

    Defence in depth: the page script already omits values, but a page can redefine DOM
    built-ins, so nothing here trusts it. Unknown keys (``value`` above all) are dropped,
    strings are clipped, and attribute names are whitelisted.
    """
    if not isinstance(raw, dict):
        return None
    locator = raw.get("locator")
    if not isinstance(locator, str) or not locator or len(locator) > MAX_LOCATOR_LEN:
        return None
    out: dict[str, Any] = {}
    for key in ELEMENT_STRING_KEYS:
        value = raw.get(key)
        out[key] = value if key == "locator" else _clip(value if isinstance(value, str) else "")
    # Review I5 E1 / I6 m3 — the accessible name and the description (a title used as the
    # description can carry a card number) are masked like the visible text: digit runs and
    # token-like runs, words kept.
    out["name"] = mask_secret_runs(out["name"])
    out["description"] = mask_secret_runs(out["description"])
    for key in ELEMENT_BOOL_KEYS:
        out[key] = raw.get(key) is True
    # Unknown visibility is hidden: the gateway refuses to act on a hidden target.
    out["hidden"] = raw.get("hidden") is not False
    checked = raw.get("checked")
    out["checked"] = checked if isinstance(checked, bool) else None
    maxlength = raw.get("maxlength")
    out["maxlength"] = maxlength if isinstance(maxlength, int) and not isinstance(maxlength, bool) and maxlength >= 0 else None
    attributes: dict[str, str] = {}
    raw_attributes = raw.get("attributes")
    if isinstance(raw_attributes, dict):
        for name, value in raw_attributes.items():
            if len(attributes) >= MAX_ELEMENT_ATTRIBUTES:
                break
            if not isinstance(name, str) or not ATTRIBUTE_NAME_RE.fullmatch(name) or not isinstance(value, str):
                continue
            attributes[name] = sanitize_attribute(name, value)
    out["attributes"] = attributes
    media = raw.get("media")
    out["media"] = [mask_secret_runs(_clip(m)) for m in media if isinstance(m, str) and m.strip()][:MAX_ELEMENT_MEDIA] if isinstance(media, list) else []
    out["form"] = sanitize_form(raw.get("form"))
    # Integration G8 — G6b's E1 redaction on the G6a fields: visible text is masked like the
    # description, and effective_type is one of the enumerated el.type values or "".
    out["text"] = mask_secret_runs(out["text"])
    if out["effective_type"] not in EFFECTIVE_TYPES:
        out["effective_type"] = ""
    if out["type"] == "password" or out["autocomplete"].startswith(("cc-", "current-password", "new-password", "one-time-code")):
        out["sensitive"] = True
    return out


def sanitize_elements(raw: Any) -> tuple[list[dict[str, Any]], bool]:
    """Bound the list to MAX_ELEMENTS entries and MAX_ELEMENTS_BYTES of JSON."""
    out: list[dict[str, Any]] = []
    truncated = False
    size = 2
    for item in raw if isinstance(raw, list) else ():
        element = sanitize_element(item)
        if element is None:
            continue
        cost = len(json.dumps(element, separators=(",", ":"), ensure_ascii=False)) + 1
        if len(out) >= MAX_ELEMENTS or size + cost > MAX_ELEMENTS_BYTES:
            truncated = True
            break
        out.append(element)
        size += cost
    return out, truncated


def tri_state(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def session_facts(snapshot: dict[str, Any], identity: str, cookies: bool | None) -> dict[str, Any]:
    """``authenticated`` / ``cookies_present`` as booleans or None — never contents.

    ``authenticated`` is True on positive evidence (an account-identity marker, a visible
    sign-out control). It is False only when the profile demonstrably holds no session state
    for the page: no cookie for the site on any path or sibling host (CDP, HttpOnly
    included), no local/session storage entry, no IndexedDB database and no other origin
    storage in use, all read over CDP (review I5 E2). Anything else is None (unknown), which
    B2 treats as signed in.
    """
    doc_cookie = tri_state(snapshot.get("document_cookie_present"))
    if cookies is None and doc_cookie is True:
        cookies = True
    elif cookies is False and doc_cookie is True:
        cookies = True
    if identity:
        authenticated, basis = True, "IDENTITY_MARKER"
    elif snapshot.get("sign_out_control") is True:
        authenticated, basis = True, "SIGN_OUT_CONTROL"
    elif (
        cookies is False
        and snapshot.get("storage_entries") == 0
        and snapshot.get("indexeddb_databases") == 0
        and snapshot.get("storage_usage_bytes", 0) == 0
    ):
        authenticated, basis = False, "NO_SESSION_STATE"
    else:
        authenticated, basis = None, "UNKNOWN"
    return {"authenticated": authenticated, "cookies_present": cookies, "authentication_basis": basis}


# --------------------------------------------------------------------- binding + task scope
#
# Review I5 MAJOR-2 / owner decision 2026-09-30. Shared, verbatim, by this module and by the
# fixed scripts below (which run inside browser-harness and cannot import this module):
#   _van_digest(el)        digest of the fields the gateway classifies; /describe returns it in
#                          ``binding`` and /click, /press, /fill refuse when the bound node no
#                          longer produces it (TARGET_CHANGED)
#   _van_scope_violation   the task-scope rule of backend/van_gateway/browser/task_scope.py:
#                          the shared ``_vs_*`` block (WHATWG URL normalisation, origin exact,
#                          path prefix on a segment boundary; review I6 M3), byte-identical in
#                          both files; the gateway sends the task's scope with every action and
#                          the Harness re-checks the page at the moment it acts and where the
#                          browser lands after it
#   _van_frame_url         the committed main-frame URL over CDP (never page JS)
#   _van_world             a CDP isolated world for the describe/bind scripts
VAN_HELPERS_PY = r"""
import hashlib as _vh_hashlib, json as _vh_json

def _van_digest(el):
    el = el or {}
    keep = {k: el.get(k) for k in ("role", "name", "text", "media", "description", "type",
                                     "effective_type", "tag", "form", "submits", "frame")}
    attrs = dict(el.get("attributes") or {})
    attrs.pop("class", None)
    keep["attributes"] = attrs
    return _vh_hashlib.sha256(_vh_json.dumps(keep, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

# --- VAN shared URL scope rule: begin (review I6 M3) ---
# Byte-identical in backend/van_gateway/browser/task_scope.py and in the Harness helpers
# (deploy/van-browser-core/browser/harness_service.py VAN_HELPERS_PY): tests/contracts
# pins that, and both sides run backend/tests/fixtures/task_scope/url_vectors.v1.json.
# A URL is parsed the way the WHATWG URL parser parses an http(s) URL (the parser the
# browser uses), so the check sees the page the browser will load: tab/newline removed,
# C0/space trimmed, scheme and host lower-cased, host percent-decoded, a trailing host dot
# dropped, the default port dropped, userinfo ignored, backslash read as slash, and full
# dot segments (including %2E forms) removed. Other encoded dots stay encoded. What the rule does
# not model exactly (IPv6, non-ASCII hosts, other than two slashes after the scheme) is
# not parsed: it is out of scope (fail closed). A path whose segment percent-decodes to a
# slash, a backslash, a NUL or a dot segment is ambiguous (a server may decode it before
# resolving): also out of scope.
import re as _vs_re
from urllib.parse import unquote as _vs_unquote

_VS_TRIM = "".join(chr(_c) for _c in range(0x21))
_VS_DOT = (".", "%2e")
_VS_DOTDOT = ("..", ".%2e", "%2e.", "%2e%2e")
_VS_PATH_ENCODE = frozenset(' "<>`{}')
_VS_SCHEME = _vs_re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")
_VS_HOST = _vs_re.compile(r"[a-z0-9\-]+(?:\.[a-z0-9\-]+)*")


def _vs_path(path):
    path = path.replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path
    encoded = []
    for ch in path:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch in _VS_PATH_ENCODE:
            encoded.append("%%%02X" % code)
        elif code > 0x7E:
            encoded.extend("%%%02X" % b for b in ch.encode("utf-8"))
        else:
            encoded.append(ch)
    # WHATWG recognises encoded dots only when the whole segment is a dot segment.
    # Preserve all other percent-encoded bytes as Chromium does.
    segments = "".join(encoded).split("/")[1:]
    out = []
    for i, seg in enumerate(segments):
        last = i == len(segments) - 1
        low = seg.lower()
        if low in _VS_DOTDOT:
            if out:
                out.pop()
            if last:
                out.append("")
        elif low in _VS_DOT:
            if last:
                out.append("")
        else:
            out.append(seg)
    return "/" + "/".join(out)


def _vs_authority(scheme, rest):
    end = len(rest)
    for i, ch in enumerate(rest):
        if ch in "/\\?#":
            end = i
            break
    hostport, tail = rest[:end].rsplit("@", 1)[-1], rest[end:]
    if hostport.startswith("["):
        return None
    host, _sep, port = hostport.partition(":")
    try:
        host = _vs_unquote(host, errors="strict").lower()
    except UnicodeDecodeError:
        return None
    if host.endswith("."):
        host = host[:-1]
    if not host or not _VS_HOST.fullmatch(host):
        return None
    if port:
        if not _vs_re.fullmatch(r"[0-9]+", port) or int(port) > 65535:
            return None
        port = int(port)
        if port == {"http": 80, "https": 443}[scheme]:
            port = None
    else:
        port = None
    return (scheme, host, port, _vs_path(_vs_re.split(r"[?#]", tail, maxsplit=1)[0] or "/"))


def _vs_parse(raw, base=None):
    # (scheme, host, port|None, path) of an http(s) URL, resolved against ``base``; None
    # when it is not an http(s) URL this rule parses exactly.
    s = "" if raw is None else str(raw)
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return None
    s = s.strip(_VS_TRIM).replace("\t", "").replace("\n", "").replace("\r", "")
    m = _VS_SCHEME.match(s)
    if m:
        scheme = m.group(1).lower()
        rest = s[m.end():]
        if scheme not in ("http", "https") or len(rest) - len(rest.lstrip("/\\")) != 2:
            return None
        return _vs_authority(scheme, rest[2:])
    b = base if isinstance(base, tuple) else (_vs_parse(base) if base is not None else None)
    if b is None:
        return None
    lead = len(s) - len(s.lstrip("/\\"))
    if lead >= 2:
        return _vs_authority(b[0], s[2:]) if lead == 2 else None
    rel = _vs_re.split(r"[?#]", s, maxsplit=1)[0]
    if lead == 1:
        path = rel
    elif rel == "":
        path = b[3]
    else:
        path = b[3][: b[3].rfind("/") + 1] + rel
    return (b[0], b[1], b[2], _vs_path(path))


def _vs_origin(parts):
    return parts[0] + "://" + parts[1] + ("" if parts[2] is None else ":" + str(parts[2]))


def _vs_ambiguous(path):
    for seg in path.split("/"):
        if "%" not in seg:
            continue
        try:
            decoded = _vs_unquote(seg, errors="strict")
        except UnicodeDecodeError:
            return True
        if "/" in decoded or "\\" in decoded or "\x00" in decoded or decoded in (".", ".."):
            return True
    return False


def _vs_normal_prefix(prefix):
    # A recorded path prefix is used only when it is already in normal form.
    if not isinstance(prefix, str) or not prefix.startswith("/"):
        return False
    parts = _vs_parse("http://h" + prefix)
    return parts is not None and parts[3] == prefix and not _vs_ambiguous(prefix)


def _vs_scope_violation(entries, url, what="PAGE", base=None):
    # None when ``url`` (resolved against ``base``) is inside one of ``entries``
    # ({"origin", "path_prefix"} dicts); otherwise the typed reason.
    if not isinstance(entries, (list, tuple)) or not entries:
        return "TASK_SCOPE_MISSING"
    raw = "" if url is None else str(url)
    if not raw.strip(_VS_TRIM):
        return "TASK_SCOPE_" + what + "_URL_UNKNOWN"
    parts = _vs_parse(raw, base)
    if parts is None:
        m = _VS_SCHEME.match(raw.strip(_VS_TRIM).replace("\t", "").replace("\n", "").replace("\r", ""))
        if m and m.group(1).lower() not in ("http", "https"):
            return "TASK_SCOPE_" + what + "_URL_NOT_HTTP"
        return "TASK_SCOPE_" + what + "_URL_INVALID"
    if _vs_ambiguous(parts[3]):
        return "TASK_SCOPE_" + what + "_PATH_AMBIGUOUS"
    origin, path, same_origin = _vs_origin(parts), parts[3], False
    for entry in entries:
        entry_origin = entry.get("origin") if isinstance(entry, dict) else None
        declared = _vs_parse(entry_origin) if isinstance(entry_origin, str) else None
        if declared is None or declared[3] != "/" or _vs_origin(declared) != origin:
            continue
        same_origin = True
        prefix = entry.get("path_prefix")
        if not prefix:
            return None
        if not _vs_normal_prefix(prefix):
            continue
        if path.startswith(prefix) if prefix.endswith("/") else (path == prefix or path.startswith(prefix + "/")):
            return None
    return "TASK_SCOPE_" + what + ("_PATH_OUTSIDE" if same_origin else "_ORIGIN_OUTSIDE")
# --- VAN shared URL scope rule: end ---


def _van_scope_violation(scope, url, what="PAGE"):
    entries = scope.get("entries") if isinstance(scope, dict) else None
    return _vs_scope_violation(entries, url, what)

def _van_frame_url():
    # Review I6 M3 — the main frame's committed URL as the browser reports it over CDP;
    # never page JS (a page can shadow what its own scripts read).
    try:
        frame = ((cdp("Page.getFrameTree") or {}).get("frameTree") or {}).get("frame") or {}
    except Exception:
        return ""
    return str(frame.get("url") or "") + str(frame.get("urlFragment") or "")

def _van_world():
    # Review I6 M3 — a CDP isolated world on the main frame. The element-describe script,
    # the hit test and the bound-node checks run there, so page-poisoned built-ins
    # (window.URL, Element.prototype.getAttribute, querySelector, activeElement...) cannot
    # make them report something other than what the DOM holds.
    frame = cdp("Page.getFrameTree")["frameTree"]["frame"]
    return cdp("Page.createIsolatedWorld", frameId=frame["id"], worldName="van-harness-describe",
               grantUniveralAccess=False)["executionContextId"]

def _van_hit_object(bound_object_id, backend_node_id, context_id):
    # Chromium can report generated ::before/::after content with no JS parent link.
    # Only fresh CDP ownership of THIS bound node may normalize that hit to self;
    # overlays, nested controls, frames and shadow descendants keep the ordinary test.
    if type(backend_node_id) is not int or backend_node_id <= 0:
        raise ValueError("invalid hit backend node")
    node = cdp("DOM.describeNode", objectId=bound_object_id, depth=0)["node"]
    for pseudo in node.get("pseudoElements") or []:
        if (isinstance(pseudo, dict) and pseudo.get("pseudoType") in ("before", "after")
                and type(pseudo.get("backendNodeId")) is int
                and pseudo["backendNodeId"] == backend_node_id):
            return bound_object_id
    return cdp("DOM.resolveNode", backendNodeId=backend_node_id,
               executionContextId=context_id)["object"]["objectId"]
"""
exec(compile(VAN_HELPERS_PY, "<van-helpers>", "exec"))  # noqa: S102 - the fixed helper source above

#: Interactive nodes a click must not pass through on its way from the hit node up to the
#: bound element (a wrapper whose centre is a pay button is not "the wrapper").
INTERACTIVE_SELECTOR = (
    'a[href],area[href],button,input,select,textarea,summary,label,[role=button],[role=link],'
    '[role=checkbox],[role=radio],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],'
    '[role=tab],[role=option],[role=switch],[role=treeitem],[role=gridcell],[onclick],'
    '[tabindex]:not([tabindex="-1"]),[contenteditable=""],[contenteditable="true" i],iframe,frame,object,embed'
)

#: this = the bound element, hit = the node at the click point (DOM.getNodeForLocation, which
#: pierces open and closed shadow roots). Walks the composed tree from the hit node up.
HIT_FN = r"""function (hit) {
  const INTER = __INTER__;
  let n = hit; if (n && n.nodeType === 3) n = n.parentNode;
  if (n === this) return 'SELF';
  let crossed = false;
  while (n) {
    if (n === this) return crossed ? 'INTERACTIVE_DESCENDANT' : 'DESCENDANT';
    if (n.nodeType === 1 && n.matches && n.matches(INTER)) crossed = true;
    n = n.parentNode || n.host || null;
  }
  return 'OTHER';
}""".replace("__INTER__", json.dumps(INTERACTIVE_SELECTOR))

#: this = the bound element. Installs window-capture listeners for the duration of the
#: actuation: any pointer/mouse/click/key/submit event whose composed path does not reach the
#: bound element (without passing another interactive node) is cancelled before the page sees
#: it — the element swapped, moved or was overlaid between the hit test and the click. A
#: submit counts only when the bound element is its submitter (or, for a field, its form).
GUARD_FN = r"""function () {
  const el = this, INTER = __INTER__, blocked = [], seen = [];
  const isField = (n) => { const t = (n.getAttribute('type') || '').toLowerCase(), g = n.localName;
    return (g === 'input' && !['button', 'submit', 'reset', 'image'].includes(t)) || g === 'textarea' || g === 'select' || n.isContentEditable; };
  const within = (path) => {
    const i = path.indexOf(el); if (i < 0) return false;
    for (let k = 0; k < i; k++) { const n = path[k]; if (n.nodeType === 1 && n.matches && n.matches(INTER)) return false; }
    return true;
  };
  const on = (e) => {
    if (e.type === 'submit') {
      if (e.submitter === el || (el.form && e.target === el.form && isField(el))) { seen.push('submit'); return; }
    } else if (within(e.composedPath())) { seen.push(e.type); return; }
    const t = e.composedPath()[0];
    blocked.push(e.type + ':' + ((t && (t.id || t.localName)) || '?'));
    e.preventDefault(); e.stopImmediatePropagation();
  };
  // keyup is not guarded: after Tab it fires, legitimately, on the element focus moved to.
  const types = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'auxclick', 'dblclick',
                 'keydown', 'keypress', 'submit'];
  types.forEach((t) => window.addEventListener(t, on, true));
  return { finish() { types.forEach((t) => window.removeEventListener(t, on, true)); return { blocked, seen }; } };
}""".replace("__INTER__", json.dumps(INTERACTIVE_SELECTOR))

#: The focused element, through open shadow roots (a closed one stops at its host, which is
#: then an unresolved target).
FOCUS_JS = r"""(() => { let a = document.activeElement; while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement; return a || document.body; })()"""

#: Script prologue: bind a CDP node, re-describe it, and refuse with a typed code.
BOUND_PROLOGUE_PY = r"""
import json, os
__VAN_HELPERS__
_ELEMENT_FN = "function(){ return (" + __ELEMENTS_JS__ + ")('element', this); }"
_PREP_FN = "function(){ if (!this.isConnected) return {element: null}; try { this.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'}); } catch (e) {} return (" + __ELEMENTS_JS__ + ")('element', this); }"

class _VanRefused(Exception):
    pass

def _van_call(object_id, fn, args=None, by_value=True):
    r = cdp("Runtime.callFunctionOn", objectId=object_id, functionDeclaration=fn,
            arguments=args or [], awaitPromise=True, returnByValue=by_value)
    if r.get("exceptionDetails"):
        raise _VanRefused("TARGET_SCRIPT_FAILED")
    return r.get("result") or {}

_VAN_CTX = []

def _van_bind(binding, scope):
    if not isinstance(binding, dict) or not isinstance(binding.get("backend_node_id"), int) or not binding.get("digest"):
        raise _VanRefused("TARGET_BINDING_REQUIRED")
    if not isinstance(scope, dict) or not scope.get("entries"):
        raise _VanRefused("TASK_SCOPE_REQUIRED")
    info = page_info()
    if "dialog" in info:
        raise _VanRefused("PAGE_DIALOG_OPEN")
    # Review I6 M3: the node is re-described in a CDP isolated world (as /describe did), and
    # the page is judged by the main frame's committed URL over CDP.
    try:
        ctx = _van_world()
        _VAN_CTX[:] = [ctx]
        obj = cdp("DOM.resolveNode", backendNodeId=int(binding["backend_node_id"]), executionContextId=ctx)["object"]["objectId"]
    except Exception:
        raise _VanRefused("TARGET_BINDING_LOST")
    el = (_van_call(obj, _PREP_FN).get("value") or {}).get("element")
    if not isinstance(el, dict):
        raise _VanRefused("TARGET_BINDING_LOST")
    # Review I7 minor 6: judged by the committed frame URL and by the document's last
    # cross-document commit (a replaceState() into the scope does not move the document).
    violation = _van_page_violation(scope)
    if violation:
        raise _VanRefused(violation)
    if _van_digest(el) != binding["digest"]:
        raise _VanRefused("TARGET_CHANGED")
    if el.get("hidden"):
        raise _VanRefused("TARGET_HIDDEN")
    return obj, el

def _van_hit(obj, el):
    box = el.get("_box") or {}
    if not box.get("in_viewport") or box.get("w", 0) <= 0 or box.get("h", 0) <= 0:
        raise _VanRefused("TARGET_NOT_VISIBLE")
    x, y = float(box["x"]), float(box["y"])
    try:
        at = cdp("DOM.getNodeForLocation", x=int(x), y=int(y), includeUserAgentShadowDOM=False)
        hit = _van_hit_object(obj, at["backendNodeId"], _VAN_CTX[0])
    except Exception:
        raise _VanRefused("TARGET_HIT_TEST_FAILED")
    verdict = _van_call(obj, __HIT_FN__, [{"objectId": hit}]).get("value")
    if verdict not in ("SELF", "DESCENDANT"):
        raise _VanRefused("TARGET_NOT_HIT:" + str(verdict))
    return x, y

def _van_guard(obj):
    return _van_call(obj, __GUARD_FN__, by_value=False).get("objectId")

def _van_finish(guard):
    try:
        out = _van_call(guard, "function(){ return this.finish(); }").get("value") or {}
    except Exception:
        # The page navigated during the actuation (the guard's context is gone). A blocked
        # event is cancelled, so a navigation means the bound element's activation ran.
        return {"blocked": [], "seen": [], "navigated": True}
    if out.get("blocked"):
        raise _VanRefused("TARGET_MOVED_DURING_ACTUATION:" + ",".join(out["blocked"][:4]))
    return out

def _van_finish_after_net(guard, net):
    # The network verdict outranks the event guard's: a blocked write is what the owner
    # must see, and the event guard's listeners are removed either way.
    try:
        done = _van_finish(guard)
    except _VanRefused:
        _van_net_verdict(net)
        raise
    _van_net_verdict(net)
    return done

def _van_emit(payload):
    print("__VAN_JSON__" + json.dumps(payload))
"""

# --------------------------------------------------------------------- network-effect guard
#
# Owner decision 2026-09-30 (answer to review I6 M4, "Network-effect guard"): a page can move
# money inside a JavaScript handler behind any label ("Next", "Go"), and no check before the
# click can see it. So the Harness intercepts the page's network requests and fails every
# *write* unless the task is admitted as mutating; a blocked write goes to the owner (lane 4,
# ``NETWORK_WRITE_BLOCKED:<kind>``).
#
# Unit G11 (review I7 MAJOR-1) — the guard lives as long as the task's page lease, not as long
# as one action. Before G11 it was enabled around each action and disabled ~1.8 s later, and a
# write the page issued after that (a 2.5 s or 6 s timer, a retry after the block, a service
# worker's or dedicated worker's delayed fetch, a popup's timer) reached the server. Now:
#
#   * The first fenced call of a lease starts the guard; every later script of that lease
#     (actions, reads, the landing check) adopts it, and between calls the worker's guard
#     thread (``NetGuardRegistry``) keeps servicing it: it answers paused requests every
#     ``NETGUARD_TICK_SECONDS`` while the profile is idle. Interception (page, browser-target,
#     out-of-process iframe, service-worker and worker sessions) is never disabled while the
#     lease holds the profile. A request nobody answers stays paused (measured by G9c: it never
#     reaches the server), so a lost tick fails closed.
#   * Outside an action window every write is failed. Inside a task admitted as mutating, only
#     writes inside the task scope pass, and only during an action window (the input dispatch,
#     its settle, and the landing check that follows it).
#   * Any blocked write, a detected WebSocket, or a guard that stopped being trustworthy
#     freezes the page before anything is handed to the owner: popups and other tabs are
#     closed, the origin's service workers are unregistered and stopped, and the main frame is
#     navigated to about:blank (which ends its timers and dedicated workers). The lease then
#     refuses every further action with that code until it is released.
#   * The lease ends through ``/release`` (the gateway calls it wherever a page lease is given
#     back), through a newer lease generation reaching the worker, or after
#     ``NETGUARD_IDLE_SECONDS`` without a call. Each ends the guard the same way: the page is
#     frozen, then interception is removed. Nothing the lease started keeps running
#     unintercepted.
#   * Unit G15 (review I8 MAJOR-1) — a lease's guard is never lost silently. If any script of
#     the lease (an operation, a read, the guard thread's tick) cannot adopt it — a page that
#     busy-loops its renderer makes the adopt's CDP calls time out — the lease is broken with
#     NETWORK_GUARD_UNAVAILABLE: interception stays on, the page is frozen (retried until it
#     is on about:blank), the lease's egress policy is revoked for good, and the code is
#     refused on the lease's next call and reported by its /release. A guard started later in
#     the same lease carries the lease's ``acted`` and pending state; a lease whose guard
#     ended (idle expiry, a guard thread that could not service it) is resumed, not replaced.
#
# Owner answer 2026-09-30 after review I7 ("Block silently, continue (Recommended)"): for a
# task *not* admitted as mutating, a write blocked before the task's first automated input
# event (click, fill, key press, scroll, upload — a /navigate is not one) is background traffic
# no action triggered, such as load-time analytics. It is still failed, but it is dropped: the
# closed-vocabulary kind is logged (``NETWORK_BACKGROUND_WRITE_DROPPED:<kind>``, no URL, body or
# header), the page is not frozen and the task continues. Every write after the first
# automated input event of the lease — a delayed timer, a retry, a worker's write — goes to
# the owner and freezes the page. A task admitted as mutating gets no such exception.
#
# Mechanism (Chromium 1194, measured by unit G9c against a local HTTPS server):
#   * ``Fetch.enable`` (all URLs, request stage) on the page session, and on a browser-target
#     session (``Target.attachToBrowserTarget``): the browser session is the only one that
#     sees browser-initiated navigations, i.e. a popup's / ``target=_blank`` document.
#   * ``Target.autoAttachRelated(page, waitForDebuggerOnStart)``: every out-of-process
#     iframe and service worker related to the page is attached — new ones *paused* until
#     their own ``Fetch.enable`` is in place — so their requests are intercepted too.
#     Dedicated-worker requests arrive on the page session.
#   * Chromium launch flags (``chromium_argv``): ``KeepAliveInBrowserMigration`` off (with it
#     on, sendBeacon, ``fetch(..., {keepalive})`` and ``<a ping>`` from a page a service worker
#     controls bypassed every Fetch session) and ``SharedWorker`` off (a shared worker is not a
#     related target and its requests escaped). Chromium honours only the last
#     ``--disable-features``, so ``chromium_argv`` merges every one into a single flag.
#
# Write classification (anything else is a read and continues):
#   method other than GET/HEAD/OPTIONS                  -> POST | PUT | PATCH | DELETE | OTHER_METHOD
#   resourceType Ping (sendBeacon, <a ping>)             -> BEACON
#   a request carrying a body                            -> BODY
#   Accept: text/event-stream (EventSource open)         -> EVENTSOURCE
#   a document request after a form submission           -> FORM_SUBMIT (GET forms too)
#   a main-frame navigation outside the task scope       -> NAVIGATION_OUT_OF_SCOPE
#   a popup / new-window document                        -> POPUP
#   a write from an out-of-process (cross-site) iframe   -> CROSS_ORIGIN_FRAME
#   a write by a mutating task outside its scope         -> OUT_OF_SCOPE_WRITE
# WebSocket handshakes are not interceptable by CDP Fetch in this Chromium (measured), so a
# WebSocket open is *detected* (``Network.webSocketCreated``), reported as
# ``NETWORK_WRITE_DETECTED:WEBSOCKET`` (review I7 minor 1: it was not blocked, so it is not
# called blocked), and the page is closed at once. Preventing the handshake is the egress
# proxy the owner chose after review I7 (unit G12), not this guard.
# The refusal carries only the closed-vocabulary kind: never a URL, body or header.
NETWORK_GUARD_IDLE_MS = 500
NETWORK_GUARD_SETTLE_MAX_MS = 2000
#: browser-harness 0.1.13's daemon keeps the newest 500 events; a drain this large may have
#: lost some, which is refused rather than trusted.
NETWORK_GUARD_OVERFLOW_EVENTS = 480
NETWORK_WRITE_KINDS = frozenset({
    "POST", "PUT", "PATCH", "DELETE", "OTHER_METHOD", "BEACON", "BODY", "EVENTSOURCE",
    "FORM_SUBMIT", "NAVIGATION_OUT_OF_SCOPE", "POPUP", "CROSS_ORIGIN_FRAME", "WEBSOCKET",
    "OUT_OF_SCOPE_WRITE",
})
#: Kinds the guard can see but not stop (reported as NETWORK_WRITE_DETECTED:<kind>).
NETWORK_DETECTED_KINDS = frozenset({"WEBSOCKET"})
NETWORK_REFUSALS = frozenset({"NETWORK_GUARD_UNAVAILABLE", "NETWORK_GUARD_OVERFLOW"})
#: Codes after which the page has been frozen and the lease refuses further actions.
NETWORK_FREEZE_PREFIXES = ("NETWORK_WRITE_BLOCKED", "NETWORK_WRITE_DETECTED", "NETWORK_GUARD_")
#: Chromium features the guard depends on being off (see above). ``chromium_argv`` merges
#: them, with any other disabled feature, into the launch's single --disable-features.
NETWORK_GUARD_DISABLED_FEATURES = ("KeepAliveInBrowserMigration", "SharedWorker")
NETWORK_GUARD_CHROMIUM_FLAGS = (
    "--disable-features=" + ",".join(NETWORK_GUARD_DISABLED_FEATURES),
    # Belt and braces: the Blink runtime switch for the same feature (both measured to remove
    # the SharedWorker constructor in Chromium 1194).
    "--disable-blink-features=SharedWorker",
)
#: Unit G11 — how long one guard-service script answers paused requests, the pause between
#: two of them, and how long a lease may go without a call before its page is frozen.
NETGUARD_TICK_SECONDS = 0.4
NETGUARD_TICK_PAUSE_SECONDS = 0.05
NETGUARD_IDLE_SECONDS = float(os.getenv("VAN_HARNESS_GUARD_IDLE_SECONDS", "900"))
NETGUARD_TICK_FAILURE_LIMIT = 20
#: Unit G15 — ended or lost leases remembered per profile until the gateway releases them.
NETGUARD_RETIRED_PER_ALIAS = 16

NETWORK_GUARD_PY = r"""
import threading as _ng_threading, time as _ng_time

_NG_READ = ("GET", "HEAD", "OPTIONS")
_NG_METHODS = ("POST", "PUT", "PATCH", "DELETE")
_NG_DETECTED = ("WEBSOCKET",)
_NG_FAILURE_CODES = frozenset(__NETWORK_FAILURE_CODES__)

def _van_nav_doc_url():
    # Review I7 minor 6 — the URL the current document was created for (its cross-document
    # commit), read in a CDP isolated world: history.pushState/replaceState rewrite the frame
    # URL (Page.getFrameTree, document.URL) but not the navigation timing entry.
    try:
        ctx = _van_world()
        r = cdp("Runtime.evaluate", contextId=ctx, returnByValue=True,
                expression="(performance.getEntriesByType('navigation')[0] || {}).name || ''")
        return str(((r.get("result") or {}).get("value")) or "")
    except Exception:
        return ""

def _van_doc_url():
    g = globals().get("_VAN_NET")
    if g is not None:
        if not g.running:
            try:
                g.pump()
            except Exception:
                pass
        if g.doc_url:
            return g.doc_url
    return _van_nav_doc_url()

def _van_page_violation(scope, what="PAGE"):
    # The page is judged by the committed frame URL *and* by the last cross-document commit
    # (Page.frameNavigated, tracked separately from Page.navigatedWithinDocument): a document
    # outside the scope that replaceState()s its URL into the scope is still outside it.
    frame = _van_frame_url()
    violation = _van_scope_violation(scope, frame, what)
    if violation:
        return violation
    doc = _van_doc_url()
    if doc and doc != "about:blank" and frame != "about:blank":
        return _van_scope_violation(scope, doc, what)
    return None

class _VanNetGuard:
    def __init__(self, policy):
        policy = policy if isinstance(policy, dict) else {}
        self.mutating = policy.get("mutating") is True
        self.scope = policy.get("scope") if isinstance(policy.get("scope"), dict) else {}
        self.children = {}
        self.browser_sid = None
        self.main_frame = None
        self.blocked = []
        self.detected = []
        self.dropped = []
        self.broken = None
        self.error = None
        self.form_frames = set()
        self.inflight = set()
        self.registrations = set()
        self.last = _ng_time.monotonic()
        self.enabled_page = False
        # Unit G15 (review I8 MAJOR-1): a guard started while its lease is already under way
        # (its earlier guard was lost) carries what the lease knows: whether the task has
        # acted, and that a code is pending (the page is frozen again at once).
        self.acted = policy.get("acted") is True
        self.window = False
        self.running = False
        self.freeze_due = policy.get("pending") is True
        self.frozen = False
        self.blanked = False
        self.freezing = False
        self.doc_url = None
        self.navigation_request = None
        self.network_error_code = None

    def _in_scope(self, url):
        return _van_scope_violation(self.scope, url, "WRITE") is None

    def export(self):
        return {"browser_sid": self.browser_sid, "main_frame": self.main_frame,
                "children": {k: list(v) for k, v in self.children.items()},
                "form_frames": sorted(f for f in self.form_frames if isinstance(f, str)),
                "acted": self.acted, "frozen": self.frozen, "blanked": self.blanked, "doc_url": self.doc_url,
                "navigation_request": self.navigation_request, "network_error_code": self.network_error_code}

    def adopt(self, state):
        try:
            self.browser_sid = str(state["browser_sid"])
            self.main_frame = str(state["main_frame"])
            self.children = {str(k): (v[0], str(v[1])) for k, v in dict(state["children"]).items()}
            self.form_frames = set(state.get("form_frames") or [])
            self.acted = self.acted or state.get("acted") is True
            self.frozen = state.get("frozen") is True
            self.blanked = state.get("blanked") is True
            self.doc_url = state.get("doc_url") if isinstance(state.get("doc_url"), str) else None
            request = state.get("navigation_request")
            self.navigation_request = tuple(request) if isinstance(request, (list, tuple)) and len(request) == 2 else None
            error = state.get("network_error_code")
            self.network_error_code = error if isinstance(error, str) and error in _NG_FAILURE_CODES else None
            self.enabled_page = True
            # Still the same page. Interception was never disabled: the requests paused since
            # the last script are waiting in the event buffer. Unit G15: they are answered
            # while the frame tree is read — a main-frame document request left paused holds
            # Page.getFrameTree until it is answered (measured: a 15 s timeout whenever the
            # page navigated between two scripts), so reading it first deadlocked the adopt.
            if self._frame_id_serviced() != self.main_frame:
                raise ValueError("frame")
        except Exception:
            # Unit G15 (review I8 MAJOR-1): a page that keeps its renderer busy (a handler
            # spinning for 20 s after a click) makes these CDP calls time out. Before G15 the
            # guard then removed its interception (stop) and the guard thread's tick, which
            # does not require a guard, went on without one: the next tick started a fresh
            # guard that had never acted, and the page's write after the busy loop reached the
            # server (a mutating task) or was dropped as background traffic (a read-only
            # task), with no code for the owner. Now the lease's guard is never given up mid-
            # lease: interception stays on (a request nobody answers stays paused), the guard
            # is marked broken, the wrapper hands it back (``_VAN_NET_LOST``) so the worker
            # records NETWORK_GUARD_UNAVAILABLE on the lease, the page is frozen (retried
            # until it is on about:blank), and the worker revokes the lease's egress policy.
            self.broken = self.broken or "NETWORK_GUARD_UNAVAILABLE"
            self.freeze_due = True
            raise _VanRefused("NETWORK_GUARD_UNAVAILABLE")

    def _frame_id_serviced(self):
        '''The main frame's id, read on a helper thread while this thread answers paused
        requests (as ``run`` does for an action). Raises when it cannot be read.'''
        box = {}
        def _get():
            try:
                box["id"] = cdp("Page.getFrameTree")["frameTree"]["frame"]["id"]
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                box["error"] = exc
        worker = _ng_threading.Thread(target=_get, daemon=True)
        worker.start()
        limit = _ng_time.monotonic() + 30.0
        while worker.is_alive() and _ng_time.monotonic() < limit:
            self.pump()
            _ng_time.sleep(0.01)
        if "id" not in box:
            raise box.get("error") or TimeoutError("Page.getFrameTree")
        return box["id"]

    def start(self):
        try:
            earlier = drain_events()
            self.main_frame = cdp("Page.getFrameTree")["frameTree"]["frame"]["id"]
            for ev in earlier:  # the document's own commit, if the buffer still holds it
                self._track_commit(ev)
            cdp("Fetch.enable", patterns=[{"urlPattern": "*"}])
            self.enabled_page = True
            self.browser_sid = cdp("Target.attachToBrowserTarget")["sessionId"]
            cdp("Fetch.enable", session_id=self.browser_sid, patterns=[{"urlPattern": "*"}])
            cdp("Target.autoAttachRelated", targetId=self.main_frame, waitForDebuggerOnStart=True)
        except _VanRefused:
            raise
        except Exception:
            self.stop()
            raise _VanRefused("NETWORK_GUARD_UNAVAILABLE")
        # Existing related targets (out-of-process iframes, service workers) attach now; no
        # input is dispatched until each has its own interception.
        deadline = _ng_time.monotonic() + 1.0
        quiet_since = _ng_time.monotonic()
        seen = -1
        while _ng_time.monotonic() < deadline:
            self.pump()
            if len(self.children) != seen:
                seen, quiet_since = len(self.children), _ng_time.monotonic()
            elif _ng_time.monotonic() - quiet_since >= 0.15:
                break
            _ng_time.sleep(0.02)
        try:
            frames = [t for t in cdp("Target.getTargets")["targetInfos"] if t.get("type") == "iframe"]
        except Exception:
            frames = None
        attached = set(self.children.values())
        if frames is None or any((f.get("targetId"), "iframe") not in attached for f in frames):
            self.broken = self.broken or "NETWORK_GUARD_UNAVAILABLE"
        if self.broken:
            self.stop()
            raise _VanRefused(self.broken)
        if self.doc_url is None:
            self.doc_url = _van_nav_doc_url() or None

    def _answer(self, sid, rid, kind):
        try:
            if kind:
                cdp("Fetch.failRequest", session_id=sid, requestId=rid, errorReason="BlockedByClient")
            else:
                cdp("Fetch.continueRequest", session_id=sid, requestId=rid)
        except Exception:
            pass

    def classify(self, ev):
        p = ev.get("params") or {}
        req = p.get("request") or {}
        sid = ev.get("session_id")
        method = str(req.get("method") or "").upper()
        url = str(req.get("url") or "")
        rtype = p.get("resourceType")
        headers = req.get("headers") if isinstance(req.get("headers"), dict) else {}
        accept = " ".join(str(v) for k, v in headers.items() if str(k).lower() == "accept")
        origin_kind = self.children.get(sid, (None, "page"))[1]
        if sid is not None and sid == self.browser_sid:
            if rtype != "Document":
                return None  # the browser's own traffic; page-originated requests pause on page sessions
            if p.get("frameId") != self.main_frame:
                if not self._subframe(p.get("frameId")):
                    return "POPUP"
                # A child frame of this page navigating (the browser session sees an
                # out-of-process iframe's document request): judged like any request.
                origin_kind = "iframe"
        kind = None
        if method not in _NG_READ:
            kind = method if method in _NG_METHODS else "OTHER_METHOD"
        if rtype == "Ping":
            kind = "BEACON"
        elif kind is None and (req.get("hasPostData") or req.get("postData")):
            kind = "BODY"
        if "text/event-stream" in accept:
            kind = "EVENTSOURCE"
        if rtype == "Document" and p.get("frameId") in self.form_frames:
            kind = "FORM_SUBMIT"
        if kind is None:
            if rtype == "Document" and p.get("frameId") == self.main_frame and _van_scope_violation(self.scope, url, "NAVIGATE"):
                return "NAVIGATION_OUT_OF_SCOPE"
            return None
        if origin_kind == "iframe":
            return "CROSS_ORIGIN_FRAME"
        if self.mutating and self.window:
            # Admitted as mutating: in-scope writes, during an action window only.
            return None if self._in_scope(url) else "OUT_OF_SCOPE_WRITE"
        return kind

    def _subframe(self, frame_id):
        # Unit G11: with the guard on for the whole lease, a frame the page adds between two
        # actions is not a popup. A frame in this page's own frame tree is a child frame.
        try:
            stack = [cdp("Page.getFrameTree")["frameTree"]]
        except Exception:
            return False
        while stack:
            node = stack.pop()
            if (node.get("frame") or {}).get("id") == frame_id:
                return frame_id != self.main_frame
            stack.extend(node.get("childFrames") or [])
        return False

    def _record(self, kind):
        if not self.mutating and not self.acted and kind not in _NG_DETECTED:
            # Owner answer after review I7 ("Block silently, continue"): background traffic of a
            # read-only task before its first automated input. Failed, logged, not escalated.
            self.dropped.append(kind)
            return
        (self.detected if kind in _NG_DETECTED else self.blocked).append(kind)
        self.freeze_due = True

    def _track_commit(self, ev):
        if ev.get("method") != "Page.frameNavigated":
            return
        frame = (ev.get("params") or {}).get("frame") or {}
        if frame.get("id") == self.main_frame and not frame.get("parentId"):
            self.doc_url = str(frame.get("url") or "")

    def _attached(self, ev):
        p = ev.get("params") or {}
        sid = p.get("sessionId")
        info = p.get("targetInfo") or {}
        ttype = str(info.get("type") or "")
        if ttype == "browser" or sid == self.browser_sid:
            return  # this guard's own browser-target session
        self.children[sid] = (info.get("targetId"), ttype)
        ok = True
        if ttype in ("iframe", "page", "service_worker"):
            try:
                cdp("Fetch.enable", session_id=sid, patterns=[{"urlPattern": "*"}])
            except Exception:
                ok = False
            try:
                cdp("Network.enable", session_id=sid)
            except Exception:
                pass
            if ttype == "iframe":
                try:
                    cdp("Page.enable", session_id=sid)
                except Exception:
                    pass
        elif ttype != "worker":
            ok = False  # a target kind whose requests this guard cannot see: stays paused
        if not ok:
            self.broken = self.broken or "NETWORK_GUARD_UNAVAILABLE"
            self.freeze_due = True
            return
        try:
            cdp("Runtime.runIfWaitingForDebugger", session_id=sid)
        except Exception:
            pass

    def handle(self, ev):
        m = str(ev.get("method") or "")
        p = ev.get("params") or {}
        sid = ev.get("session_id")
        now = _ng_time.monotonic()
        if m == "Target.attachedToTarget":
            self._attached(ev)
        elif m == "Fetch.requestPaused":
            self.last = now
            kind = self.classify(ev)
            if kind:
                self._record(kind)
            self._answer(sid, p.get("requestId"), kind)
        elif m == "Page.frameNavigated":
            self._track_commit(ev)
        elif m == "Page.frameRequestedNavigation":
            self.last = now
            if str(p.get("reason") or "").startswith("formSubmission"):
                self.form_frames.add(p.get("frameId"))
        elif m == "Page.javascriptDialogOpening":
            if self.freezing:
                try:
                    cdp("Page.handleJavaScriptDialog", accept=True)
                except Exception:
                    pass
        elif m == "ServiceWorker.workerRegistrationUpdated":
            for reg in p.get("registrations") or []:
                scope = str((reg or {}).get("scopeURL") or "")
                if scope and not (reg or {}).get("isDeleted"):
                    self.registrations.add(scope)
        elif m == "Network.webSocketCreated":
            self.last = now
            url = str(p.get("url") or "")
            http_url = ("https" + url[3:]) if url.startswith("wss") else (("http" + url[2:]) if url.startswith("ws") else url)
            if not (self.mutating and self.window and self._in_scope(http_url)) or self.children.get(sid, (None, ""))[1] == "iframe":
                self._record("WEBSOCKET")
        elif m == "Network.requestWillBeSent":
            self.last = now
            self.inflight.add((sid, p.get("requestId")))
            if p.get("type") == "Document" and p.get("frameId") == self.main_frame:
                self.navigation_request = (sid, p.get("requestId"))
                self.network_error_code = None
        elif m in ("Network.loadingFinished", "Network.loadingFailed"):
            self.last = now
            self.inflight.discard((sid, p.get("requestId")))
            if m == "Network.loadingFailed" and (sid, p.get("requestId")) == self.navigation_request:
                code = str(p.get("errorText") or "").removeprefix("net::")
                self.network_error_code = code if code in _NG_FAILURE_CODES else "ERR_OTHER"
        elif m.startswith(("Network.", "Fetch.")):
            self.last = now

    def pump(self):
        events = drain_events()
        if len(events) >= __OVERFLOW__:
            self.broken = self.broken or "NETWORK_GUARD_OVERFLOW"
            self.freeze_due = True
        for ev in events:
            self.handle(ev)

    def run(self, action, input_event=True, window=True, settle=True):
        '''Run ``action`` on a helper thread while this thread answers paused requests (a
        handler's synchronous XHR would otherwise deadlock the dispatch). ``input_event``: the
        action dispatches an automated input (the task has now acted). ``window``: an action
        window (a mutating task's in-scope writes pass). ``settle``: afterwards keep the window
        open until the network is idle or NETWORK_GUARD_SETTLE_MAX_MS has passed.'''
        box = {}
        def _go():
            try:
                action()
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
                box["error"] = exc
        if input_event:
            self.acted = True
        self.window, self.running = window, True
        try:
            worker = _ng_threading.Thread(target=_go, daemon=True)
            worker.start()
            limit = _ng_time.monotonic() + 30.0
            while worker.is_alive():
                self.pump()
                if _ng_time.monotonic() > limit:
                    self.broken = self.broken or "NETWORK_GUARD_UNAVAILABLE"
                    self.freeze_due = True
                    break
                _ng_time.sleep(0.01)
            done = _ng_time.monotonic()
            self.last = max(self.last, done)
            while settle and not self.freeze_due and _ng_time.monotonic() - done < __SETTLE_MAX_S__:
                self.pump()
                now = _ng_time.monotonic()
                if not self.inflight and now - self.last >= __IDLE_S__:
                    break
                _ng_time.sleep(0.02)
        finally:
            self.window, self.running = False, False
        if self.freeze_due:
            self.freeze()
        return box.get("error")

    def service(self, seconds):
        '''Answer paused requests (outside any action window) for ``seconds``.'''
        until = _ng_time.monotonic() + seconds
        while True:
            self.pump()
            if self.freeze_due:
                self.freeze()
            if _ng_time.monotonic() >= until:
                return
            _ng_time.sleep(0.02)

    def freeze(self):
        '''Stop everything the page started, with interception still on: close popups and
        other tabs, unregister and stop service workers, navigate the main frame to
        about:blank (its timers and dedicated workers end with the document). Unit G15: a
        freeze that could not confirm about:blank (a renderer too busy to answer) is tried
        again by the next script of the lease.'''
        self.freeze_due = False
        if self.frozen and self.blanked:
            return
        self.frozen = True
        self.blanked = _van_freeze_page(self) is True

    def stop(self):
        try:
            self.pump()
        except Exception:
            pass
        try:
            # Cancels autoAttachRelated (and detaches its sessions). Browser-level auto-attach
            # accepts only flatten=True; without it the call fails and every frame created
            # later would wait for a debugger forever.
            cdp("Target.setAutoAttach", autoAttach=False, waitForDebuggerOnStart=False, flatten=True)
        except Exception:
            pass
        for sid in list(self.children):
            try:
                cdp("Target.detachFromTarget", sessionId=sid)
            except Exception:
                pass
        if self.browser_sid:
            try:
                cdp("Target.detachFromTarget", sessionId=self.browser_sid)
            except Exception:
                pass
        if self.enabled_page:
            try:
                cdp("Fetch.disable")
            except Exception:
                pass

def _van_freeze_page(guard=None):
    def _pump():
        if guard is not None:
            try:
                guard.pump()
            except Exception:
                pass
    if guard is not None:
        guard.freezing = True
    try:
        main = guard.main_frame if guard is not None else None
        try:
            main = main or cdp("Page.getFrameTree")["frameTree"]["frame"]["id"]
            for t in cdp("Target.getTargets")["targetInfos"]:
                if t.get("type") == "page" and t.get("targetId") != main:
                    try:
                        cdp("Target.closeTarget", targetId=t["targetId"])
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            cdp("ServiceWorker.enable")
            until = _ng_time.monotonic() + 0.3
            while _ng_time.monotonic() < until:
                _pump()
                _ng_time.sleep(0.03)
            scopes = sorted(guard.registrations) if guard is not None else []
            for scope in scopes:
                try:
                    cdp("ServiceWorker.unregister", scopeURL=scope)
                except Exception:
                    pass
            cdp("ServiceWorker.stopAllWorkers")
            cdp("ServiceWorker.disable")
        except Exception:
            pass
        done = []
        def _blank():
            try:
                cdp("Page.navigate", url="about:blank")
            except Exception:
                pass
            done.append(True)
        _ng_threading.Thread(target=_blank, daemon=True).start()
        until = _ng_time.monotonic() + 5.0
        blank = False
        while _ng_time.monotonic() < until:
            _pump()  # unload handlers' requests are answered (failed) meanwhile
            if done and _van_frame_url() == "about:blank":
                blank = True
                break
            _ng_time.sleep(0.03)
        _pump()
        return blank
    finally:
        if guard is not None:
            guard.freezing = False

def _van_net_refusal(guard):
    if guard.blocked:
        return "NETWORK_WRITE_BLOCKED:" + guard.blocked[0]
    if guard.detected:
        return "NETWORK_WRITE_DETECTED:" + guard.detected[0]
    if guard.broken:
        return guard.broken
    if guard.frozen:
        return "NETWORK_GUARD_PAGE_FROZEN"
    return None

def _van_net_begin():
    '''Adopt the lease's guard (``VAN_BH_NETGUARD_STATE``) or start it. ``required``: an
    action cannot run without it (NETWORK_GUARD_UNAVAILABLE); a read proceeds without one.'''
    try:
        policy = json.loads(os.environ.get("VAN_BH_NETGUARD") or "null")
        adopted = json.loads(os.environ.get("VAN_BH_NETGUARD_STATE") or "null")
    except ValueError:
        policy, adopted = None, None
    if not isinstance(policy, dict):
        return None
    required = policy.get("required") is True
    if "drain_events" not in globals():
        if required:
            raise _VanRefused("NETWORK_GUARD_UNAVAILABLE")
        return None
    guard = _VanNetGuard(policy)
    try:
        if isinstance(adopted, dict):
            guard.adopt(adopted)
        else:
            guard.start()
        guard.service(0)
    except _VanRefused:
        if isinstance(adopted, dict) or policy.get("midlease") is True:
            # Unit G15 (review I8 MAJOR-1): the lease's guard could not be adopted (or, its
            # state already lost, restarted) mid-lease — whatever the script, the guard
            # thread's tick included. It is handed back broken, never silently replaced.
            guard.broken = guard.broken or "NETWORK_GUARD_UNAVAILABLE"
            guard.freeze_due = True
            globals()["_VAN_NET_LOST"] = guard
        if required:
            raise
        return None
    return guard

def _van_net_run(action, input_event=True, window=True, settle=True):
    '''Run ``action`` (the input dispatch) under the lease's guard. Returns the guard;
    ``_van_net_verdict`` turns what it saw into the typed refusal. Refused before anything is
    dispatched when the guard is missing, or has already blocked, detected or frozen.'''
    guard = globals().get("_VAN_NET")
    if guard is None:
        raise _VanRefused("NETWORK_GUARD_UNAVAILABLE")
    refusal = _van_net_refusal(guard)
    if refusal:
        raise _VanRefused(refusal)
    guard.error = guard.run(action, input_event=input_event, window=window, settle=settle)
    return guard

def _van_net_serve(action):
    '''Run ``action`` (a read that waits on the page) while paused requests are answered,
    outside any action window.'''
    guard = globals().get("_VAN_NET")
    if guard is None:
        action()
        return
    err = guard.run(action, input_event=False, window=False, settle=False)
    if err is not None:
        raise err

def _van_net_verdict(guard):
    refusal = _van_net_refusal(guard)
    if refusal:
        raise _VanRefused(refusal)
    if guard.error is not None:
        raise guard.error

def _van_net_end(guard, end=False):
    '''What the worker keeps between scripts: the guard's sessions and what it saw.'''
    if guard is None:
        return None
    try:
        try:
            guard.service(0)
        except Exception:
            guard.broken = guard.broken or "NETWORK_GUARD_UNAVAILABLE"
        if (guard.broken or guard.freeze_due or guard.frozen) and not (guard.frozen and guard.blanked):
            guard.freeze()
        if end:
            guard.freeze()
            guard.stop()
    except Exception:
        guard.broken = guard.broken or "NETWORK_GUARD_UNAVAILABLE"
    return {"state": None if end else guard.export(), "blocked": guard.blocked, "detected": guard.detected,
            "dropped": guard.dropped, "broken": guard.broken, "acted": guard.acted, "frozen": guard.frozen}
""".replace("__NETWORK_FAILURE_CODES__", repr(sorted(NETWORK_FAILURE_CODES))).replace(
    "__OVERFLOW__", str(NETWORK_GUARD_OVERFLOW_EVENTS)).replace(
    "__SETTLE_MAX_S__", repr(NETWORK_GUARD_SETTLE_MAX_MS / 1000)).replace(
    "__IDLE_S__", repr(NETWORK_GUARD_IDLE_MS / 1000))

#: Unit G11 — every script a lease runs is wrapped: the lease's guard is adopted (or started)
#: before the operation's own fixed script runs, keeps answering while it runs, and is handed
#: back to the worker after it (``__guard__`` in the result), so interception never lapses
#: between two scripts. The operation's own output is collected through ``print`` (never
#: sys.stdout redirection: other threads of the process keep their output).
GUARD_WRAPPER_PY = r"""
import json, os
__VAN_HELPERS__
class _VanRefused(Exception):
    pass
__NETWORK_GUARD__
_VW_BODY = __BODY__
_VW_POLICY = json.loads(os.environ.get("VAN_BH_NETGUARD") or "{}")
import builtins as _vw_builtins
_vw_emit = globals().get("print") or _vw_builtins.print
_vw_lines, _vw_payload, _vw_error = [], None, None
def _vw_print(*args, **kwargs):
    if kwargs.get("file") is None:
        _vw_lines.append(kwargs.get("sep", " ").join(str(a) for a in args))
    else:
        _vw_emit(*args, **kwargs)
_VAN_NET = None
_VAN_NET_LOST = None
try:
    _VAN_NET = _van_net_begin()
except Exception as _vw_exc:
    _vw_payload = {"refused": str(_vw_exc) if type(_vw_exc).__name__ == "_VanRefused" else "NETWORK_GUARD_UNAVAILABLE"}
if _vw_payload is None:
    _vw_had_print = "print" in globals()
    _vw_saved_print = globals().get("print")
    globals()["print"] = _vw_print
    try:
        exec(compile(_VW_BODY, "<van-op>", "exec"), globals())
    except Exception as _vw_exc:
        if type(_vw_exc).__name__ == "_VanRefused":
            _vw_payload = {"refused": str(_vw_exc)}
        else:
            _vw_error = type(_vw_exc).__name__
    finally:
        if _vw_had_print:
            globals()["print"] = _vw_saved_print
        else:
            globals().pop("print", None)
    if _vw_payload is None:
        for _vw_line in reversed(_vw_lines):
            if _vw_line.startswith("__VAN_JSON__"):
                _vw_payload = json.loads(_vw_line[len("__VAN_JSON__"):])
                break
if _vw_error is not None:
    _vw_payload = {"__error__": _vw_error}
_vw_payload = dict(_vw_payload) if isinstance(_vw_payload, dict) else {"__error__": "NO_RESULT"}
_vw_payload["__guard__"] = _van_net_end(_VAN_NET if _VAN_NET is not None else _VAN_NET_LOST,
                                        end=_VW_POLICY.get("end") is True)
_vw_emit("__VAN_JSON__" + json.dumps(_vw_payload))
"""

#: The body of a guard-service script (the worker's guard thread, between calls).
GUARD_TICK_BODY = r"""
import json
_VAN_NET.service(__TICK__) if _VAN_NET is not None else None
print("__VAN_JSON__" + json.dumps({"serviced": _VAN_NET is not None}))
""".replace("__TICK__", repr(NETGUARD_TICK_SECONDS))

#: The body of the script that ends a lease's guard (/release, a newer lease, idle expiry):
#: the wrapper freezes the page and removes interception (``end``). Without a guard to adopt
#: or start, the page is frozen without one.
GUARD_END_BODY = r"""
import json
if _VAN_NET is None:
    _van_freeze_page(None)
print("__VAN_JSON__" + json.dumps({"ended": True}))
"""


def guard_wrapped(body: str) -> str:
    """``body`` (a fixed script) wrapped in the lease guard's adopt/answer/hand-back."""
    return (GUARD_WRAPPER_PY.replace("__VAN_HELPERS__", VAN_HELPERS_PY)
            .replace("__NETWORK_GUARD__", NETWORK_GUARD_PY)
            .replace("__BODY__", json.dumps(body)))


EFFECT_MAC_CONTEXT = "van-harness-effect/1"


def scope_digest(scope: Any) -> str:
    """sha256 of the task scope exactly as the gateway sent it (canonical JSON)."""
    return hashlib.sha256(
        json.dumps(scope if isinstance(scope, dict) else None, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def effect_mac(key: bytes, alias: str, generation: int, holder_id: str, task_id: str,
               mutating: bool, digest: str) -> str:
    """HMAC-SHA256 binding the task's admitted effects (mutating flag + scope digest) to the
    lease fence. Same bytes as ``harness_effect_mac`` in backend/van_gateway/browser/adapters.py."""
    message = (f"{EFFECT_MAC_CONTEXT}\n{alias}\n{int(generation)}\n{holder_id}\n{task_id}\n"
               f"{'1' if mutating else '0'}\n{digest}").encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def network_guard_policy(body: dict[str, Any], alias: str) -> dict[str, Any]:
    """The guard policy a call carries: ``mutating`` and the task scope.

    ``mutating`` is honoured only when the fence key verifies ``effect_mac`` over the lease
    fence, the task id, the flag and the scope digest; without a key it is always False (the
    default, fail closed). With a key every guarded action must carry a valid ``effect_mac``
    (it binds the scope too), else it is refused before anything runs.
    """
    scope = body.get("task_scope") if isinstance(body.get("task_scope"), dict) else None
    claimed = body.get("mutating") is True
    key = getattr(FENCE, "_key", None)
    mutating = False
    if key is not None or getattr(FENCE, "_require_mac", False):
        generation, holder, mac = body.get("lease_generation"), body.get("lease_holder_id"), body.get("effect_mac")
        if key is None or not isinstance(mac, str) or isinstance(generation, bool) or not isinstance(generation, int) \
                or not isinstance(holder, str) or not hmac.compare_digest(
                    mac, effect_mac(key, alias, generation, holder, str(body.get("task_id") or ""), claimed, scope_digest(scope))):
            raise WorkerError("NETWORK_EFFECT_MAC_INVALID", 403)
        mutating = claimed
    # Unit G14: an overlay host never reaches the guard's or the egress proxy's policy.
    assert_no_reserved_scope(body, alias)
    return {"mutating": mutating, "scope": scope}


def network_guard_env(body: dict[str, Any], alias: str) -> dict[str, str]:
    """``network_guard_policy`` as the script environment variable (kept for callers)."""
    return {"VAN_BH_NETGUARD": json.dumps(network_guard_policy(body, alias))}


class GuardLease:
    """The network-effect guard of one page lease (unit G11, review I7 MAJOR-1).

    ``state`` is what the in-script guard hands back after every script (its CDP sessions,
    whether the task has acted, whether the page is frozen, the document's last
    cross-document commit); ``pending`` is the first blocked/detected/broken code, after which
    every further action of the lease is refused with it."""

    def __init__(self, alias: str, generation: int, holder: str, task_id: str) -> None:
        self.alias = alias
        self.generation = generation
        self.holder = holder
        self.task_id = task_id
        self.state: dict[str, Any] | None = None
        self.policy: dict[str, Any] = {"mutating": False, "scope": None}
        self.pending: str | None = None
        self.frozen = False
        self.acted = False
        self.dropped: list[str] = []
        self.last_call = time.monotonic()
        self.failures = 0
        #: Unit G15 — a guard state has been handed back at least once: from then on the
        #: lease's guard can only be lost, never silently restarted.
        self.started = False
        #: Unit G13 — the egress proxy's side of the lease: older leases' policies revoked at
        #: its start; its own revoked (finally) once it ends or its guard froze the page.
        self.egress_started = False
        self.egress_revoked = False

    def lose(self) -> None:
        """Unit G15 (review I8 MAJOR-1) — the lease's guard is gone mid-lease. The lease is
        broken (NETWORK_GUARD_UNAVAILABLE unless a code is already pending): every further
        call is refused with it and ``/release`` reports it; the caller revokes the egress
        policy. A guard started later for this lease carries ``acted`` and the pending state
        (``guard_policy``)."""
        if self.pending is None:
            self.pending = "NETWORK_GUARD_UNAVAILABLE"

    def guard_policy(self) -> dict[str, Any]:
        """What the in-script guard is told about its lease besides the task policy."""
        return {"acted": self.acted, "pending": self.pending is not None, "midlease": self.started}

    def absorb(self, guard: Any, *, ending: bool = False) -> None:
        if not isinstance(guard, dict):
            if self.started and not ending:
                # Unit G15: a lease whose guard had been running handed none back.
                self.lose()
            self.state = None  # not started (a read before the lease's first guard)
            return
        state = guard.get("state")
        self.state = state if isinstance(state, dict) else None
        if self.state is not None:
            self.started = True
        elif self.started and not ending:
            self.lose()
        self.acted = self.acted or guard.get("acted") is True
        self.frozen = self.frozen or guard.get("frozen") is True
        codes = [f"NETWORK_WRITE_BLOCKED:{k if k in NETWORK_WRITE_KINDS else 'OTHER'}" for k in guard.get("blocked") or []]
        codes += [f"NETWORK_WRITE_DETECTED:{k if k in NETWORK_DETECTED_KINDS else 'OTHER'}" for k in guard.get("detected") or []]
        broken = guard.get("broken")
        if broken:
            codes.append(broken if broken in NETWORK_REFUSALS else "NETWORK_GUARD_UNAVAILABLE")
        if codes and self.pending is None:
            self.pending = codes[0]
        for kind in guard.get("dropped") or []:
            kind = kind if kind in NETWORK_WRITE_KINDS else "OTHER"
            # Owner answer after review I7 ("Block silently, continue"): logged in the closed
            # vocabulary only — never a URL, body or header.
            print(f"[van-browser-harness] NETWORK_BACKGROUND_WRITE_DROPPED:{kind} profile={self.alias}", flush=True)
            self.dropped.append(kind)

    def take_dropped(self) -> list[str]:
        out, self.dropped = self.dropped, []
        return out


class NetGuardRegistry:
    """Unit G11 — one network-effect guard per leased profile, alive for the whole lease.

    ``bind`` (every call, under the profile lock) starts a lease's guard record or ends the
    previous lease's; ``release`` ends it; a background thread answers each guard's paused
    requests while its profile is idle and ends a guard idle for NETGUARD_IDLE_SECONDS."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.leases: dict[str, GuardLease] = {}
        #: Unit G15 (review I8 MAJOR-1) — leases whose guard ended or was lost before the
        #: gateway released them (idle expiry, a guard thread that could no longer service
        #: it, a newer lease): kept, per alias and (generation, holder), so a later call of the
        #: same lease resumes it with its ``acted`` and pending code instead of starting a
        #: fresh guard, and its ``/release`` still reports what it blocked.
        self.retired: dict[str, dict[tuple[int, str], GuardLease]] = {}
        self._local = threading.local()
        self._thread: threading.Thread | None = None
        self._closed = False

    def current(self, alias: str | None = None) -> GuardLease | None:
        lease = getattr(self._local, "lease", None)
        if lease is not None and alias is not None and lease.alias != alias:
            return None
        return lease

    @contextlib.contextmanager
    def using(self, lease: GuardLease | None):
        saved = getattr(self._local, "lease", None)
        self._local.lease = lease
        try:
            yield lease
        finally:
            self._local.lease = saved

    def bind(self, alias: str, body: dict[str, Any]) -> GuardLease | None:
        """The guard of the lease this call runs under (the caller holds the profile lock and
        the fence has admitted the call). An unfenced read runs under whatever guard holds the
        page. A call under a newer lease first ends the older lease's guard."""
        generation, holder = body.get("lease_generation"), body.get("lease_holder_id")
        with self.lock:
            current = self.leases.get(alias)
        if not isinstance(generation, int) or isinstance(generation, bool) or not isinstance(holder, str):
            return current
        if current is not None and (current.generation, current.holder) != (generation, holder):
            self.end(alias, current)
            current = None
        if current is None:
            with self.lock:
                # Unit G15: the same lease again after its guard ended or was lost mid-lease:
                # resumed (acted, pending code, revoked egress) — never a fresh guard.
                current = self.retired.get(alias, {}).pop((generation, holder), None)
            if current is None:
                current = GuardLease(alias, generation, holder, str(body.get("task_id") or ""))
            current.failures = 0
            with self.lock:
                self.leases[alias] = current
            self._ensure_thread()
        current.last_call = time.monotonic()
        return current

    def _retire(self, alias: str, lease: GuardLease) -> None:
        """Unit G15 — remember an ended/lost lease (the caller has removed it from ``leases``)."""
        with self.lock:
            kept = self.retired.setdefault(alias, {})
            kept[(lease.generation, lease.holder)] = lease
            while len(kept) > NETGUARD_RETIRED_PER_ALIAS:
                kept.pop(next(iter(kept)))

    def end(self, alias: str, lease: GuardLease) -> dict[str, Any]:
        """Freeze the lease's page and remove its interception (the caller holds the lock)."""
        with self.lock:
            if self.leases.get(alias) is lease:
                del self.leases[alias]
        # Unit G13: the proxy stops serving the lease first, so the page gets nothing while
        # (and after) it is frozen.
        _revoke_lease_egress(lease)
        report = {"released": True, "blocked": lease.pending, "frozen": False}
        try:
            with self.using(lease):
                result = _run(alias, GUARD_WRAPPER_END, end=True, role="end")
            report["frozen"] = isinstance(result, dict) and result.get("ended") is True
        except WorkerError:
            report["frozen"] = False
        report["blocked"] = lease.pending
        report["dropped"] = lease.take_dropped()
        self._retire(alias, lease)
        return report

    def release(self, alias: str, body: dict[str, Any]) -> dict[str, Any]:
        generation, holder = body.get("lease_generation"), body.get("lease_holder_id")
        with self.lock:
            current = self.leases.get(alias)
        fenced = isinstance(generation, int) and not isinstance(generation, bool) and isinstance(holder, str)
        if fenced and (current is None or (current.generation, current.holder) != (generation, holder)):
            # Unit G13: a lease this worker holds no guard for (a restarted worker, an idle
            # expiry, a newer lease) still has its proxy policy revoked; a newer lease's is kept.
            with contextlib.suppress(WorkerError):
                revoke_egress_policy(alias, generation, holder, final=True)
            with self.lock:
                retired = self.retired.get(alias, {}).pop((generation, holder), None)
            if retired is not None:
                # Unit G15: its guard ended or was lost before this release — what it blocked
                # (or NETWORK_GUARD_UNAVAILABLE) is still reported. Its page is frozen again
                # only while no other lease holds the profile.
                if current is None:
                    report = self.end(alias, retired)
                    with self.lock:
                        self.retired.get(alias, {}).pop((generation, holder), None)
                    return {**report, "guard": "ENDED"}
                return {"released": True, "blocked": retired.pending, "frozen": retired.frozen,
                        "dropped": retired.take_dropped(), "guard": "ENDED"}
        if current is None:
            return {"released": True, "blocked": None, "frozen": False, "guard": None}
        if (current.generation, current.holder) != (generation, holder) and current.generation > int(generation):
            return {"released": True, "blocked": None, "frozen": False, "guard": "OTHER_LEASE"}
        return {**self.end(alias, current), "guard": "ENDED"}

    def close(self) -> None:
        self._closed = True

    def _ensure_thread(self) -> None:
        with self.lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._serve, name="van-netguard", daemon=True)
            self._thread.start()

    def _serve(self) -> None:
        while not self._closed:
            with self.lock:
                items = list(self.leases.items())
                if not items:
                    self._thread = None
                    return
            for alias, lease in items:
                lock = FENCE.profile_lock(alias)
                if not lock.acquire(blocking=False):
                    continue  # an operation is running: its own scripts answer the guard
                try:
                    with self.lock:
                        if self.leases.get(alias) is not lease:
                            continue
                    if time.monotonic() - lease.last_call > NETGUARD_IDLE_SECONDS:
                        self.end(alias, lease)
                        continue
                    with self.using(lease):
                        _run(alias, GUARD_WRAPPER_TICK, role="tick")
                    lease.failures = 0
                except Exception:  # noqa: BLE001 - the browser went away; counted, then dropped
                    lease.failures += 1
                    if lease.failures >= NETGUARD_TICK_FAILURE_LIMIT:
                        with self.lock:
                            if self.leases.get(alias) is lease:
                                del self.leases[alias]
                        # Unit G15: the lease is broken, not forgotten — its next call and its
                        # /release report NETWORK_GUARD_UNAVAILABLE.
                        lease.lose()
                        self._retire(alias, lease)
                        _revoke_lease_egress(lease)  # unit G13
                        print(f"[van-browser-harness] NETWORK_GUARD_SERVICE_FAILED profile={alias}", flush=True)
                finally:
                    lock.release()
            time.sleep(NETGUARD_TICK_PAUSE_SECONDS)


NET_GUARDS = NetGuardRegistry()
GUARD_WRAPPER_TICK = GUARD_TICK_BODY
GUARD_WRAPPER_END = GUARD_END_BODY


def _run(alias: str, script: str, extra: dict[str, str] | None = None, *, required: bool = False,
         end: bool = False, role: str = "op") -> Any:
    """Run a fixed script. Under a lease's guard (unit G11) it runs wrapped: the guard is
    adopted or started first (``required``: an action refuses NETWORK_GUARD_UNAVAILABLE
    without it; a read proceeds), answers paused requests throughout, and its state comes back
    for the next script. Without a lease the script runs as it is."""
    lease = NET_GUARDS.current(alias)
    if lease is None:
        return run_harness(alias, script, extra)
    env = dict(extra or {})
    # ``role``: "op" (an operation's script), "tick" (the guard thread) or "end" (the lease ends).
    # Unit G15: ``acted``/``pending``/``midlease`` — a guard started for a lease already under
    # way carries what the lease knows (never a fresh guard that has not acted).
    env["VAN_BH_NETGUARD"] = json.dumps({**lease.policy, **lease.guard_policy(), "required": required,
                                         "end": end, "role": role})
    if lease.state is not None:
        env["VAN_BH_NETGUARD_STATE"] = json.dumps(lease.state)
    result = run_harness(alias, guard_wrapped(script), env)
    if not isinstance(result, dict):
        raise WorkerError("BROWSER_HARNESS_RESPONSE_INVALID", 502)
    lease.absorb(result.pop("__guard__", None), ending=end)
    if lease.pending is not None or lease.frozen:
        # Unit G13: the guard froze the page on a blocked/detected write — the egress proxy
        # stops serving the lease too, so nothing the frozen page sends leaves the zone.
        _revoke_lease_egress(lease)
    if "__error__" in result:
        network_error = (lease.state or {}).get("network_error_code")
        raise WorkerError("BROWSER_HARNESS_REQUEST_FAILED", 502,
                          diagnostic=failure_diagnostic(phase="actuation",
                              action_error="BROWSER_HARNESS_REQUEST_FAILED", network_error=network_error))
    return result


# ------------------------------------------------------------------------ egress proxy
#
# Unit G12 (owner answer 2026-09-30 after review I7: "Egress proxy (Recommended)"). The
# Harness-owned Chromium reaches the network only through the zone's egress proxy, which
# refuses WebSocket upgrades, non-GET requests and request bodies unless the task is admitted
# as mutating (and then only inside the task scope), and refuses any origin outside the task
# scope. The policy it enforces is the one this worker has just verified under the effect MAC;
# the proxy re-verifies the same MAC with its own copy of the fence key, so neither the page
# nor a local caller without the key can widen it. The zone firewall (firewall/*.nft) drops
# direct TCP and all UDP from the browser user, so the proxy cannot be bypassed.
EGRESS_SPKI_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")


def _egress_call(message: dict[str, Any]) -> dict[str, Any]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(EGRESS_CONTROL_SOCKET)
            sock.sendall(json.dumps(message, separators=(",", ":")).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n") and len(data) < 65536:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data)
    except (OSError, ValueError) as exc:
        raise WorkerError("EGRESS_PROXY_UNAVAILABLE", 503) from exc
    if not isinstance(reply, dict):
        raise WorkerError("EGRESS_PROXY_UNAVAILABLE", 503)
    return reply


def egress_proxy_flags(alias: str) -> tuple[str, ...]:
    """Chromium flags that route every request through this alias's egress-proxy listener.

    ``--proxy-bypass-list=<-loopback>`` removes Chromium's implicit loopback bypass, so a page
    cannot reach the zone's loopback services directly. ``--ignore-certificate-errors-spki-list``
    names the proxy's leaf key only (the interception certificates are trusted for this
    Chromium alone, never through a system or profile trust store). ``--disable-quic`` makes
    HTTP/3 fall back to TCP through the proxy. Without a configured proxy a development worker
    still disables QUIC; a trust-zone worker refuses to start Chromium.
    """
    if not EGRESS_CONTROL_SOCKET:
        if TRUST_ZONE:
            raise WorkerError("EGRESS_PROXY_UNCONFIGURED", 503)
        return ("--disable-quic",)
    reply = _egress_call({"op": "listener", "alias": alias})
    port, spki = reply.get("port"), reply.get("spki")
    if reply.get("ok") is not True or isinstance(port, bool) or not isinstance(port, int) \
            or not 1024 <= port <= 65535 or not isinstance(spki, str) or not EGRESS_SPKI_RE.fullmatch(spki):
        raise WorkerError("EGRESS_PROXY_UNAVAILABLE", 503)
    return (
        f"--proxy-server=http://127.0.0.1:{port}",
        "--proxy-bypass-list=<-loopback>",
        f"--ignore-certificate-errors-spki-list={spki}",
        "--disable-quic",
    )


def push_egress_policy(body: dict[str, Any], alias: str, scope: dict[str, Any] | None, claimed: bool) -> None:
    """Hand the task's policy, with the gateway's effect MAC, to the egress proxy before the
    action runs. The proxy refuses it without a valid MAC; either failure refuses the action."""
    if not EGRESS_CONTROL_SOCKET:
        if TRUST_ZONE:
            raise WorkerError("EGRESS_PROXY_UNCONFIGURED", 503)
        return
    reply = _egress_call({
        "op": "policy",
        "alias": alias,
        "lease_generation": body.get("lease_generation"),
        "lease_holder_id": body.get("lease_holder_id"),
        "task_id": str(body.get("task_id") or ""),
        "mutating": claimed,
        "task_scope": scope,
        "effect_mac": body.get("effect_mac"),
    })
    if reply.get("ok") is not True:
        raise WorkerError("EGRESS_POLICY_REFUSED", 503)


EGRESS_REVOKE_MAC_CONTEXT = "van-egress-revoke/1"


def egress_revoke_mac(key: bytes, alias: str, generation: int, holder_id: str, final: bool) -> str:
    """HMAC-SHA256 over a revocation of an alias's egress policy (unit G13). Same bytes as
    ``revoke_mac`` in egress_proxy.py; the key is the lease-fence key, as for the effect MAC."""
    message = f"{EGRESS_REVOKE_MAC_CONTEXT}\n{alias}\n{int(generation)}\n{holder_id}\n{'1' if final else '0'}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def revoke_egress_policy(alias: str, generation: int, holder: str, *, final: bool) -> None:
    """Unit G13 — take the proxy's policy away from a page lease.

    ``final=False`` at a lease's start: every older lease's policy for the alias is removed, so
    the new lease starts with nothing until its own policy is pushed. ``final=True`` when the
    lease ends (``/release``, a newer lease, idle expiry) or its guard froze the page on a
    blocked or detected write: the lease's policy is removed and the proxy refuses to install
    it again, so the frozen page gets nothing. Raises EGRESS_PROXY_UNAVAILABLE /
    EGRESS_REVOKE_REFUSED; the policy's TTL is the backstop when the proxy is unreachable."""
    if not EGRESS_CONTROL_SOCKET:
        return
    key = getattr(FENCE, "_key", None)
    reply = _egress_call({
        "op": "revoke",
        "alias": alias,
        "lease_generation": generation,
        "lease_holder_id": holder,
        "final": final,
        "revoke_mac": egress_revoke_mac(key, alias, generation, holder, final) if key is not None else None,
    })
    if reply.get("ok") is not True:
        raise WorkerError("EGRESS_REVOKE_REFUSED", 503)


# ------------------------------------------------------------------------ guard canary
#
# Unit G14 (owner answer 2026-09-30 after unit G13, "In-zone canary origin (Recommended)"):
# qualify.sh's guard canary serves its fixture from a dedicated ``*.internal`` name on the
# zone's private overlay, the egress proxy's only allowed non-global upstream, and it is
# "never reachable by a task scope". The Harness therefore refuses any call whose task scope
# (or target domain) names an overlay host (``*.internal``), TASK_SCOPE_RESERVED_HOST, unless
# the call is the canary's own: alias ``guard_canary``, task id ``van-guard-canary``,
# read-only, every scope entry the configured canary origin, and a valid canary MAC
# (``van-egress-canary/1`` under the lease-fence key; the proxy checks the same MAC when
# qualify.sh arms the exception). No gateway code computes that MAC context.
CANARY_ORIGIN = os.getenv("VAN_BROWSER_CANARY_ORIGIN", "")
CANARY_ADDRESS = os.getenv("VAN_BROWSER_CANARY_ADDRESS", "")
CANARY_ALIAS = "guard_canary"
CANARY_TASK_ID = "van-guard-canary"
CANARY_MAC_CONTEXT = "van-egress-canary/1"
RESERVED_HOST_SUFFIX = ".internal"


def reserved_host(host: str) -> bool:
    """A zone-overlay name (``*.internal``): never part of a task scope."""
    host = str(host or "").lower().rstrip(".")
    return host == RESERVED_HOST_SUFFIX[1:] or host.endswith(RESERVED_HOST_SUFFIX)


def canary_mac(key: bytes, alias: str, generation: int, holder_id: str, task_id: str,
               origin: str, address: str) -> str:
    """Same bytes as ``canary_mac`` in egress_proxy.py."""
    message = (f"{CANARY_MAC_CONTEXT}\n{alias}\n{int(generation)}\n{holder_id}\n{task_id}\n"
               f"{origin}\n{address}").encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def canary_config() -> tuple[str, str, str] | None:
    """(origin, host, address) of the configured canary, or None (then no call is the canary's)."""
    parts = _vs_parse(CANARY_ORIGIN) if CANARY_ORIGIN else None
    try:
        address = str(ipaddress.ip_address(CANARY_ADDRESS.strip()))
    except ValueError:
        return None
    if parts is None or parts[0] != "https" or parts[3] != "/" or not reserved_host(parts[1]):
        return None
    return _vs_origin(parts), parts[1], address


def reserved_scope_violation(body: dict[str, Any], alias: str) -> str | None:
    """None unless the call's scope or target domain names an overlay host and the call is not
    the guard canary's own (see above); then ``TASK_SCOPE_RESERVED_HOST``."""
    scope = body.get("task_scope")
    entries = scope.get("entries") if isinstance(scope, dict) and isinstance(scope.get("entries"), list) else []
    reserved = reserved_host(str(body.get("target_domain") or ""))
    parsed = []
    for entry in entries:
        raw = entry.get("origin") if isinstance(entry, dict) else None
        parts = _vs_parse(raw) if isinstance(raw, str) else None
        if parts is None and isinstance(raw, str) and RESERVED_HOST_SUFFIX in raw.lower():
            return "TASK_SCOPE_RESERVED_HOST"  # unparseable but names an overlay host
        parsed.append(parts)
        if parts is not None and reserved_host(parts[1]):
            reserved = True
    if not reserved:
        return None
    config, key = canary_config(), getattr(FENCE, "_key", None)
    if config is None or key is None or alias != CANARY_ALIAS or body.get("task_id") != CANARY_TASK_ID \
            or body.get("mutating") is True or not parsed:
        return "TASK_SCOPE_RESERVED_HOST"
    origin, host, address = config
    if str(body.get("target_domain") or "").lower().rstrip(".") != host \
            or any(p is None or p[3] != "/" or _vs_origin(p) != origin for p in parsed):
        return "TASK_SCOPE_RESERVED_HOST"
    generation, holder, mac = body.get("lease_generation"), body.get("lease_holder_id"), body.get("canary_mac")
    if isinstance(generation, bool) or not isinstance(generation, int) or not isinstance(holder, str) \
            or not isinstance(mac, str) or not hmac.compare_digest(
                mac, canary_mac(key, alias, generation, holder, CANARY_TASK_ID, origin, address)):
        return "TASK_SCOPE_RESERVED_HOST"
    return None


def assert_no_reserved_scope(body: dict[str, Any], alias: str) -> None:
    violation = reserved_scope_violation(body, alias)
    if violation:
        raise WorkerError(violation, 409)


def apply_lease_policy(lease: "GuardLease", body: dict[str, Any], alias: str) -> None:
    """Unit G13 — the one place a lease's network policy is set or changed (each action, or a
    read that carries the task scope): the in-browser guard's policy (unit G11) and the egress
    proxy's (unit G12) change together. A frozen lease pushes nothing: its proxy policy stays
    revoked."""
    policy = network_guard_policy(body, alias)
    if lease.pending is None and not lease.frozen:
        push_egress_policy(body, alias, policy["scope"], body.get("mutating") is True)
    lease.policy = policy


def _revoke_lease_egress(lease: "GuardLease") -> None:
    """Final revocation of a lease's proxy policy, once; failures are logged, never raised."""
    if lease.egress_revoked:
        return
    try:
        revoke_egress_policy(lease.alias, lease.generation, lease.holder, final=True)
        lease.egress_revoked = True
    except WorkerError as exc:
        print(f"[van-browser-harness] {exc.code} profile={lease.alias}", flush=True)


def _bound_script(body: str) -> str:
    """A fixed script: the bound prologue, then ``body`` run with typed refusals."""
    prologue = (
        BOUND_PROLOGUE_PY.replace("__VAN_HELPERS__", VAN_HELPERS_PY)
        .replace("__ELEMENTS_JS__", json.dumps(ELEMENTS_JS.strip()))
        .replace("__HIT_FN__", json.dumps(HIT_FN))
        .replace("__GUARD_FN__", json.dumps(GUARD_FN))
    )
    indented = "\n".join("    " + line for line in body.strip().splitlines())
    return prologue + "try:\n" + indented + "\nexcept _VanRefused as _exc:\n    _van_emit({\"refused\": str(_exc)})\n"


PAGE_INFO_SCRIPT = r"""
import json
info = page_info()
if "dialog" not in info:
    visible = js("document.body ? document.body.innerText.slice(0, 32768) : ''") or ""
    identity = js("(()=>{const e=document.querySelector('[data-van-account-identity],meta[name=\\\"van-account-identity\\\"]');return e ? (e.content || e.getAttribute('data-van-account-identity') || e.textContent || '') : '';})()") or ""
    info["extraction"] = {"visible_text": str(visible)[:32768]}
    if identity:
        info["account_identity"] = str(identity)[:256]
    try:
        snapshot = js(__ELEMENTS_LIST__) or {}
    except Exception:
        snapshot = {"elements_error": True}
    snapshot = snapshot if isinstance(snapshot, dict) else {"elements_error": True}
    # Review I5 E2 — session state is read over CDP, never from page JS (a page can redefine
    # Storage.prototype.length or indexedDB.databases). Counts only; no content is kept.
    from urllib.parse import urlsplit
    parts = urlsplit(str(info.get("url") or ""))
    host = (parts.hostname or "").lower().rstrip(".")
    origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") and host else ""
    labels = host.split(".")
    # The registrable domain, over-approximated as the last two labels: a sibling SSO host
    # (auth.example.com for docs.example.com) counts; over-inclusion only yields "unknown".
    site = ".".join(labels[-2:]) if len(labels) >= 2 and not host.replace(".", "").isdigit() else host
    cookies = None
    try:
        got = cdp("Network.getAllCookies")
        listed = got.get("cookies") if isinstance(got, dict) else None
        if isinstance(listed, list) and site:
            # Any cookie for the site, on any path or sibling host.
            cookies = any(
                isinstance(c, dict) and (lambda d: d == site or d.endswith("." + site))(str(c.get("domain") or "").lower().lstrip(".").rstrip("."))
                for c in listed
            )
    except Exception:
        cookies = None
    for key in ("storage_entries", "indexeddb_databases", "storage_usage_bytes"):
        snapshot[key] = None
    if origin:
        try:
            count = 0
            for local in (True, False):
                got = cdp("DOMStorage.getDOMStorageItems", storageId={"securityOrigin": origin, "isLocalStorage": local})
                entries = got.get("entries") if isinstance(got, dict) else None
                if not isinstance(entries, list):
                    raise ValueError("entries")
                count += len(entries)
            snapshot["storage_entries"] = count
        except Exception:
            pass
        try:
            got = cdp("IndexedDB.requestDatabaseNames", securityOrigin=origin)
            names = got.get("databaseNames") if isinstance(got, dict) else None
            if isinstance(names, list):
                snapshot["indexeddb_databases"] = len(names)
        except Exception:
            pass
        try:
            got = cdp("Storage.getUsageAndQuota", origin=origin)
            usage = got.get("usage") if isinstance(got, dict) else None
            if isinstance(usage, (int, float)) and not isinstance(usage, bool):
                snapshot["storage_usage_bytes"] = int(usage)
        except Exception:
            pass
    info["__van_snapshot__"] = snapshot
    info["__van_cookies__"] = cookies
info["harness_version"] = "0.1.13"
print("__VAN_JSON__" + json.dumps(info))
""".replace("__ELEMENTS_LIST__", json.dumps(elements_expression("list")))

DESCRIBE_SCRIPT = r"""
import json, os
__VAN_HELPERS__
info = page_info()
out = {"url": info.get("url"), "title": info.get("title")}
if "dialog" in info:
    out["dialog"] = True
else:
    # Review I5 MAJOR-2: the node is found once, bound by its CDP backendNodeId, and described
    # through that binding; /click, /press and /fill act on the same node, never a re-query.
    # Review I6 M3: everything below runs in a CDP isolated world (_van_world), so the page's
    # own scripts cannot redefine what the describe script reads.
    focus = os.environ.get("VAN_BH_FOCUS") == "1"
    loc = os.environ.get("VAN_BH_LOCATOR", "")
    ctx = _van_world()
    matches = 1
    if focus:
        expr = __FOCUS_JS__
    else:
        counted = cdp("Runtime.evaluate", expression="document.querySelectorAll(" + json.dumps(loc) + ").length", returnByValue=True, contextId=ctx)
        if counted.get("exceptionDetails"):
            out["describe"] = {"error": "LOCATOR_INVALID"}
        matches = (counted.get("result") or {}).get("value") or 0
        expr = "document.querySelector(" + json.dumps(loc) + ")"
    if "describe" not in out:
        found = cdp("Runtime.evaluate", expression=expr, returnByValue=False, contextId=ctx)
        obj = (found.get("result") or {}).get("objectId")
        if found.get("exceptionDetails"):
            out["describe"] = {"error": "LOCATOR_INVALID"}
        elif not obj:
            out["describe"] = {"element": None, "matches": 0}
        else:
            node = cdp("DOM.describeNode", objectId=obj)["node"]
            r = cdp("Runtime.callFunctionOn", objectId=obj, awaitPromise=True, returnByValue=True,
                    functionDeclaration="function(){ return (" + __ELEMENTS_JS__ + ")('element', this); }")
            el = ((r.get("result") or {}).get("value") or {}).get("element") if not r.get("exceptionDetails") else None
            if not isinstance(el, dict):
                out["describe"] = {"element": None, "matches": 0}
            else:
                # Author shadow roots only: <input>, <video> ... carry a user-agent one.
                el["shadow_host"] = any(r.get("shadowRootType") in ("open", "closed") for r in node.get("shadowRoots") or [])
                box = el.get("_box") or {}
                occluded = None
                if box.get("in_viewport"):
                    try:
                        at = cdp("DOM.getNodeForLocation", x=int(box["x"]), y=int(box["y"]), includeUserAgentShadowDOM=False)
                        hit = _van_hit_object(obj, at["backendNodeId"], ctx)
                        v = cdp("Runtime.callFunctionOn", objectId=obj, functionDeclaration=__HIT_FN__,
                                arguments=[{"objectId": hit}], returnByValue=True)
                        occluded = ((v.get("result") or {}).get("value")) not in ("SELF", "DESCENDANT")
                    except Exception:
                        occluded = True
                el["occluded"] = occluded
                out["describe"] = {
                    "element": el, "matches": matches, "page_url": _van_frame_url() or el.get("_url"),
                    "binding": {"backend_node_id": int(node["backendNodeId"]), "digest": _van_digest(el)},
                }
print("__VAN_JSON__" + json.dumps(out))
""".replace("__VAN_HELPERS__", VAN_HELPERS_PY).replace("__ELEMENTS_JS__", json.dumps(ELEMENTS_JS.strip())).replace(
    "__FOCUS_JS__", json.dumps(FOCUS_JS)).replace("__HIT_FN__", json.dumps(HIT_FN))


def shape_page_info(result: dict[str, Any]) -> dict[str, Any]:
    """Turn the raw harness page_info into the published shape (elements + session facts)."""
    snapshot = result.pop("__van_snapshot__", None)
    cookies = tri_state(result.pop("__van_cookies__", None))
    if not isinstance(snapshot, dict):
        # A native dialog is open (or the script could not run): nothing is observable.
        result["elements"] = []
        result["elements_truncated"] = False
        result.update({"authenticated": None, "cookies_present": None, "authentication_basis": "UNKNOWN"})
        return result
    elements, truncated = sanitize_elements(snapshot.get("elements"))
    result["elements"] = elements
    result["elements_truncated"] = bool(truncated or snapshot.get("elements_truncated") is True)
    if snapshot.get("elements_error"):
        result["elements_error"] = True
    result.update(session_facts(snapshot, str(result.get("account_identity") or ""), cookies))
    return result


def page_info_result(alias: str, domain: str) -> dict[str, Any]:
    result = _run(alias, PAGE_INFO_SCRIPT)
    if not isinstance(result, dict):
        raise WorkerError("BROWSER_PAGE_INFO_INVALID", 502)
    current = str(result.get("url") or "")
    if current and current != "about:blank":
        assert_url_in_domain(current, domain)
    return shape_page_info(result)


def describe(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    """Resolve one locator — or, with ``focus: true``, the focused element — to the element
    shape page_info reports, bound to that node (review I4, I5 MAJOR-2/-3).

    The element is the one the Harness acts on for this locator (querySelector's first
    match), reported under the locator exactly as given, with ``binding`` (its CDP
    backendNodeId and the digest of what was classified) and ``page_url``. /click, /press
    and /fill take the binding back and act on that node only.
    """
    focus = body.get("focus") is True
    locator = "(focused)" if focus else str(body.get("locator") or "")
    if not locator or len(locator) > MAX_LOCATOR_LEN:
        raise WorkerError("LOCATOR_REQUIRED", 422)
    env = {"VAN_BH_FOCUS": "1"} if focus else {"VAN_BH_LOCATOR": locator}
    result = _run(alias, DESCRIBE_SCRIPT, env)
    if not isinstance(result, dict):
        raise WorkerError("BROWSER_DESCRIBE_INVALID", 502)
    current = str(result.get("url") or "")
    if current and current != "about:blank":
        assert_url_in_domain(current, domain)
    described = result.get("describe") if isinstance(result.get("describe"), dict) else {}
    if described.get("error") == "LOCATOR_INVALID":
        raise WorkerError("LOCATOR_INVALID", 422)
    raw = described.get("element")
    element = sanitize_element({**raw, "locator": locator} if isinstance(raw, dict) else raw)
    binding = described.get("binding") if isinstance(described.get("binding"), dict) else None
    if element is not None:
        element["locator"] = locator
        # Unknown (off-screen) is not "occluded"; the click-time hit test is authoritative.
        element["occluded"] = raw.get("occluded") is True
        element["shadow_host"] = raw.get("shadow_host") is not False
    node_id = binding.get("backend_node_id") if binding else None
    digest = binding.get("digest") if binding else None
    matches = described.get("matches")
    return {
        "url": result.get("url"), "title": result.get("title"), "element": element,
        "matches": matches if isinstance(matches, int) and not isinstance(matches, bool) else 0,
        "binding": (
            {"backend_node_id": node_id, "digest": digest}
            if element is not None and isinstance(node_id, int) and not isinstance(node_id, bool)
            and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None
        ),
        "page_url": described.get("page_url") if isinstance(described.get("page_url"), str) else None,
        "harness_version": HARNESS_VERSION,
    }


def _guarded_script(body: str) -> str:
    """A fixed unbound script whose input runs under the lease's network-effect guard (the
    guard itself comes from the wrapper every lease script runs in, ``guard_wrapped``)."""
    prologue = "import json, os\n" + VAN_HELPERS_PY + "\nclass _VanRefused(Exception):\n    pass\n"
    indented = "\n".join("    " + line for line in body.strip().splitlines())
    emit = "\ndef _van_emit(payload):\n    print(\"__VAN_JSON__\" + json.dumps(payload))\n"
    return (prologue + emit + "try:\n" + indented + "\nexcept _VanRefused as _exc:\n"
            "    _van_emit({\"refused\": str(_exc)})\n")


NAVIGATE_SCRIPT = _guarded_script(r"""
url = os.environ["VAN_BH_URL"]
def _go():
    # Always the attached tab (browser-harness's new_tab() reuses a blank one the same way):
    # a new tab would be outside the guard, which fails its document as a POPUP.
    goto_url(url)
    wait_for_load()
# Not an automated input event: a /navigate's load-time traffic of a read-only task is
# background (owner answer after review I7); the window is open for a mutating task.
_van_net_verdict(_van_net_run(_go, input_event=False))
_van_emit({"navigated": True})
""")

SCROLL_SCRIPT = _guarded_script(r"""
info = page_info()
x = max(0, int(info.get("w", 0)) // 2)
y = max(0, int(info.get("h", 0)) // 2)
_van_net_verdict(_van_net_run(lambda: scroll(x, y, dy=int(os.environ["VAN_BH_DY"]), dx=int(os.environ["VAN_BH_DX"]))))
print("__VAN_JSON__" + json.dumps({"scrolled": True}))
""")

UPLOAD_SCRIPT = _guarded_script(r"""
selector = os.environ["VAN_BH_LOCATOR"]
doc = cdp("DOM.getDocument", depth=1)
node = cdp("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector=selector)
if not node.get("nodeId"):
    raise RuntimeError("upload locator not found")
_van_net_verdict(_van_net_run(lambda: cdp("DOM.setFileInputFiles", nodeId=node["nodeId"], files=[os.environ["VAN_BH_UPLOAD"]])))
print("__VAN_JSON__" + json.dumps({"uploaded": True}))
""")


def navigate(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    url = assert_url_in_domain(str(body.get("url") or ""), domain)
    _assert_scope(body, url, "NAVIGATE")
    # The navigation and the landing check after it (review I6 M3: judged where it lands) run
    # under the lease's network-effect guard.
    _act_then_land(alias, NAVIGATE_SCRIPT, {"VAN_BH_URL": url}, body, land_after_any_refusal=True)
    return page_info_result(alias, domain)


def _binding_env(body: dict[str, Any]) -> dict[str, str]:
    """The bound node and the task scope an actuation carries (review I5 MAJOR-2, owner
    decision 2026-09-30). Absent either, the script refuses (TARGET_BINDING_REQUIRED /
    TASK_SCOPE_REQUIRED) before touching the page."""
    binding = body.get("binding") if isinstance(body.get("binding"), dict) else None
    scope = body.get("task_scope") if isinstance(body.get("task_scope"), dict) else None
    return {"VAN_BH_BINDING": json.dumps(binding), "VAN_BH_SCOPE": json.dumps(scope)}


def _refusal_code(raw: str) -> str:
    """The typed code of a script refusal. A network-guard refusal keeps its kind, which is
    from a closed vocabulary (``NETWORK_WRITE_KINDS``) — never page data."""
    head, _, tail = raw.partition(":")
    if head in ("NETWORK_WRITE_BLOCKED", "NETWORK_WRITE_DETECTED"):
        return head + ":" + (tail if tail in NETWORK_WRITE_KINDS else "OTHER")
    return head[:64]


def _refused(result: Any) -> None:
    """A bound script's typed refusal becomes a 409 carrying the code (nothing was actuated,
    or the actuation was cancelled by the guard before the page saw it)."""
    if isinstance(result, dict) and isinstance(result.get("refused"), str):
        raise WorkerError(_refusal_code(result["refused"]), 409)


#: Review I6 M3 — where the browser actually lands. After every navigate, click, press and
#: fill the Harness waits for the main frame's committed URL (CDP, never page JS) to stop
#: changing, then checks it against the task scope. A page that navigated itself out of
#: scope (an onclick ``location=``, an href swapped on pointerdown, a redirect, a link whose
#: href the page's own scripts lied about) is closed — the tab is navigated to about:blank,
#: so nothing further runs on it — and the action is reported as TASK_SCOPE_LANDED_*: the
#: router's lane 4, never a success. about:blank itself is not a page and is not refused.
LANDING_SETTLE_MAX_SECONDS = 3.0
LANDING_SETTLE_QUIET_SECONDS = 0.4
LANDING_SCRIPT = r"""
import json, os, time
__VAN_HELPERS__
scope = json.loads(os.environ["VAN_BH_SCOPE"])
deadline = time.monotonic() + __SETTLE_MAX__
quiet = __SETTLE_QUIET__
last, since = None, time.monotonic()
while True:
    url, now = _van_frame_url(), time.monotonic()
    if url != last:
        last, since = url, now
    elif now - since >= quiet or now >= deadline:
        break
    time.sleep(0.05)
violation = None
landed_source = "frame"
landed_url = last
if last != "about:blank":
    violation = _van_scope_violation(scope, last, "LANDED")
    if not violation and "_van_doc_url" in globals():
        # Review I7 minor 6: and where the last cross-document commit put it.
        doc = _van_doc_url()
        if doc and doc != "about:blank":
            violation = _van_scope_violation(scope, doc, "LANDED")
            if violation:
                landed_source, landed_url = "document", doc
scheme = str(landed_url or "").partition(":")[0].lower()
scheme = scheme if scheme in __FAILURE_SCHEMES__ else "other"
net = globals().get("_VAN_NET")
network_error = getattr(net, "network_error_code", None)
closed = False
if violation:
    try:
        cdp("Page.navigate", url="about:blank")
        until = time.monotonic() + 2.0
        while not closed and time.monotonic() < until:
            closed = _van_frame_url() == "about:blank"
            if not closed:
                time.sleep(0.05)
    except Exception:
        closed = False
print("__VAN_JSON__" + json.dumps({"landed_in_scope": violation is None, "violation": violation, "closed": closed,
    "landed_scheme": scheme, "landed_source": landed_source, "network_error_code": network_error}))
""".replace("__VAN_HELPERS__", VAN_HELPERS_PY).replace(
    "__FAILURE_SCHEMES__", repr(sorted(FAILURE_SCHEMES))).replace(
    "__SETTLE_MAX__", repr(LANDING_SETTLE_MAX_SECONDS)).replace("__SETTLE_QUIET__", repr(LANDING_SETTLE_QUIET_SECONDS))

#: Refusals raised after the page may already have received the input.
POST_ACTUATION_REFUSALS = frozenset({"TARGET_MOVED_DURING_ACTUATION", "TARGET_NOT_ACTIVATED"})


#: The landing check runs under the lease's guard, in the action's window (it is the tail of
#: the action: a mutating task's in-scope writes while the browser lands still pass).
GUARDED_LANDING_SCRIPT = (
    "import json, os\n_LANDING_SRC = " + json.dumps(LANDING_SCRIPT) + "\n"
    + "try:\n"
    + "    _van_net_verdict(_van_net_run(lambda: exec(compile(_LANDING_SRC, '<van-landing>', 'exec'), globals()), input_event=False))\n"
    + "except _VanRefused as _exc:\n"
    + "    print(\"__VAN_JSON__\" + json.dumps({\"refused\": str(_exc)}))\n"
)


def _landing_check(alias: str, body: dict[str, Any]) -> None:
    """Raise TASK_SCOPE_LANDED_* (409) when the page the action left the browser on is
    outside the task scope (it has been closed), or when that cannot be established. Runs
    under the lease's network-effect guard; a write blocked while landing is
    NETWORK_WRITE_BLOCKED:<kind> (and the page is frozen)."""
    scope = body.get("task_scope") if isinstance(body.get("task_scope"), dict) else None
    result = _run(alias, GUARDED_LANDING_SCRIPT, {"VAN_BH_SCOPE": json.dumps(scope)}, required=True)
    _refused(result)
    if isinstance(result, dict) and result.get("landed_in_scope") is True:
        return
    violation = result.get("violation") if isinstance(result, dict) else None
    code = violation if isinstance(violation, str) and violation.startswith("TASK_SCOPE_") else "TASK_SCOPE_LANDED_URL_UNKNOWN"
    raise WorkerError(code[:64], 409, diagnostic=failure_diagnostic(phase="landing", landing=result))


def _act_then_land(alias: str, script: str, env: dict[str, str], body: dict[str, Any],
                   *, land_after_any_refusal: bool = False) -> None:
    """Run an action script, then check where the browser landed. A refusal before any input
    reached the page is returned as is; after one that may have (or a failed script) an
    out-of-scope landing is the more serious fact and is reported instead.

    Unit G11: the action and the landing check run under the lease's guard, which neither
    of them ends. After a blocked or detected write (or a guard that failed) the page has
    already been frozen (about:blank, workers and popups gone): that code is reported and no
    landing check runs on the frozen page."""
    try:
        _refused(_run(alias, script, env, required=True))
    except WorkerError as exc:
        if exc.code.startswith(NETWORK_FREEZE_PREFIXES):
            raise
        if land_after_any_refusal or exc.code in POST_ACTUATION_REFUSALS or exc.status >= 500:
            if exc.diagnostic is None:
                exc.diagnostic = failure_diagnostic(phase="actuation", action_error=exc.code)
            try:
                _landing_check(alias, body)
            except WorkerError as landing_error:
                diagnostic = dict(landing_error.diagnostic or failure_diagnostic(phase="landing"))
                diagnostic["action_error_code"] = exc.code if exc.code in ACTION_FAILURE_CODES else "WORKER_ACTION_FAILED"
                original_network = (exc.diagnostic or {}).get("network_error_code")
                if isinstance(original_network, str) and original_network in NETWORK_FAILURE_CODES and not diagnostic.get("network_error_code"):
                    diagnostic["network_error_code"] = original_network
                landing_error.diagnostic = diagnostic
                raise landing_error from exc
        raise
    _landing_check(alias, body)


CLICK_SCRIPT = _bound_script(r"""
binding = json.loads(os.environ["VAN_BH_BINDING"])
scope = json.loads(os.environ["VAN_BH_SCOPE"])
obj, el = _van_bind(binding, scope)
x, y = _van_hit(obj, el)
guard = _van_guard(obj)
net = _van_net_run(lambda: click_at_xy(x, y))
done = _van_finish_after_net(guard, net)
if not done.get("navigated") and "click" not in (done.get("seen") or []):
    raise _VanRefused("TARGET_NOT_ACTIVATED")
_van_emit({"clicked": True})
""")


def click(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    """Review I5 MAJOR-2 — click the *bound* node, at a point where it is the node hit.

    The node comes from the ``binding`` /describe returned (CDP backendNodeId), not from the
    locator: re-querying the selector let the page swap which element matched between the
    classification and the click. Before the click the Harness re-describes the node and
    refuses when it is detached (TARGET_BINDING_LOST), no longer what was classified
    (TARGET_CHANGED), hidden or off-screen, the page is outside the task scope
    (TASK_SCOPE_*), or the node at its centre — through open and closed shadow roots — is
    neither it nor a non-interactive descendant of it (TARGET_NOT_HIT: an overlay, a wrapper
    around another control, a shadow host). During the click a guard cancels any event that
    does not reach the bound node (TARGET_MOVED_DURING_ACTUATION).
    """
    locator = str(body.get("locator") or "")
    if not locator or len(locator) > 2048:
        raise WorkerError("LOCATOR_REQUIRED", 422)
    _act_then_land(alias, CLICK_SCRIPT, {"VAN_BH_LOCATOR": locator, **_binding_env(body)}, body)
    return page_info_result(alias, domain)


FILL_SCRIPT = _bound_script(r"""
binding = json.loads(os.environ["VAN_BH_BINDING"])
scope = json.loads(os.environ["VAN_BH_SCOPE"])
obj, el = _van_bind(binding, scope)
focused = _van_call(obj, "function(){ this.focus(); let a = document.activeElement; while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement; if (a !== this) return false; if (typeof this.select === 'function') this.select(); else { const r = document.createRange(); r.selectNodeContents(this); const s = getSelection(); s.removeAllRanges(); s.addRange(r); } return true; }").get("value")
if focused is not True:
    raise _VanRefused("TARGET_NOT_FOCUSABLE")
guard = _van_guard(obj)
net = _van_net_run(lambda: cdp("Input.insertText", text=os.environ["VAN_BH_SECRET"]))
_van_finish_after_net(guard, net)
_van_emit({"filled": True})
""")


def fill(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    """Fill the *bound* field (review I5 MAJOR-2): focused through its binding, verified to
    hold focus, then the referenced secret inserted — never typed into whatever a re-queried
    selector matches."""
    locator = str(body.get("locator") or "")
    if not locator or len(locator) > 2048:
        raise WorkerError("LOCATOR_REQUIRED", 422)
    secret = resolve_secret(body.get("value_ref"))
    _act_then_land(alias, FILL_SCRIPT, {"VAN_BH_LOCATOR": locator, "VAN_BH_SECRET": secret, **_binding_env(body)}, body)
    return page_info_result(alias, domain)


PRESS_SCRIPT = _bound_script(r"""
binding = json.loads(os.environ["VAN_BH_BINDING"])
scope = json.loads(os.environ["VAN_BH_SCOPE"])
obj, el = _van_bind(binding, scope)
still = _van_call(obj, "function(){ let a = document.activeElement; while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement; return (a || document.body) === this; }").get("value")
if still is not True:
    raise _VanRefused("FOCUS_CHANGED")
guard = _van_guard(obj)
net = _van_net_run(lambda: press_key(os.environ["VAN_BH_KEY"]))
_van_finish_after_net(guard, net)
_van_emit({"pressed": True})
""")


def press(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    """Review I5 MAJOR-3 — press a key into the *bound* focused element.

    The gateway classified the key against ``document.activeElement`` (/describe with
    ``focus: true``): Enter/Space as a click on it, other keys in a field as a fill. The
    Harness refuses when focus has moved off that node (FOCUS_CHANGED), it changed, or the
    page left the task scope, and cancels any activation that does not reach it.
    """
    key = str(body.get("key") or "")
    if not key or len(key) > 64:
        raise WorkerError("KEY_REQUIRED", 422)
    _act_then_land(alias, PRESS_SCRIPT, {"VAN_BH_KEY": key, **_binding_env(body)}, body)
    return page_info_result(alias, domain)


def _require_scope(body: dict[str, Any]) -> dict[str, Any]:
    """Review I6 m2 — every mutating operation carries the task scope. Absent (or empty), the
    Harness refuses before touching the page (it no longer fails open on /navigate,
    /scroll or /upload; /click, /press and /fill already refused in the bound script)."""
    scope = body.get("task_scope")
    if not isinstance(scope, dict) or not isinstance(scope.get("entries"), list) or not scope["entries"]:
        raise WorkerError("TASK_SCOPE_REQUIRED", 409)
    assert_no_reserved_scope(body, str(body.get("profile_alias") or ""))  # unit G14
    return scope


def _assert_scope(body: dict[str, Any], url: str, what: str) -> None:
    """Task-scope rule (owner-confirmed 2026-09-30: docs/decisions/OWNER-DECISION-20260930-
    BROWSER-TASK-SCOPE.md, confirmation block; auth-20260930-owner-explicit-task-scope-
    confirmation) — the Harness re-checks the destination/page of a navigate, scroll or
    upload against the task scope it must receive with the call."""
    violation = _van_scope_violation(_require_scope(body), url, what)
    if violation:
        raise WorkerError(violation, 409)


#: The committed main-frame URL over CDP (review I6 M3), for the page checks of /scroll and
#: /upload.
FRAME_URL_SCRIPT = r"""
import json
__VAN_HELPERS__
# Review I7 minor 6: and the document's last cross-document commit (under a lease's guard,
# tracked from Page.frameNavigated; otherwise its navigation timing entry).
print("__VAN_JSON__" + json.dumps({"url": _van_frame_url(),
                                   "doc_url": _van_doc_url() if "_van_doc_url" in globals() else ""}))
""".replace("__VAN_HELPERS__", VAN_HELPERS_PY)


def _assert_page_in_scope(body: dict[str, Any], alias: str) -> None:
    _require_scope(body)
    result = _run(alias, FRAME_URL_SCRIPT)
    result = result if isinstance(result, dict) else {}
    frame = str(result.get("url") or "")
    _assert_scope(body, frame, "PAGE")
    doc = str(result.get("doc_url") or "")
    if doc and doc != "about:blank" and frame != "about:blank":
        _assert_scope(body, doc, "PAGE")


def scroll_page(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    request = body.get("request") if isinstance(body.get("request"), dict) else {}
    dx = int(request.get("x", request.get("delta_x", 0)) or 0)
    dy = int(request.get("y", request.get("delta_y", 0)) or 0)
    if abs(dx) > 20000 or abs(dy) > 20000:
        raise WorkerError("SCROLL_DELTA_OUT_OF_RANGE", 422)
    _assert_page_in_scope(body, alias)
    _refused(_run(alias, SCROLL_SCRIPT, {"VAN_BH_DX": str(dx), "VAN_BH_DY": str(dy)}, required=True))
    return page_info_result(alias, domain)


def screenshot(alias: str, domain: str) -> dict[str, Any]:
    script = r"""
import hashlib, json
p = capture_screenshot(max_dim=1800)
with open(p, "rb") as f:
    data = f.read()
print("__VAN_JSON__" + json.dumps({"screenshot_digest": hashlib.sha256(data).hexdigest(), "size_bytes": len(data), "contains_secrets": False}))
"""
    result = _run(alias, script)
    info = page_info_result(alias, domain)
    return {**result, "url": info.get("url"), "title": info.get("title")}


def wait(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    condition = body.get("condition") if isinstance(body.get("condition"), dict) else {}
    kind = str(condition.get("kind") or "load")
    if kind == "load":
        # Unit G11: the wait answers the lease guard's paused requests (the page's loads are
        # held until someone does), outside any action window.
        _run(alias, 'import json\n_van_net_serve(lambda: wait_for_load(timeout=10)) if "_van_net_serve" in globals() else wait_for_load(timeout=10)\nprint("__VAN_JSON__"+json.dumps({"waited":"load"}))\n')
    elif kind == "selector":
        selector = str(condition.get("selector") or "")
        if not selector or len(selector) > 2048:
            raise WorkerError("WAIT_SELECTOR_REQUIRED", 422)
        _run(
            alias,
            'import json,os\n_w={}\n_f=lambda: _w.setdefault("ok", wait_for_element(os.environ["VAN_BH_LOCATOR"],timeout=10))\n_van_net_serve(_f) if "_van_net_serve" in globals() else _f()\nprint("__VAN_JSON__"+json.dumps({"waited":"selector","matched":bool(_w.get("ok"))}))\n',
            {"VAN_BH_LOCATOR": selector},
        )
    elif kind == "milliseconds":
        ms = int(condition.get("value", 0) or 0)
        if ms < 0 or ms > 10000:
            raise WorkerError("WAIT_DURATION_OUT_OF_RANGE", 422)
        if NET_GUARDS.current(alias) is not None:
            # Unit G11: under a lease the wait is spent answering the guard's paused requests.
            _run(alias, 'import json\n_VAN_NET.service(' + repr(ms / 1000) + ') if _VAN_NET is not None else __import__("time").sleep(' + repr(ms / 1000) + ')\nprint("__VAN_JSON__"+json.dumps({"waited":"milliseconds"}))\n')
        else:
            time.sleep(ms / 1000)
    else:
        raise WorkerError("WAIT_KIND_UNSUPPORTED", 422)
    return page_info_result(alias, domain)


def upload(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    locator = str(body.get("locator") or "")
    if not locator or len(locator) > 2048:
        raise WorkerError("LOCATOR_REQUIRED", 422)
    _assert_page_in_scope(body, alias)
    path = resolve_upload(body.get("file_ref"))
    _refused(_run(alias, UPLOAD_SCRIPT, {"VAN_BH_LOCATOR": locator, "VAN_BH_UPLOAD": str(path)}, required=True))
    return page_info_result(alias, domain)


def tabs(alias: str, domain: str) -> dict[str, Any]:
    script = r"""
import json
items = [{"targetId": str(t.get("targetId") or ""), "title": str(t.get("title") or "")[:512], "url": str(t.get("url") or "")[:4096]} for t in list_tabs()]
print("__VAN_JSON__" + json.dumps({"tabs": items}))
"""
    result = _run(alias, script)
    safe = []
    for tab in result.get("tabs", []):
        url = str(tab.get("url") or "")
        if url.startswith(("http://", "https://")):
            try:
                assert_url_in_domain(url, domain)
            except WorkerError:
                continue
        safe.append(tab)
    return {"tabs": safe, "harness_version": HARNESS_VERSION}


def network_candidates(body: dict[str, Any], alias: str, domain: str) -> dict[str, Any]:
    """Read-only endpoint candidates from the live page's Resource Timing buffer.

    Query strings, fragments, headers, cookies and bodies never leave the worker.
    This is discovery metadata, not authority to call the discovered endpoint.
    """
    script = r"""
import json
expr = "(()=>{const out=[];for(const e of performance.getEntriesByType('resource').slice(-512)){try{const u=new URL(e.name,location.href);if(u.protocol!=='http:'&&u.protocol!=='https:')continue;out.push({url:u.origin+u.pathname,initiator_type:String(e.initiatorType||'other')});}catch(_){}}return out;})()"
items = js(expr) or []
print("__VAN_JSON__" + json.dumps({"candidates": items[:512]}))
"""
    result = _run(alias, script)
    if not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
        raise WorkerError("BROWSER_NETWORK_CANDIDATES_INVALID", 502)
    candidates = []
    for item in result.get("candidates", []):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")[:4096]
        initiator = str(item.get("initiator_type") or "other")[:64]
        try:
            parsed = urlparse(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None):
                continue
            # Defense at the projection boundary, independent of the page script.
            _ = parsed.port
            public_url = parsed._replace(query="", fragment="").geturl()
        except ValueError:
            continue
        candidates.append({"url": public_url, "initiator_type": initiator})
    return {"candidates": candidates[:512], "harness_version": HARNESS_VERSION}

OPERATIONS = {
    "/navigate": navigate,
    "/network_candidates": network_candidates,
    "/click": click,
    "/fill": fill,
    "/press": press,
    "/scroll": scroll_page,
    "/wait": wait,
    "/upload": upload,
}


FENCE_MAC_CONTEXT = "van-harness-fence/1"
MIN_FENCE_KEY_BYTES = 32


def fence_mac(key: bytes, alias: str, generation: int, holder_id: str) -> str:
    """HMAC-SHA256 the gateway sends with a fence (review I5 F3); same bytes on both sides."""
    message = f"{FENCE_MAC_CONTEXT}\n{alias}\n{int(generation)}\n{holder_id}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def load_fence_key(path: str) -> bytes | None:
    """The fence key from ``path`` (surrounding whitespace stripped), or None when unset.

    A configured path that is unreadable or holds fewer than 32 bytes is an error: the
    caller fails closed rather than running unauthenticated.
    """
    if not path:
        return None
    key = Path(path).read_bytes().strip()
    if len(key) < MIN_FENCE_KEY_BYTES:
        raise ValueError("fence key shorter than 32 bytes")
    return key


class LeaseFence:
    """Refuse actions under a stale page-lease generation (review I3 MAJOR-3, I4 MINOR-A, I5).

    The gateway's broker increments a profile's lease generation on every acquisition and
    sends the generation an action runs under (``lease_generation`` + ``lease_holder_id``).
    The worker remembers the newest generation it has seen per profile and refuses any
    fenced action carrying an older one (or the same one under another holder), so work
    still holding a lease the profile has since been re-leased past is not applied to the
    new holder's page.

    Review I4 MINOR-A — the fence works both ways:

    * A *mutating* operation (``MUTATING_OPERATIONS``) without a generation is refused
      (``LEASE_FENCE_REQUIRED``). Reads may be unfenced; a fenced read is still checked.
    * The newest generation is persisted per profile under ``VAN_HARNESS_STATE_ROOT``
      (written and fsynced *before* the action runs). Unreadable state refuses the action.

    Review I5:

    * F1 — ``admit`` holds the profile's lock from the check until the operation has been
      applied, so the check is atomic with the apply: once a newer generation has been
      admitted no older one can still be applying, and an older call that is applying
      finishes before the newer one is checked.
    * F2 — every profile that has ever been fenced is listed in a manifest next to the
      state files, and bootstrap.sh writes an install marker. A state file missing for a
      listed profile, or a manifest missing while the install marker exists, refuses the
      call (``LEASE_FENCE_STATE_MISSING``, 503) instead of re-admitting any generation.
      First boot (empty manifest, or no manifest and no install marker) admits.
    * F3 — with a key configured every fence must carry ``lease_mac`` =
      HMAC-SHA256(key, alias, generation, holder); a local caller without the key cannot
      advance the fence to lock the real holder out. ``require_mac`` without a key (a
      production worker whose key is missing or unreadable) refuses every fenced call.

    Owner interactive input does not travel through this worker: it is the browser stream
    host / control agent path, fenced by the interactive control lease and its control
    generation (``InteractiveSessionService.assert_may_actuate``).
    """

    FILE_PREFIX = "lease-fence-"
    MANIFEST = "lease-fence-manifest.json"

    def __init__(
        self,
        state_root: Path | None = None,
        *,
        key: bytes | None = None,
        require_mac: bool = False,
        install_marker: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._profile_locks: dict[str, threading.RLock] = {}
        self._newest: dict[str, tuple[int, str]] = {}
        self._state_root = state_root
        self._key = key
        self._require_mac = require_mac or key is not None
        self._install_marker = install_marker

    def _path(self, alias: str) -> Path | None:
        if self._state_root is None:
            return None
        return safe_child(self._state_root, f"{self.FILE_PREFIX}{alias}.json")

    def _manifest_path(self) -> Path | None:
        return None if self._state_root is None else self._state_root / self.MANIFEST

    def _manifest(self) -> set[str] | None:
        """Profiles that have a persisted fence; None when there is no manifest."""
        path = self._manifest_path()
        if path is None or not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            aliases = data["aliases"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise WorkerError("LEASE_FENCE_STATE_INVALID", 503) from exc
        if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            raise WorkerError("LEASE_FENCE_STATE_INVALID", 503)
        return set(aliases)

    def _load(self, alias: str) -> tuple[int, str] | None:
        if alias in self._newest:
            return self._newest[alias]
        path = self._path(alias)
        if path is None:
            return None
        manifest = self._manifest()
        if not path.exists():
            if manifest is None:
                if self._install_marker is not None and self._install_marker.exists():
                    # Installed, but the whole fence state is gone: not a first boot.
                    raise WorkerError("LEASE_FENCE_STATE_MISSING", 503)
                return None
            if alias in manifest:
                raise WorkerError("LEASE_FENCE_STATE_MISSING", 503)
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            generation, holder = data["generation"], data["holder_id"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise WorkerError("LEASE_FENCE_STATE_INVALID", 503) from exc
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1 or not isinstance(holder, str):
            raise WorkerError("LEASE_FENCE_STATE_INVALID", 503)
        self._newest[alias] = (generation, holder)
        return self._newest[alias]

    @staticmethod
    def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _store(self, alias: str, generation: int, holder: str) -> None:
        path = self._path(alias)
        if path is not None:
            try:
                # State first, then the manifest entry: a crash between the two leaves state
                # without an entry (still enforced), never an entry without state.
                self._write_atomic(path, {"profile_alias": alias, "generation": generation, "holder_id": holder})
                manifest = self._manifest() or set()
                if alias not in manifest:
                    self._write_atomic(self._manifest_path(), {"schema_version": 1, "aliases": sorted(manifest | {alias})})
            except OSError as exc:
                raise WorkerError("LEASE_FENCE_STATE_UNWRITABLE", 503) from exc
        self._newest[alias] = (generation, holder)

    def _verify_mac(self, alias: str, generation: int, holder: str, body: dict[str, Any]) -> None:
        if self._key is None:
            if self._require_mac:
                raise WorkerError("LEASE_FENCE_KEY_UNCONFIGURED", 503)
            return
        mac = body.get("lease_mac")
        if not isinstance(mac, str) or not hmac.compare_digest(
            mac, fence_mac(self._key, alias, generation, holder)
        ):
            raise WorkerError("LEASE_FENCE_MAC_INVALID", 403)

    def profile_lock(self, alias: str) -> threading.RLock:
        with self._lock:
            return self._profile_locks.setdefault(alias, threading.RLock())

    def check(self, alias: str, body: dict[str, Any], mutating: bool = True) -> None:
        raw = body.get("lease_generation")
        if raw is None:
            if mutating:
                raise WorkerError("LEASE_FENCE_REQUIRED", 428)
            return
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise WorkerError("LEASE_GENERATION_INVALID", 422)
        holder = body.get("lease_holder_id")
        if not isinstance(holder, str) or not holder or len(holder) > 128:
            raise WorkerError("LEASE_HOLDER_REQUIRED", 422)
        self._verify_mac(alias, raw, holder, body)
        with self._lock:
            newest = self._load(alias)
            if newest is not None:
                if raw < newest[0]:
                    raise WorkerError("LEASE_GENERATION_STALE", 409)
                if raw == newest[0] and holder != newest[1]:
                    # One generation has exactly one holder.
                    raise WorkerError("LEASE_GENERATION_STALE", 409)
                if newest == (raw, holder):
                    return
            self._store(alias, raw, holder)

    @contextlib.contextmanager
    def admit(self, alias: str, body: dict[str, Any], mutating: bool = True):
        """Check the fence and keep the profile locked until the operation has run (I5 F1)."""
        with self.profile_lock(alias):
            self.check(alias, body, mutating)
            yield


#: Operations that change the page. Each must carry the lease generation it runs under.
MUTATING_OPERATIONS = frozenset({"/navigate", "/click", "/fill", "/press", "/scroll", "/upload"})
#: Reads. Unfenced is allowed; a fenced read is checked like any other call.
READ_OPERATIONS = frozenset({"/page_info", "/screenshot", "/tabs", "/describe", "/wait", "/network_candidates"})
#: Unit G11 — the gateway gives a page lease back: the lease's guard freezes the page and is
#: removed. Fenced like a mutating operation (a stale generation cannot end a newer lease).
LEASE_END_OPERATION = "/release"



def _module_fence() -> LeaseFence:
    # A production worker (a trust zone is configured) or one told to use a key file must
    # have a usable key; otherwise every fenced call is refused (fail closed, review I5 F3).
    try:
        key = load_fence_key(HARNESS_FENCE_KEY_FILE)
    except (OSError, ValueError):
        key = None
    return LeaseFence(
        HARNESS_STATE_ROOT,
        key=key,
        require_mac=bool(TRUST_ZONE) or bool(HARNESS_FENCE_KEY_FILE),
        install_marker=HARNESS_FENCE_INSTALL_MARKER,
    )


FENCE = _module_fence()


class Handler(BaseHTTPRequestHandler):
    server_version = SERVICE_VERSION

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[van-browser-harness] {self.address_string()} {fmt % args}", flush=True)

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(encoded)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_json(200, {
                "ok": True,
                "service": SERVICE_VERSION,
                "runtime_version": HARNESS_VERSION,
                "worker_source_sha256": WORKER_SOURCE_SHA256,
                "helper_authoring": False,
                "raw_cdp_http": False,
                "bind": BIND,
                "trust_zone": TRUST_ZONE or None,
                # Unit G12: Chromium is launched only through the zone's egress proxy.
                "egress_proxy": bool(EGRESS_CONTROL_SOCKET),
            })
            return
        self.send_json(404, {"error": "NOT_FOUND"})

    def do_POST(self) -> None:
        try:
            raw_length = self.headers.get("content-length")
            if raw_length is None:
                raise WorkerError("CONTENT_LENGTH_REQUIRED", 411)
            length = int(raw_length)
            if length < 0 or length > MAX_BODY_BYTES:
                raise WorkerError("REQUEST_TOO_LARGE", 413)
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise WorkerError("REQUEST_BODY_NOT_OBJECT", 422)
            if body.get("mode") != "PRODUCTION_ACTUATOR":
                raise WorkerError("HARNESS_MODE_REQUIRED", 403)
            if body.get("allow_helper_authoring") is not False:
                raise WorkerError("HELPER_AUTHORING_FORBIDDEN", 403)
            alias = safe_alias(body.get("profile_alias"))
            if self.path == LEASE_END_OPERATION:
                # Unit G11 — the page lease ends: freeze the page, then remove interception.
                with FENCE.admit(alias, body, mutating=True):
                    self.send_json(200, NET_GUARDS.release(alias, body))
                return
            domain = safe_domain(body.get("target_domain"))
            if self.path not in MUTATING_OPERATIONS and self.path not in READ_OPERATIONS:
                raise WorkerError("OPERATION_NOT_ALLOWED", 404)
            # Unit G14: no task scope reaches the zone's overlay (the guard canary's origin
            # included); refused before the fence or the page is touched.
            assert_no_reserved_scope(body, alias)
            # Review I5 F1 — the fence check and the operation run under one profile lock.
            with FENCE.admit(alias, body, mutating=self.path in MUTATING_OPERATIONS), \
                    NET_GUARDS.using(NET_GUARDS.bind(alias, body)) as lease:
                if lease is not None and not lease.egress_started:
                    # Unit G13 — the lease starts: no older lease's proxy policy survives it.
                    revoke_egress_policy(alias, lease.generation, lease.holder, final=False)
                    lease.egress_started = True
                if lease is not None and "lease_generation" in body:
                    if self.path in MUTATING_OPERATIONS:
                        # A forged mutating flag or widened scope is refused before anything runs.
                        # Unit G13: the proxy's policy changes with the guard's (the action window).
                        apply_lease_policy(lease, body, alias)
                    elif isinstance(body.get("task_scope"), dict):
                        with contextlib.suppress(WorkerError):
                            apply_lease_policy(lease, body, alias)
                    if lease.pending is not None:
                        # The lease's guard blocked a write (or detected one it could not
                        # block) and froze the page: nothing more runs, and nothing is read
                        # off the frozen page, until the owner decides. The lease's next call
                        # is how the gateway learns of a write blocked between its calls.
                        raise WorkerError(lease.pending, 409)
                if self.path == "/page_info":
                    result = page_info_result(alias, domain)
                elif self.path == "/describe":
                    result = describe(body, alias, domain)
                elif self.path == "/screenshot":
                    result = screenshot(alias, domain)
                elif self.path == "/tabs":
                    result = tabs(alias, domain)
                else:
                    operation = OPERATIONS.get(self.path)
                    if operation is None:
                        raise WorkerError("OPERATION_NOT_ALLOWED", 404)
                    result = operation(body, alias, domain)
                if lease is not None and lease.dropped and isinstance(result, dict):
                    # Owner answer after review I7 ("Block silently, continue"): the kinds only.
                    result["network_background_writes_dropped"] = lease.take_dropped()
            self.send_json(200, result)
        except WorkerError as exc:
            payload = {"error": exc.code}
            if exc.diagnostic is not None:
                payload["failure_diagnostic"] = exc.diagnostic
            self.send_json(exc.status, payload)
        except (ValueError, json.JSONDecodeError):
            self.send_json(422, {"error": "REQUEST_INVALID"})
        except Exception:
            self.send_json(502, {"error": "BROWSER_WORKER_FAILURE"})


def main() -> None:
    if TRUST_ZONE or HARNESS_FENCE_KEY_FILE:
        try:
            if load_fence_key(HARNESS_FENCE_KEY_FILE) is None:
                raise ValueError("unset")
        except (OSError, ValueError) as exc:
            raise SystemExit(
                "browser harness worker refuses to start without a readable "
                "VAN_HARNESS_FENCE_KEY_FILE (>= 32 bytes)"
            ) from exc
    for path in (PROFILE_ROOT, DOWNLOAD_ROOT, SECRET_ROOT, RUNTIME_ROOT, HARNESS_STATE_ROOT):
        path.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((BIND, PORT), Handler)

    def stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        POOL.close()


if __name__ == "__main__":
    main()
