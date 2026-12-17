#!/usr/bin/env node
/**
 * VAN Persistent Owner Browser Service (:99, CDP 127.0.0.1:9225 inside dial-browser-gluetun).
 *
 * Bridges the host loopback socket (127.0.0.1:9144 via systemd socket activation)
 * into the existing persistent owner Chromium on display :99 without ever touching
 * pre-existing owner tabs (e.g., muse.ai), launching replacement browsers, resetting
 * /var/lib/meta-muse-owner/profile, or exposing cookies/tokens/passwords.
 */
import crypto from "node:crypto";
import dns from "node:dns/promises";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import { createRequire } from "node:module";
import path from "node:path";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");

const SERVICE_VERSION = "van-owner-browser-worker/1";
const RUNTIME_VERSION = "1.63.0";
const CDP_URL = process.env.VAN_OWNER_BROWSER_CDP_URL || "http://127.0.0.1:9225";
const DISPLAY = process.env.VAN_OWNER_DISPLAY || ":99";
const BIND = process.env.VAN_OWNER_BROWSER_BIND || "127.0.0.1";
const PORT = Number(process.env.VAN_OWNER_BROWSER_PORT || "9144");
const FENCE_KEY_FILE =
  process.env.VAN_HARNESS_FENCE_KEY_FILE || "/var/lib/dial-browser/secrets/owner-fence.key";
const EVIDENCE_DIR =
  process.env.VAN_OWNER_EVIDENCE_DIR || "/var/lib/dial-browser/evidence";
const MAX_BODY_BYTES = 131072;
const ALLOWED_PROFILES = new Set(["owner_persistent", "authenticated_owner"]);
const NOVNC_ENDPOINTS = [
  "https://100.73.186.99:17983",
  "http://10.66.66.1:6085",
];
const SECRET_FIELD_RE = /(password|passwd|passcode|pin|otp|secret|token|cvv|cvc)/i;
const SECRET_TEXT_PATTERNS = [
  /\b(?:set-)?cookie\s*[:=]/i,
  /\bsession(?:id|_id|-token)\s*[:=]/i,
  /\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password)\s*[:=]\s*\S+/i,
  /\bauthorization\s*[:=]\s*(?:bearer|basic)\s+\S+/i,
  /\bsk-[A-Za-z0-9_-]{16,}\b/,
];

// Guard against ever binding to the unrelated Muse worker browser (:91 / 17922).
const cdpParsed = new URL(CDP_URL);
if (
  !["127.0.0.1", "localhost"].includes(cdpParsed.hostname) ||
  cdpParsed.port === "17922"
) {
  throw new Error(`OWNER_BROWSER_INVALID_CDP_TARGET:${CDP_URL}`);
}

let fenceKey = null;
try {
  const raw = fs.readFileSync(FENCE_KEY_FILE, "utf8").trim();
  if (raw.length >= 32) {
    fenceKey = Buffer.from(raw, "utf8");
  }
} catch {
  fenceKey = null;
}

class WorkerError extends Error {
  constructor(code, status = 400, detail = null) {
    super(detail ? `${code}:${detail}` : code);
    this.code = code;
    this.status = status;
    this.detail = detail;
  }
}

function isPrivateIp(ip) {
  if (!net.isIP(ip)) return true;
  if (ip === "::1" || ip === "::" || ip === "0.0.0.0") return true;
  if (
    ip.startsWith("127.") ||
    ip.startsWith("10.") ||
    ip.startsWith("192.168.") ||
    ip.startsWith("169.254.") ||
    ip.startsWith("0.")
  ) {
    return true;
  }
  const m172 = ip.match(/^172\.(\d+)\./);
  if (m172 && Number(m172[1]) >= 16 && Number(m172[1]) <= 31) return true;
  if (ip.startsWith("100.")) {
    const second = Number(ip.split(".")[1] || 0);
    if (second >= 64 && second <= 127) return true;
  }
  if (ip.startsWith("198.18.") || ip.startsWith("198.19.")) return true;
  if (ip.includes(":") && (/^f[cd]/i.test(ip) || /^fe[89ab]/i.test(ip))) return true;
  return false;
}

