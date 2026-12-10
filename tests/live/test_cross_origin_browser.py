"""The Mini App's calls from another origin, made by a real browser: a page served from a second local port (set as
`web.origin`) does preflighted `fetch` calls (session from test-signed initData, a read, a write) and an `EventSource`
reconnect against the public listener, and writes each result into the DOM. Skipped without a system Chromium.

Run: `python3 -m pytest -q tests/live/test_cross_origin_browser.py` (stdlib and a system `chromium` or `google-chrome`).
"""
from vataga import shipped
import json
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from vataga.engine import api, events, settings
from tests.engine.test_telegram_auth import sign

BROWSER = next((found for name in ("chromium", "google-chrome", "chromium-browser") if (found := shutil.which(name))), None)
pytestmark = pytest.mark.skipif(BROWSER is None, reason="no chromium or google-chrome on PATH")

PAGE = """<!doctype html><meta charset=utf-8><body><pre id=out>running</pre><script>
const API = "http://127.0.0.1:%(port)s", INIT = %(init)s, out = {};
const finish = () => { document.getElementById("out").textContent = JSON.stringify(out); };
const check = (name, ok, status) => { out[name] = ok ? "ok" : "bad " + status; };
async function main() {
  try {
    let r = await fetch(API + "/api/session", {method: "POST", headers: {"X-Telegram-Init-Data": INIT}});
    const session = (await r.json()).session;
    check("session", r.status === 200 && !!session, r.status);
    const auth = {"Authorization": "Session " + session};
    r = await fetch(API + "/api/read", {headers: auth});
    check("read", r.status === 200 && (await r.json()).read === true, r.status);
    r = await fetch(API + "/api/write", {method: "POST", headers: {...auth, "Content-Type": "application/json"}, body: '{"a": 1}'});
    check("write", r.status === 200 && (await r.json()).wrote.a === 1, r.status);
    r = await fetch(API + "/api/read", {headers: {"Authorization": "Session wrong"}});
    check("expired", r.status === 401, r.status);
    // the stream ends after its first event: the browser reconnects by itself with Last-Event-ID
    const ids = [], source = new EventSource(API + "/api/stream?auth=" + encodeURIComponent(session));
    await new Promise(resolve => {
      source.onmessage = event => { ids.push(event.lastEventId); if (ids.length >= 2) resolve(); };
      setTimeout(resolve, 8000);
    });
    source.close();
    check("stream", ids.join(",") === "1,2", ids.join(","));
  } catch (error) { out.error = String(error); }
  finish();
}
main();
</script>"""


def free_port():
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


def serve_page(api_port, init):
    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            body = (PAGE % {"port": api_port, "init": json.dumps(init)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Page)


def test_the_browser_gets_through_cors(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    api_port = free_port()
    page = serve_page(api_port, sign(token="123:TEST", user=42, auth_date=int(time.time())))
    threading.Thread(target=page.serve_forever, daemon=True).start()
    (tmp_path / "bot.token").write_text("123:TEST\n")
    (tmp_path / "engine.toml").write_text(
        f'[api]\ntoken_file = "{tmp_path / "api.token"}"\nport = {free_port()}\npublic_port = {api_port}\n'
        f'[telegram]\ntoken_file = "{tmp_path / "bot.token"}"\nowners = [42]\n[web]\norigin = "http://127.0.0.1:{page.server_address[1]}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    server = api.Server(SimpleNamespace(), loaded, ports=(0, api_port), log=events.Log(tmp_path / "events", 100))

    def stream(server, query, headers, body):
        frame = b"id: 2\ndata: second\n\n" if headers.get("last-event-id") == "1" else b"retry: 200\nid: 1\ndata: first\n\n"
        return 200, api.Stream(chunk for chunk in (frame,))

    monkeypatch.setitem(api.ROUTES, ("GET", "/api/read"), lambda server, query, headers, body: (200, {"read": True}))
    monkeypatch.setitem(api.ROUTES, ("POST", "/api/write"), lambda server, query, headers, body: (200, {"wrote": json.loads(body)}))
    monkeypatch.setitem(api.ROUTES, ("GET", "/api/stream"), stream)
    server.start()
    try:
        done = subprocess.run(
            [BROWSER, "--headless", "--no-sandbox", "--disable-gpu", f"--user-data-dir={tmp_path / 'profile'}",
             "--virtual-time-budget=20000", "--dump-dom", f"http://127.0.0.1:{page.server_address[1]}/"],
            capture_output=True, text=True, timeout=60)
    finally:
        server.stop()
        page.shutdown()
    assert done.returncode == 0, done.stderr[-500:]
    text = done.stdout.split('<pre id="out">', 1)[1].split("</pre>", 1)[0]
    assert json.loads(text.replace("&quot;", '"')) == {"session": "ok", "read": "ok", "write": "ok", "expired": "ok", "stream": "ok"}
