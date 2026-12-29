"""Ephemeral localhost (127.0.0.1) masked-input web form for Direct API onboarding.

Security invariants:
- Binds strictly to `127.0.0.1` on an ephemeral OS-assigned port (`0`).
- Protected by a per-session random CSRF token (`secrets.token_urlsafe(32)`).
- API keys travel strictly browser -> 127.0.0.1 -> local OpenCode harness and
  NEVER appear in responses, logs, or LLM chat transcripts.
- Cross-platform browser launch (`webbrowser.open`) across Windows, macOS, Linux.
"""

from __future__ import annotations

import hmac
import html
import json
import secrets
import threading
import urllib.parse
import webbrowser
from collections.abc import Callable, Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .adapter import CustomProviderSpec, ProviderConnectResult, ProviderInfo


def _render_portal_html(
    *,
    token: str,
    providers: Sequence[ProviderInfo],
) -> str:
    options_html: list[str] = []
    for item in providers:
        status = " (connected)" if item.connected else ""
        label = html.escape(f"{item.name} [{item.id}]{status}")
        value = html.escape(item.id)
        options_html.append(f'<option value="{value}">{label}</option>')
    if not options_html:
        for pid, pname in (
            ("deepseek", "DeepSeek"),
            ("openai", "OpenAI"),
            ("anthropic", "Anthropic"),
            ("google", "Google Gemini"),
            ("openrouter", "OpenRouter"),
            ("xai", "xAI"),
            ("groq", "Groq"),
        ):
            options_html.append(f'<option value="{pid}">{pname} [{pid}]</option>')

    encoded_token = urllib.parse.quote(token, safe="")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Antigravity-Delegator-MCP — Add Direct API Key (Local Only)</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0f172a;
    --card: #1e293b;
    --border: #334155;
    --text: #f8fafc;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #22c55e;
    --err: #ef4444;
  }}
  body {{
    margin: 0;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    justify-content: center;
    padding: 32px 16px;
  }}
  .card {{
    width: 100%;
    max-width: 560px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 24px 28px;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
  }}
  h1 {{ margin: 0 0 8px; font-size: 1.35rem; }}
  .badge {{
    display: inline-block;
    background: rgba(56, 189, 248, 0.14);
    border: 1px solid rgba(56, 189, 248, 0.35);
    color: var(--accent);
    border-radius: 999px;
    padding: 4px 10px;
    font-size: 0.78rem;
    margin-bottom: 14px;
  }}
  p.note {{ color: var(--muted); font-size: 0.9rem; line-height: 1.45; margin-top: 0; }}
  .tabs {{ display: flex; gap: 8px; margin: 16px 0; }}
  .tab {{
    flex: 1;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: transparent;
    color: var(--text);
    cursor: pointer;
    font-weight: 600;
  }}
  .tab.active {{ background: rgba(56, 189, 248, 0.18); border-color: var(--accent); }}
  label {{ display: block; font-size: 0.86rem; color: var(--muted); margin: 12px 0 4px; }}
  input, select {{
    width: 100%;
    box-sizing: border-box;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: #0b1220;
    color: var(--text);
    font-size: 0.95rem;
  }}
  .row {{ display: flex; gap: 8px; align-items: center; }}
  .row input {{ flex: 1; }}
  .btn-secondary {{
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: transparent;
    color: var(--text);
    cursor: pointer;
  }}
  .actions {{ display: flex; gap: 10px; margin-top: 20px; }}
  .btn-primary {{
    flex: 1;
    padding: 11px 16px;
    border-radius: 8px;
    border: none;
    background: var(--accent);
    color: #082f49;
    font-weight: 700;
    cursor: pointer;
    font-size: 0.96rem;
  }}
  .status {{
    margin-top: 16px;
    padding: 12px;
    border-radius: 8px;
    font-size: 0.9rem;
    display: none;
  }}
  .status.ok {{ display: block; background: rgba(34, 197, 94, 0.14); border: 1px solid var(--ok); }}
  .status.err {{ display: block; background: rgba(239, 68, 68, 0.14); border: 1px solid var(--err); }}
  .status.pending {{ display: block; background: rgba(56, 189, 248, 0.14); border: 1px solid var(--accent); }}
  .hidden {{ display: none; }}