async function assertPublicHttpUrl(rawUrl, targetDomain = null) {
  let u;
  try {
    u = new URL(String(rawUrl || "").trim());
  } catch {
    throw new WorkerError("URL_INVALID", 422);
  }
  if (!["http:", "https:"].includes(u.protocol)) {
    throw new WorkerError("URL_SCHEME_FORBIDDEN", 422);
  }
  if (u.username || u.password) {
    throw new WorkerError("URL_USERINFO_FORBIDDEN", 422);
  }
  const host = u.hostname.toLowerCase().replace(/\.$/, "");
  if (!host || host === "localhost" || host.endsWith(".local") || host.endsWith(".internal") || host.endsWith(".localhost")) {
    throw new WorkerError("NON_PUBLIC_DESTINATION_FORBIDDEN", 403);
  }
  if (net.isIP(host)) {
    throw new WorkerError("LITERAL_IP_FORBIDDEN", 403);
  }
  if (targetDomain) {
    const domain = String(targetDomain).trim().toLowerCase().replace(/\.$/, "");
    if (host !== domain && !host.endsWith("." + domain)) {
      throw new WorkerError("URL_OUTSIDE_TARGET_DOMAIN", 403);
    }
  }
  let rows;
  try {
    rows = await dns.lookup(host, { all: true, verbatim: true });
  } catch {
    throw new WorkerError("PUBLIC_DNS_RESOLUTION_FAILED", 502);
  }
  if (!rows.length || rows.some((r) => isPrivateIp(r.address))) {
    throw new WorkerError("NON_PUBLIC_DESTINATION_FORBIDDEN", 403);
  }
  return u;
}

function scrubText(text, maxLen = 16000) {
  let clean = String(text || "");
  for (const pat of SECRET_TEXT_PATTERNS) {
    clean = clean.replace(new RegExp(pat.source, "gi"), "[REDACTED_SECRET]");
  }
  return clean.slice(0, maxLen);
}

const highestGeneration = new Map();

function verifyFence(body, mutating = false) {
  const alias = String(body.profile_alias || "owner_persistent").trim();
  if (!ALLOWED_PROFILES.has(alias)) {
    throw new WorkerError("OWNER_PROFILE_NOT_ADMITTED", 422);
  }
  if (!mutating) return alias;
  if (!fenceKey) {
    throw new WorkerError("FENCE_KEY_UNAVAILABLE", 503);
  }
  const holderId = String(body.lease_holder_id || "").trim();
  const generation = Number(body.lease_generation);
  const mac = String(body.lease_mac || "").trim();
  if (!holderId || !Number.isInteger(generation) || generation < 0 || !mac) {
    throw new WorkerError("LEASE_FENCE_REQUIRED", 428);
  }
  const prev = highestGeneration.get(alias) || 0;
  if (generation < prev) {
    throw new WorkerError("LEASE_GENERATION_STALE", 409);
  }
  const msg = `van-harness-fence/1\n${alias}\n${generation}\n${holderId}`;
  const expected = crypto.createHmac("sha256", fenceKey).update(msg).digest("hex");
  const macBuf = Buffer.from(mac, "utf8");
  const expBuf = Buffer.from(expected, "utf8");
  if (macBuf.length !== expBuf.length || !crypto.timingSafeEqual(macBuf, expBuf)) {
    throw new WorkerError("LEASE_FENCE_INVALID", 403);
  }
  highestGeneration.set(alias, generation);
  return alias;
}

let cdpBrowser = null;
const taskPages = new Map(); // taskId -> { page, targetDomain, createdAtMs }

async function getContext() {
  if (cdpBrowser && cdpBrowser.isConnected()) {
    const contexts = cdpBrowser.contexts();
    if (contexts.length > 0) return { browser: cdpBrowser, context: contexts[0] };
  }
  cdpBrowser = await chromium.connectOverCDP(CDP_URL, { timeout: 10000 });
  const contexts = cdpBrowser.contexts();
  if (!contexts.length) {
    throw new WorkerError("OWNER_BROWSER_CONTEXT_MISSING", 503);
  }
  return { browser: cdpBrowser, context: contexts[0] };
}

