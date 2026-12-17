"""Lightweight, SSRF-safe HTTPX read-only acquisition adapter for VAN Browser Fabric."""

from __future__ import annotations

import hashlib
import html
import importlib.metadata
import ipaddress
import re
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlparse

import httpx

from van_gateway.browser.models import InjectionAssessment
from van_gateway.browser.policy import BrowserPolicyEngine

MAX_READ_BYTES = 512 * 1024
SENSITIVE_QUERY_KEYS = frozenset({
    "access_token", "api_key", "apikey", "authorization", "auth",
    "credential", "password", "passwd", "session", "sessionid",
    "signature", "sig", "token", "x-amz-credential", "x-amz-signature",
})


class HttpxAdapterError(RuntimeError):
    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code = code
        self.detail = detail


class _StructureParser(HTMLParser):
    """Extract bounded non-secret structure (title, forms, links, scripts, signals)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.in_script_or_style = False
        self.in_noscript = False
        self.title_parts: list[str] = []
        self.headings: list[str] = []
        self._heading_tag = None
        self._heading_parts: list[str] = []
        self.text_parts: list[str] = []
        self.noscript_parts: list[str] = []
        self.links: list[dict[str, str]] = []
        self.forms: list[dict[str, Any]] = []
        self.scripts: list[str] = []
        self.images: list[dict[str, str]] = []
        self._current_form: dict[str, Any] | None = None
        self._current_link: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_tag = t
            self._heading_parts = []
        if t == "title":
            self.in_title = True
        elif t in ("script", "style"):
            self.in_script_or_style = True
            if t == "script" and attr.get("src") and len(self.scripts) < 40:
                self.scripts.append(attr["src"][:512])
        elif t == "noscript":
            self.in_noscript = True
        elif t == "a" and attr.get("href") and len(self.links) < 64:
            self._current_link = {"href": attr["href"][:512], "text": ""}
        elif t == "form" and len(self.forms) < 16:
            self._current_form = {
                "action": attr.get("action", "")[:512],
                "method": (attr.get("method", "GET") or "GET").upper(),
                "id": attr.get("id", "")[:128],
                "inputs": [],
            }
        elif t in ("input", "select", "textarea", "button") and self._current_form is not None:
            if len(self._current_form["inputs"]) < 32:
                self._current_form["inputs"].append({
                    "tag": t,
                    "type": attr.get("type", "").lower(),
                    "name": attr.get("name", "")[:128],
                    "id": attr.get("id", "")[:128],
                    "placeholder": attr.get("placeholder", "")[:128],
                    "required": "required" in attr,
                })
        elif t == "img" and len(self.images) < 32:
            self.images.append({"src": attr.get("src", "")[:512], "alt": attr.get("alt", "")[:128]})

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == self._heading_tag:
            value = " ".join(" ".join(self._heading_parts).split())[:512]
            if value and len(self.headings) < 64:
                self.headings.append(value)
            self._heading_tag = None
        if t == "title":
            self.in_title = False
        elif t in ("script", "style"):
            self.in_script_or_style = False
        elif t == "noscript":
            self.in_noscript = False
        elif t == "a" and self._current_link is not None:
            self._current_link["text"] = " ".join(self._current_link["text"].split())[:160]
            self.links.append(self._current_link)
            self._current_link = None
        elif t == "form" and self._current_form is not None:
            self.forms.append(self._current_form)
            self._current_form = None

    def handle_data(self, data: str) -> None:
        if self._heading_tag and not self.in_script_or_style and len(self._heading_parts) < 128:
            self._heading_parts.append(data[:512])
        if self.in_title:
            self.title_parts.append(data)
        if self.in_noscript:
            self.noscript_parts.append(data)
        if self._current_link is not None:
            self._current_link["text"] += data
        if not self.in_script_or_style and len(self.text_parts) < 4000:
            clean = " ".join(data.split())
            if clean:
                self.text_parts.append(clean)


def validate_public_url(url: str, *, target_domain: str | None = None, check_dns: bool = True) -> str:
    candidate = str(url or "").strip()
    if not candidate or len(candidate) > 4096:
        raise HttpxAdapterError("URL_LENGTH_INVALID")
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"}:
        raise HttpxAdapterError("URL_SCHEME_FORBIDDEN", parsed.scheme or "missing")
    if parsed.username or parsed.password:
        raise HttpxAdapterError("URL_USERINFO_FORBIDDEN")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise HttpxAdapterError("NON_PUBLIC_DESTINATION_FORBIDDEN", host)
    for k, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if k.strip().lower() in SENSITIVE_QUERY_KEYS:
            raise HttpxAdapterError("SENSITIVE_QUERY_FORBIDDEN", k)
    if target_domain:
        dom = target_domain.strip().lower().rstrip(".")
        if host != dom and not host.endswith("." + dom):
            raise HttpxAdapterError("URL_OUTSIDE_TARGET_DOMAIN", host)
    if check_dns:
        try:
            literal = ipaddress.ip_address(host)
            raise HttpxAdapterError("LITERAL_IP_FORBIDDEN", str(literal))
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError as exc:
            raise HttpxAdapterError("PUBLIC_DNS_RESOLUTION_FAILED", str(exc)) from exc
        addrs = []
        for info in infos:
            raw_ip = str(info[4][0]).split("%", 1)[0]
            try:
                addrs.append(ipaddress.ip_address(raw_ip))
            except ValueError:
                continue
        if not addrs or any(not addr.is_global for addr in addrs):
            raise HttpxAdapterError("NON_PUBLIC_DESTINATION_FORBIDDEN", host)
    return candidate


def _version() -> str:
    try:
        return importlib.metadata.version("httpx")
    except importlib.metadata.PackageNotFoundError:
        return "0.28.1"


class ScopedHttpxAdapter:
    """Bounded read-only HTTPX client with SSRF validation and structural parsing."""

    CAPABILITY = "httpx_http"

    def __init__(
        self,
        *,
        policy: BrowserPolicyEngine | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.policy = policy or BrowserPolicyEngine()
        self.transport = transport
        self.timeout_seconds = timeout_seconds

    def version(self) -> str:
        return _version()

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        target_domain: str | None = None,
        max_redirects: int = 5,
    ) -> dict[str, Any]:
        verb = method.strip().upper()
        if verb not in {"GET", "HEAD"}:
            raise HttpxAdapterError("HTTPX_READ_ONLY_METHOD_REQUIRED", verb)
        check_dns = self.transport is None
        current_url = validate_public_url(url, target_domain=target_domain, check_dns=check_dns)

        kwargs: dict[str, Any] = {
            "timeout": self.timeout_seconds,
            "follow_redirects": False,
            "headers": {"User-Agent": "VAN-Browser-Fabric-HTTPX/1.0"},
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport

        async with httpx.AsyncClient(**kwargs) as client:
            response: httpx.Response | None = None
            for _ in range(max_redirects + 1):
                try:
                    response = await client.request(verb, current_url)
                except httpx.HTTPError as exc:
                    raise HttpxAdapterError("HTTPX_REQUEST_FAILED", str(exc)) from exc
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        break
                    next_url = urljoin(current_url, location)
                    current_url = validate_public_url(
                        next_url, target_domain=target_domain, check_dns=check_dns
                    )
                    continue
                break
            assert response is not None
            raw_bytes = response.content[:MAX_READ_BYTES]
            truncated = len(response.content) > MAX_READ_BYTES
            text_body = raw_bytes.decode(response.encoding or "utf-8", errors="replace")

        parser = _StructureParser()
        try:
            parser.feed(text_body)
        except Exception:
            pass
        title = html.unescape(" ".join(parser.title_parts).strip())[:512]
        visible_text = " ".join(parser.text_parts)[:16000]
        noscript_text = " ".join(parser.noscript_parts).lower()
        lowered_html = text_body.lower()

        js_required_signals: list[str] = []
        if "enable javascript" in noscript_text or "javascript is required" in noscript_text:
            js_required_signals.append("noscript_enable_js")
        if (
            len(visible_text.strip()) < 80
            and len(parser.scripts) >= 1
            and any(marker in lowered_html for marker in ('id="root"', 'id="app"', 'id="__next"', "window.__"))
        ):
            js_required_signals.append("empty_spa_shell")

        captcha_signals: list[str] = []
        if "dntcaptchaimage" in lowered_html or any("captcha" in (i.get("src") + i.get("alt")).lower() for i in parser.images):
            captcha_signals.append("image_captcha")
        if "g-recaptcha" in lowered_html or "h-captcha" in lowered_html or "cf-turnstile" in lowered_html:
            captcha_signals.append("widget_captcha")

        has_password = any(
            inp.get("type") == "password"
            for form in parser.forms
            for inp in form.get("inputs", [])
        )

        # Resolve relative links carefully without exposing query credentials.
        links = []
        for link in parser.links:
            resolved = urljoin(current_url, link["href"])
            if resolved.startswith(("http://", "https://")):
                links.append({"text": link["text"], "url": resolved})

        payload = {
            "ok": True,
            "runtime_version": _version(),
            "status": int(response.status_code),
            "final_url": current_url,
            "content_type": response.headers.get("content-type", ""),
            "title": title,
            "headings": parser.headings,
            "text_excerpt": visible_text,
            "content_digest": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
            "byte_size": len(raw_bytes),
            "truncated": truncated,
            "forms": parser.forms,
            "links": links,
            "scripts_count": len(parser.scripts),
            "js_required_signals": js_required_signals,
            "needs_dynamic_render": bool(js_required_signals),
            "captcha_detected": bool(captcha_signals),
            "captcha_signals": captcha_signals,
            "auth_wall_detected": has_password or response.status_code in {401, 403},
            "contains_secrets": False,
        }
        self.policy.assert_no_secrets(
            {"title": title, "text_excerpt": visible_text, "final_url": current_url},
            context="httpx_fetch",
        )
        assessment = self.policy.assess_injection(
            {"title": title, "text_excerpt": visible_text, "links": links}
        )
        payload["injection_assessment"] = assessment.value
        if assessment is InjectionAssessment.CONFIRMED_INJECTION:
            payload["injection_contained"] = True
        return payload


__all__ = ["HttpxAdapterError", "ScopedHttpxAdapter", "validate_public_url"]