</style>
</head>
<body>
  <div class="card">
    <div class="badge">Localhost Only (127.0.0.1) &bull; Key Never Leaves Your Machine</div>
    <h1>Add Direct API Key to OpenCode</h1>
    <p class="note">
      Paste your API key below. It is sent directly to your local OpenCode harness and
      never enters Antigravity chat transcripts or leaves this computer.
      Before the key is accepted, OpenCode will confirm receipt of the credential with
      <code>opencode auth list</code> and send one short test prompt
      (<code>Reply with exactly: OK</code>) to the new model with <code>opencode run</code>
      to check the key works (uses a few tokens).
    </p>

    <div class="tabs">
      <button type="button" id="tab-builtin" class="tab active" onclick="setMode('builtin')">Built-in Provider</button>
      <button type="button" id="tab-custom" class="tab" onclick="setMode('custom')">Custom OpenAI-Compatible</button>
    </div>

    <form id="api-form">
      <div id="section-builtin">
        <label for="provider-select">Provider</label>
        <select id="provider-select">{"".join(options_html)}</select>
        <label for="builtin-label">Label (optional)</label>
        <input id="builtin-label" type="text" placeholder="e.g. Work DeepSeek Key" autocomplete="off" />
      </div>

      <div id="section-custom" class="hidden">
        <label for="custom-id">Provider ID (lowercase slug)</label>
        <input id="custom-id" type="text" placeholder="e.g. my-deepseek" autocomplete="off" />
        <label for="custom-name">Display Name</label>
        <input id="custom-name" type="text" placeholder="e.g. My Direct API" autocomplete="off" />
        <label for="custom-url">Base URL (https://... or localhost)</label>
        <input id="custom-url" type="url" placeholder="https://api.deepseek.com/v1" autocomplete="off" />
        <label for="custom-models">Model IDs (comma-separated)</label>
        <input id="custom-models" type="text" placeholder="deepseek-chat, deepseek-reasoner" autocomplete="off" />
      </div>

      <label for="api-key">API Key (masked)</label>
      <div class="row">
        <input id="api-key" type="password" placeholder="Paste API key here" autocomplete="off" spellcheck="false" required />
        <button type="button" class="btn-secondary" onclick="toggleKey()">Show</button>
      </div>

      <div class="actions">
        <button type="submit" id="submit-btn" class="btn-primary">Connect, Test &amp; Verify</button>
        <button type="button" class="btn-secondary" onclick="cancelFlow()">Cancel</button>
      </div>
    </form>

    <div id="status-box" class="status"></div>
  </div>

<script>
let mode = "builtin";
function setMode(next) {{
  mode = next;
  document.getElementById("tab-builtin").classList.toggle("active", mode === "builtin");
  document.getElementById("tab-custom").classList.toggle("active", mode === "custom");
  document.getElementById("section-builtin").classList.toggle("hidden", mode !== "builtin");
  document.getElementById("section-custom").classList.toggle("hidden", mode !== "custom");
}}
function toggleKey() {{
  const el = document.getElementById("api-key");
  el.type = el.type === "password" ? "text" : "password";
}}
function showStatus(ok, msg) {{
  const box = document.getElementById("status-box");
  box.className = "status " + (ok ? "ok" : "err");
  box.textContent = msg;
}}
async function cancelFlow() {{
  await fetch("/api/cancel?token={encoded_token}", {{ method: "POST" }});
  showStatus(false, "Cancelled. You can close this tab and return to Antigravity.");
}}
document.getElementById("api-form").addEventListener("submit", async (evt) => {{
  evt.preventDefault();
  const btn = document.getElementById("submit-btn");
  btn.disabled = true;
  const box = document.getElementById("status-box");
  box.className = "status pending";
  box.textContent = "Connecting and sending test prompt…";
  const apiKey = document.getElementById("api-key").value;
  let payload;
  if (mode === "builtin") {{
    payload = {{
      mode: "builtin",
      provider_id: document.getElementById("provider-select").value,
      label: document.getElementById("builtin-label").value,
      api_key: apiKey
    }};
  }} else {{
    payload = {{
      mode: "custom",
      provider_id: document.getElementById("custom-id").value,
      name: document.getElementById("custom-name").value,
      base_url: document.getElementById("custom-url").value,
      model_ids: document.getElementById("custom-models").value.split(",").map(s => s.trim()).filter(Boolean),
      api_key: apiKey
    }};
  }}
  try {{
    const resp = await fetch("/api/submit?token={encoded_token}", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(payload)
    }});
    const data = await resp.json();
    if (data.ok) {{
      document.getElementById("api-key").value = "";
      showStatus(true, (data.message || "Connected!") + " Return to Antigravity to choose whether to set this model as your default.");
    }} else {{
      showStatus(false, data.error || "Failed to connect provider.");
      btn.disabled = false;
    }}
  }} catch (err) {{
    showStatus(false, "Local connection error: " + err);
    btn.disabled = false;
  }}
}});
</script>
</body>
</html>
"""


class DirectApiPortalServer:
    """One-shot ephemeral `127.0.0.1` HTTP server for secret-safe Direct API onboarding."""

    def __init__(
        self,
        *,
        providers: Sequence[ProviderInfo],
        on_connect_builtin: Callable[[str, str, str | None], ProviderConnectResult],
        on_configure_custom: Callable[[CustomProviderSpec], ProviderConnectResult],
    ) -> None:
        self._providers = tuple(providers)
        self._on_connect_builtin = on_connect_builtin
        self._on_configure_custom = on_configure_custom
        self.token = secrets.token_urlsafe(32)
        self._done = threading.Event()
        self._result: ProviderConnectResult | None = None
        self._last_failure: ProviderConnectResult | None = None
        self._cancelled = False
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        if self._httpd is None:
            raise RuntimeError("Portal server has not been started.")
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        encoded = urllib.parse.quote(self.token, safe="")
        return f"http://{self.host}:{self.port}/setup?token={encoded}"

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def last_failure(self) -> ProviderConnectResult | None:
        """Most recent rejected submission (e.g. failed key validation), never holds secrets."""
        return self._last_failure

    def start(self) -> str:
        """Start the loopback server on an ephemeral port and return the tokenized URL."""
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                # Never log URLs/tokens/request data.
                return

            def _valid_token(self) -> bool:
                parsed = urllib.parse.urlsplit(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                provided = (params.get("token") or [""])[0]
                return bool(provided) and hmac.compare_digest(provided, outer.token)

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != "/setup":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                if not self._valid_token():
                    self.send_error(HTTPStatus.FORBIDDEN, "Invalid session token")
                    return
                page = _render_portal_html(
                    token=outer.token,
                    providers=outer._providers,
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if not self._valid_token():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid session token"})
                    return
                if parsed.path == "/api/cancel":
                    outer._cancelled = True
                    outer._done.set()
                    self._send_json(HTTPStatus.OK, {"ok": True, "cancelled": True})
                    return
                if parsed.path != "/api/submit":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length <= 0 or length > 64 * 1024:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid payload size"})
                    return
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body"})
                    return
                if not isinstance(data, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON object required"})
                    return

                mode = str(data.get("mode") or "builtin").strip().lower()
                api_key = str(data.get("api_key") or "")
                try:
                    if mode == "custom":
                        raw_models = data.get("model_ids") or []
                        if isinstance(raw_models, str):
                            models_tuple = tuple(s.strip() for s in raw_models.split(",") if s.strip())
                        elif isinstance(raw_models, list):
                            models_tuple = tuple(str(s).strip() for s in raw_models if str(s).strip())
                        else:
                            models_tuple = ()
                        spec = CustomProviderSpec(
                            provider_id=str(data.get("provider_id") or "").strip(),
                            name=str(data.get("name") or "").strip(),
                            base_url=str(data.get("base_url") or "").strip(),
                            api_key=api_key,
                            model_ids=models_tuple,
                        )
                        result = outer._on_configure_custom(spec)
                    else:
                        provider_id = str(data.get("provider_id") or "").strip()
                        label = str(data.get("label") or "").strip() or None
                        result = outer._on_connect_builtin(provider_id, api_key, label)
                except Exception as exc:
                    safe_err = str(exc).replace(api_key, "[REDACTED]") if api_key else str(exc)
                    result = ProviderConnectResult(
                        ok=False,
                        provider_id=str(data.get("provider_id") or ""),
                        error=safe_err,
                    )

                safe_payload = result.to_dict()
                if result.ok:
                    outer._result = result
                    outer._done.set()
                else:
                    outer._last_failure = result
                self._send_json(
                    HTTPStatus.OK if result.ok else HTTPStatus.BAD_REQUEST,
                    safe_payload,
                )

        self._httpd = ThreadingHTTPServer((self.host, 0), _Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="antigravity-direct-api-portal",
            daemon=True,
        )
        self._thread.start()
        return self.url

    def open_browser(self) -> bool:
        """Open the tokenized local setup URL in the OS default browser (Windows/macOS/Linux)."""
        try:
            return bool(webbrowser.open(self.url, new=2))
        except Exception:
            return False

    def wait(self, timeout_s: float = 300.0) -> ProviderConnectResult | None:
        """Wait until the user submits, cancels, or `timeout_s` elapses."""
        self._done.wait(timeout=max(0.0, timeout_s))
        return self._result

    def stop(self) -> None:
        """Shut down the ephemeral loopback HTTP server cleanly."""
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            finally:
                self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


__all__ = ["DirectApiPortalServer"]