async function getOrCreateTaskPage(taskId, targetDomain, createIfMissing = true) {
  const cleanTaskId = String(taskId || "").trim();
  if (!cleanTaskId || cleanTaskId.length > 128) {
    throw new WorkerError("TASK_ID_INVALID", 422);
  }
  const existing = taskPages.get(cleanTaskId);
  if (existing && existing.page && !existing.page.isClosed()) {
    return existing.page;
  }
  if (!createIfMissing) {
    throw new WorkerError("OWNER_TASK_TAB_NOT_FOUND", 404);
  }
  const { context } = await getContext();
  const page = await context.newPage();
  await page.route("**/*", async (route) => {
    const reqUrl = route.request().url();
    if (reqUrl === "about:blank" || reqUrl.startsWith("data:") || reqUrl.startsWith("blob:")) {
      return route.continue();
    }
    try {
      await assertPublicHttpUrl(reqUrl, null);
      await route.continue();
    } catch {
      await route.abort();
    }
  });
  taskPages.set(cleanTaskId, {
    page,
    targetDomain: String(targetDomain || "").toLowerCase(),
    createdAtMs: Date.now(),
  });
  page.on("close", () => {
    const cur = taskPages.get(cleanTaskId);
    if (cur && cur.page === page) {
      taskPages.delete(cleanTaskId);
    }
  });
  return page;
}

async function inspectPage(page) {
  const rawUrl = page.url();
  const title = await page.title().catch(() => "");
  const dom = await page
    .evaluate(() => {
      const bodyText = (document.body?.innerText || "").trim();
      const forms = Array.from(document.querySelectorAll("form")).slice(0, 12).map((f) => ({
        action: f.getAttribute("action") || "",
        method: (f.getAttribute("method") || "GET").toUpperCase(),
        id: f.id || "",
        inputs: Array.from(f.querySelectorAll("input,select,textarea,button")).slice(0, 30).map((el) => ({
          tag: el.tagName.toLowerCase(),
          type: (el.getAttribute("type") || "").toLowerCase(),
          name: el.getAttribute("name") || "",
          id: el.id || "",
          placeholder: el.getAttribute("placeholder") || "",
          required: el.hasAttribute("required"),
        })),
      }));
      const links = Array.from(document.querySelectorAll("a[href]")).slice(0, 40).map((a) => ({
        text: (a.textContent || "").trim().slice(0, 120),
        href: a.href || "",
      }));
      const imgs = Array.from(document.querySelectorAll("img[src]")).slice(0, 20).map((img) => ({
        alt: img.alt || "",
        src: img.getAttribute("src") || "",
      }));
      const hasPassword = Boolean(document.querySelector('input[type="password"]'));
      const htmlLower = (document.documentElement?.innerHTML || "").slice(0, 100000).toLowerCase();
      const captchaSignals = [];
      if (htmlLower.includes("dntcaptchaimage") || imgs.some((i) => /captcha/i.test(i.src) || /captcha/i.test(i.alt))) {
        captchaSignals.push("image_captcha");
      }
      if (htmlLower.includes("g-recaptcha") || htmlLower.includes("recaptcha/api")) {
        captchaSignals.push("recaptcha");
      }
      if (htmlLower.includes("h-captcha") || htmlLower.includes("hcaptcha.com")) {
        captchaSignals.push("hcaptcha");
      }
      if (htmlLower.includes("cf-turnstile") || htmlLower.includes("challenges.cloudflare.com")) {
        captchaSignals.push("turnstile");
      }
      if (document.querySelector('input[name*="captcha" i], input[id*="captcha" i]')) {
        captchaSignals.push("captcha_input");
      }
      const authSignals = [];
      if (hasPassword) authSignals.push("password_input");
      if (/\b(sign in|log in|login|authenticate)\b/i.test(bodyText.slice(0, 4000))) {
        authSignals.push("login_prompt");
      }
      return {
        bodyText,
        forms,
        links,
        captchaSignals,
        authSignals,
      };
    })
    .catch(() => ({
      bodyText: "",
      forms: [],
      links: [],
      captchaSignals: [],
      authSignals: [],
    }));

  const safeText = scrubText(dom.bodyText, 16000);
  const contentDigest =
    "sha256:" + crypto.createHash("sha256").update(safeText, "utf8").digest("hex");

  return {
    ok: true,
    url: rawUrl,
    title: scrubText(title, 512),
    text_excerpt: safeText,
    content_digest: contentDigest,
    forms: dom.forms,
    links: dom.links,
    captcha_detected: dom.captchaSignals.length > 0,
    captcha_signals: dom.captchaSignals,
    auth_wall_detected: dom.authSignals.includes("password_input"),
    auth_signals: dom.authSignals,
    human_intervention: {
      required: dom.captchaSignals.length > 0 || dom.authSignals.includes("password_input"),
      display: DISPLAY,
      novnc_endpoints: NOVNC_ENDPOINTS,
      preserve_tab: true,
    },
    display: DISPLAY,
    contains_secrets: false,
  };
}

async function handleHealth() {
  try {
    const res = await fetch(`${CDP_URL}/json/version`, { signal: AbortSignal.timeout(3000) });
    if (!res.ok) throw new Error(`HTTP_${res.status}`);
    const version = await res.json();
    const listRes = await fetch(`${CDP_URL}/json/list`, { signal: AbortSignal.timeout(3000) });
    const tabs = listRes.ok ? await listRes.json() : [];
    const pageTabs = Array.isArray(tabs) ? tabs.filter((t) => t.type === "page") : [];
    return {
      ok: true,
      service: SERVICE_VERSION,
      runtime_version: RUNTIME_VERSION,
      browser_version: version.Browser || null,
      display: DISPLAY,
      cdp_target: CDP_URL,
      profile_dir: "/var/lib/meta-muse-owner/profile",
      active_page_tabs: pageTabs.length,
      tracked_task_tabs: taskPages.size,
      fence_key_configured: Boolean(fenceKey),
      novnc_endpoints: NOVNC_ENDPOINTS,
      bind: BIND,
      raw_cookie_export: false,
    };
  } catch (err) {
    return {
      ok: false,
      service: SERVICE_VERSION,
      runtime_version: RUNTIME_VERSION,
      display: DISPLAY,
      error: err?.message || "OWNER_BROWSER_CDP_UNAVAILABLE",
    };
  }
}

async function opTabs(body) {
  verifyFence(body, false);
  const { context } = await getContext();
  const pages = context.pages();
  const trackedSet = new Map();
  for (const [tid, entry] of taskPages.entries()) {
    trackedSet.set(entry.page, tid);
  }
  const items = [];
  for (let i = 0; i < pages.length; i += 1) {
    const p = pages[i];
    const url = p.url();
    const title = await p.title().catch(() => "");
    let host = "";
    try {
      host = new URL(url).hostname;
    } catch {}
    items.push({
      index: i,
      task_id: trackedSet.get(p) || null,
      owner_preserved: !trackedSet.has(p),
      host,
      url: url.slice(0, 512),
      title: scrubText(title, 256),
    });
  }
  return { ok: true, display: DISPLAY, tabs: items, contains_secrets: false };
}

async function opNavigate(body) {
  verifyFence(body, true);
  const domain = String(body.target_domain || "").trim().toLowerCase();
  if (!domain) throw new WorkerError("TARGET_DOMAIN_INVALID", 422);
  const targetUrl = await assertPublicHttpUrl(body.url, domain);
  const page = await getOrCreateTaskPage(body.task_id, domain, true);
  const timeoutMs = Math.max(2000, Math.min(Number(body.timeout_ms || 30000), 45000));
  await page.goto(targetUrl.toString(), { waitUntil: "domcontentloaded", timeout: timeoutMs });
  await page.waitForLoadState("networkidle", { timeout: 4000 }).catch(() => {});
  const info = await inspectPage(page);
  await assertPublicHttpUrl(info.url, domain);
  return { ...info, task_id: body.task_id };
}

async function opPageInfo(body) {
  verifyFence(body, false);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  const info = await inspectPage(page);
  return { ...info, task_id: body.task_id };
}

async function opClick(body) {
  verifyFence(body, true);
  const locatorStr = String(body.locator || "").trim();
  if (!locatorStr || locatorStr.length > 1024) throw new WorkerError("LOCATOR_INVALID", 422);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  await page.locator(locatorStr).first().click({ timeout: 10000 });
  await page.waitForLoadState("domcontentloaded", { timeout: 5000 }).catch(() => {});
  const info = await inspectPage(page);
  if (body.target_domain && info.url && info.url.startsWith("http")) {
    await assertPublicHttpUrl(info.url, body.target_domain);
  }
  return { ...info, task_id: body.task_id, clicked: locatorStr };
}

async function opFillPublic(body) {
  verifyFence(body, true);
  const locatorStr = String(body.locator || "").trim();
  const value = String(body.value ?? "");
  if (!locatorStr || locatorStr.length > 1024) throw new WorkerError("LOCATOR_INVALID", 422);
  if (value.length > 2000) throw new WorkerError("INPUT_TOO_LARGE", 422);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  const loc = page.locator(locatorStr).first();
  const meta = await loc.evaluate((el) => ({
    type: (el.getAttribute("type") || "").toLowerCase(),
    name: el.getAttribute("name") || "",
    id: el.id || "",
    placeholder: el.getAttribute("placeholder") || "",
  }));
  if (
    meta.type === "password" ||
    SECRET_FIELD_RE.test(meta.name) ||
    SECRET_FIELD_RE.test(meta.id) ||
    SECRET_FIELD_RE.test(meta.placeholder) ||
    SECRET_FIELD_RE.test(locatorStr)
  ) {
    throw new WorkerError("CREDENTIAL_FIELD_REQUIRES_HUMAN_OR_SECRETREF", 403);
  }
  await loc.fill(value, { timeout: 10000 });
  const info = await inspectPage(page);
  return { ...info, task_id: body.task_id, filled: locatorStr };
}

async function opPress(body) {
  verifyFence(body, true);
  const key = String(body.key || "").trim();
  if (!key || key.length > 64) throw new WorkerError("KEY_INVALID", 422);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  await page.keyboard.press(key);
  const info = await inspectPage(page);
  return { ...info, task_id: body.task_id, pressed: key };
}

async function opScroll(body) {
  verifyFence(body, true);
  const dy = Math.max(-5000, Math.min(Number(body.delta_y ?? 500), 5000));
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  await page.mouse.wheel(0, dy);
  const info = await inspectPage(page);
  return { ...info, task_id: body.task_id, scrolled_y: dy };
}

async function opWait(body) {
  verifyFence(body, false);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  const selector = body.selector ? String(body.selector).trim() : "";
  const ms = Math.max(100, Math.min(Number(body.timeout_ms || 3000), 15000));
  if (selector) {
    await page.locator(selector).first().waitFor({ state: "visible", timeout: ms });
  } else {
    await page.waitForTimeout(Math.min(ms, 5000));
  }
  const info = await inspectPage(page);
  return { ...info, task_id: body.task_id };
}

async function opScreenshot(body) {
  verifyFence(body, false);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  const buf = await page.screenshot({ type: "png", fullPage: Boolean(body.full_page) });
  const sha = crypto.createHash("sha256").update(buf).digest("hex");
  fs.mkdirSync(EVIDENCE_DIR, { recursive: true });
  const outPath = path.join(EVIDENCE_DIR, `owner-${sha.slice(0, 24)}.png`);
  fs.writeFileSync(outPath, buf, { mode: 0o640 });
  return {
    ok: true,
    task_id: body.task_id,
    screenshot_digest: sha,
    size_bytes: buf.length,
    evidence_file: outPath,
    display: DISPLAY,
    contains_secrets: false,
  };
}

async function opHandoverStatus(body) {
  verifyFence(body, false);
  const page = await getOrCreateTaskPage(body.task_id, body.target_domain, false);
  const info = await inspectPage(page);
  return {
    ok: true,
    task_id: body.task_id,
    authenticated_ready: !info.captcha_detected && !info.auth_wall_detected,
    ...info,
  };
}

async function opCloseTaskTab(body) {
  verifyFence(body, true);
  const cleanTaskId = String(body.task_id || "").trim();
  const entry = taskPages.get(cleanTaskId);
  if (!entry) {
    return { ok: true, task_id: cleanTaskId, closed: false, contains_secrets: false };
  }
  taskPages.delete(cleanTaskId);
  if (!entry.page.isClosed()) {
    await entry.page.close();
  }
  return { ok: true, task_id: cleanTaskId, closed: true, contains_secrets: false };
}

const ROUTES = new Map([
  ["/tabs", opTabs],
  ["/navigate", opNavigate],
  ["/page_info", opPageInfo],
  ["/click", opClick],
  ["/fill_public", opFillPublic],
  ["/press", opPress],
  ["/scroll", opScroll],
  ["/wait", opWait],
  ["/screenshot", opScreenshot],
  ["/handover_status", opHandoverStatus],
  ["/close_task_tab", opCloseTaskTab],
]);

function sendJson(res, status, payload) {
  const encoded = Buffer.from(JSON.stringify(payload), "utf8");
  res.writeHead(status, {
    "content-type": "application/json",
    "content-length": String(encoded.length),
    "cache-control": "no-store",
  });
  res.end(encoded);
}

const server = http.createServer((req, res) => {
  if (req.method === "GET" && req.url === "/health") {
    handleHealth().then((h) => sendJson(res, h.ok ? 200 : 503, h));
    return;
  }
  const op = req.method === "POST" ? ROUTES.get(req.url || "") : undefined;
  if (!op) {
    sendJson(res, 404, { error: "NOT_FOUND" });
    return;
  }
  const rawLen = req.headers["content-length"];
  const length = Number(rawLen);
  if (!Number.isInteger(length) || length < 0) {
    sendJson(res, 411, { error: "CONTENT_LENGTH_REQUIRED" });
    return;
  }
  if (length > MAX_BODY_BYTES) {
    sendJson(res, 413, { error: "REQUEST_TOO_LARGE" });
    return;
  }
  const chunks = [];
  let seen = 0;
  req.on("data", (c) => {
    seen += c.length;
    if (seen > MAX_BODY_BYTES) req.destroy();
    else chunks.push(c);
  });
  req.on("end", async () => {
    try {
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
      if (!body || typeof body !== "object" || Array.isArray(body)) {
        throw new WorkerError("REQUEST_BODY_NOT_OBJECT", 422);
      }
      const result = await op(body);
      sendJson(res, 200, result);
    } catch (err) {
      if (err instanceof WorkerError) {
        sendJson(res, err.status, { error: err.code, detail: err.detail || undefined });
      } else {
        sendJson(res, 502, { error: "OWNER_BROWSER_OPERATION_FAILED", detail: String(err?.message || "").slice(0, 200) });
      }
    }
  });
});

if (Number(process.env.LISTEN_FDS || "0") >= 1) {
  server.listen({ fd: 3 }, () => {
    process.stdout.write(`[van-owner-browser] socket-activated fd=3 -> ${CDP_URL} (${DISPLAY})\n`);
  });
} else {
  server.listen(PORT, BIND, () => {
    process.stdout.write(`[van-owner-browser] listening on ${BIND}:${PORT} -> ${CDP_URL} (${DISPLAY})\n`);
  });
}

function shutdown() {
  server.close(async () => {
    if (cdpBrowser && cdpBrowser.isConnected()) {
      await cdpBrowser.close().catch(() => {});
    }
    process.exit(0);
  });
}
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
