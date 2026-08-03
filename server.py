"""Live viewer for CDP-enabled Electron apps (built for
`comfy-test --desktop-dev` runs, works for any Chromium/Electron app that
exposes a DevToolsActivePort file).

Three-panel browser UI:
  - top: continuous video of the app window, from CDP Page.startScreencast
  - bottom-left: application log (auto-discovered)
  - bottom-right: driver / test-harness log (auto-discovered)

Serves on http://<host-ip>:8001/. Runs on macOS, Windows, Linux.

Sources:
  - Screencast: attaches to the target app's CDP endpoint (port discovered
    via <app-userData>/DevToolsActivePort). Same primitive playwright uses
    for its video recorder — chromium's compositor. No OS
    screen-recording / accessibility permissions required (frames come from
    the app itself, not the OS display server).
  - Logs:
    - "comfyui" panel — reads ComfyUI's live stdout at
      `<installPath>/logs/comfyui.log` (installPath resolved from
      Comfy Desktop's installations.json). Live during the run;
      falls back to the merged system.log if not available.
    - "driver" panel — reads the newest test-run's session.log at
      ~/logs/CADabra-*/dev/{macos,windows}-desktop-dev/session.log.
    Both re-evaluated per request so a fresh run gets picked up
    without restarting the viewer.

Deps: stdlib + websocket-client (`pip install websocket-client`).

Environment variable overrides:
  LIVE_VIEWER_PORT       server port (default 8001)
  LIVE_VIEWER_CDP_FILE   path to DevToolsActivePort (override auto-detect)
  LIVE_VIEWER_LOGS_ROOT  base dir for log auto-discovery (default ~/logs)
  LIVE_VIEWER_APP_NAME   Electron app userData dir name (default "Comfy Desktop")
"""
import base64
import glob
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import urllib.request
from pathlib import Path

import websocket  # from websocket-client


def _default_cdp_port_file(app_name: str) -> Path:
    """Return the platform-specific default DevToolsActivePort path for an
    Electron app whose userData dir is named `app_name`.

    Electron writes DevToolsActivePort to `<userData>/DevToolsActivePort`
    when launched with `--remote-debugging-port=0`. userData location:
      - macOS:   ~/Library/Application Support/<app_name>/
      - Windows: %APPDATA%\\<app_name>\\   (typically C:\\Users\\<u>\\AppData\\Roaming)
      - Linux:   ~/.config/<app_name>/
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / app_name / "DevToolsActivePort"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app_name / "DevToolsActivePort"
    return Path.home() / ".config" / app_name / "DevToolsActivePort"


APP_NAME = os.environ.get("LIVE_VIEWER_APP_NAME", "Comfy Desktop")
PORT = int(os.environ.get("LIVE_VIEWER_PORT", "8001"))
CDP_PORT_FILE = Path(os.environ["LIVE_VIEWER_CDP_FILE"]) if os.environ.get("LIVE_VIEWER_CDP_FILE") \
                else _default_cdp_port_file(APP_NAME)
LOGS_ROOT = Path(os.environ.get("LIVE_VIEWER_LOGS_ROOT", str(Path.home() / "logs")))


# ---------------------------------------------------------------------------
# Screencast thread: connects to Comfy Desktop CDP, streams frames into a
# shared latest-frame slot; MJPEG consumers block on a Condition.
# ---------------------------------------------------------------------------
_latest_jpeg = None
_frame_cond = threading.Condition()
_frame_seq = 0
_status = {"cdp_port": None, "attached_url": None, "last_frame_at": 0, "error": None}


def _find_active_page(port):
    """Pick a page target to screencast. Prefer the panel/chooser or a
    real ComfyUI page over the tiny title-bar/system-modal helpers."""
    try:
        pages = json.loads(urllib.request.urlopen(f"http://localhost:{port}/json/list", timeout=2).read())
    except Exception as e:
        _status["error"] = f"json/list: {e}"
        return None
    real = [p for p in pages if p.get("type") == "page" and not p.get("url", "").startswith("devtools://")]
    if not real:
        return None
    # Priority: ComfyUI server page > panel.html > first page
    for p in real:
        url = p.get("url", "")
        if "127.0.0.1:8000" in url or "localhost:8000" in url or "ComfyUI" in (p.get("title") or ""):
            return p
    for p in real:
        if "panel.html" in p.get("url", ""):
            return p
    return real[0]


def _screencast_loop():
    global _latest_jpeg, _frame_seq
    msg_id = 0
    while True:
        try:
            if not CDP_PORT_FILE.exists():
                _status["error"] = "no DevToolsActivePort — is Comfy Desktop running?"
                _status["cdp_port"] = None
                time.sleep(1.5)
                continue
            port = int(CDP_PORT_FILE.read_text().splitlines()[0].strip())
            _status["cdp_port"] = port
            page = _find_active_page(port)
            if not page:
                _status["error"] = "CDP up but no page targets yet"
                time.sleep(1)
                continue
            ws_url = page["webSocketDebuggerUrl"]
            _status["attached_url"] = page.get("url", "")
            _status["error"] = None
            print(f"[screencast] attach {page.get('title')} {ws_url}", flush=True)

            ws = websocket.create_connection(ws_url, timeout=10,
                                             origin=f"http://localhost:{port}")
            msg_id += 1
            ws.send(json.dumps({
                "id": msg_id,
                "method": "Page.startScreencast",
                "params": {"format": "jpeg", "quality": 70,
                           "maxWidth": 1920, "maxHeight": 1200,
                           "everyNthFrame": 1},
            }))
            # Force an immediate baseline frame. Page.startScreencast ONLY
            # emits frames on compositor commits, so an idle page (wizard
            # sitting there, no animation) = 0 fps and the viewer stays
            # black indefinitely. captureScreenshot forces a render, which
            # both seeds our first frame and — via the watchdog below —
            # keeps the viewer updating during long idle stretches.
            msg_id += 1
            ws.send(json.dumps({"id": msg_id, "method": "Page.captureScreenshot",
                                "params": {"format": "jpeg", "quality": 70}}))
            last_capture_at = time.time()

            ws.settimeout(0.5)   # short so we can watchdog idle pages
            while True:
                try:
                    raw = ws.recv()
                except (websocket.WebSocketTimeoutException, TimeoutError):
                    # No frame in 0.5s. If nothing's landed in 2s, kick a
                    # manual capture so idle pages still update.
                    now = time.time()
                    if (now - _status.get("last_frame_at", 0) > 2.0
                            and now - last_capture_at > 2.0):
                        msg_id += 1
                        ws.send(json.dumps({"id": msg_id, "method": "Page.captureScreenshot",
                                            "params": {"format": "jpeg", "quality": 70}}))
                        last_capture_at = now
                    continue
                if not raw:
                    break
                m = json.loads(raw)
                if m.get("method") == "Page.screencastFrame":
                    data = base64.b64decode(m["params"]["data"])
                    sid = m["params"]["sessionId"]
                    with _frame_cond:
                        _latest_jpeg = data
                        _frame_seq += 1
                        _status["last_frame_at"] = time.time()
                        _frame_cond.notify_all()
                    msg_id += 1
                    ws.send(json.dumps({"id": msg_id, "method": "Page.screencastFrameAck",
                                        "params": {"sessionId": sid}}))
                elif "result" in m and isinstance(m.get("result"), dict) and "data" in m["result"]:
                    # captureScreenshot response — same handling as a stream frame.
                    data = base64.b64decode(m["result"]["data"])
                    with _frame_cond:
                        _latest_jpeg = data
                        _frame_seq += 1
                        _status["last_frame_at"] = time.time()
                        _frame_cond.notify_all()
                elif m.get("method") == "Inspector.detached":
                    break
        except Exception as e:
            _status["error"] = f"screencast: {e.__class__.__name__}: {e}"
            print(f"[screencast] {_status['error']}", flush=True)
            time.sleep(1.5)


# ---------------------------------------------------------------------------
# Log-file auto-discovery. Re-evaluated on each request so a fresh test run
# takes effect without restarting the server.
# ---------------------------------------------------------------------------
_LOG_DIR_PATTERNS = (
    # New unified layout: <run>/<branch>/<platform>. Branch varies
    # (main for bare --desktop, dev for --desktop --dev, or whatever
    # --branch overrides). Platform is the bare name (no -dev suffix).
    "*/*/macos-desktop",
    "*/*/windows-desktop",
    "*/*/windows-desktop-cuda",
    # Legacy -dev-suffixed dirs from pre-refactor runs — kept so
    # historic runs still resolve if the live viewer is aimed at one.
    "*/*/macos-desktop-dev",
    "*/*/windows-desktop-dev",
)


def _latest_run_dir():
    """Newest test-run dir across all known platform-variant patterns.
    Order in _LOG_DIR_PATTERNS doesn't matter — we score by mtime across
    the union."""
    hits = []
    for pat in _LOG_DIR_PATTERNS:
        hits.extend(glob.glob(str(LOGS_ROOT / pat)))
    if not hits:
        return None
    hits.sort(key=lambda p: os.path.getmtime(p))
    return Path(hits[-1])


def _comfy_desktop_installations_json() -> Path:
    """Path to Comfy Desktop's installations.json, per-OS."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME / "installations.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME / "installations.json"
    return Path.home() / ".config" / APP_NAME / "installations.json"


def _comfyui_stdout_log() -> "Path|None":
    """Live path to ComfyUI's server stdout log. Comfy Desktop redirects
    its Python child's stdout to `<installPath>/logs/comfyui.log`. Read
    installations.json to find the active install.
    Returns None if not resolvable yet (first-run before wizard writes
    installations.json)."""
    p = _comfy_desktop_installations_json()
    if not p.is_file():
        return None
    try:
        data = json.load(open(p))
    except Exception:
        return None
    for inst in (data if isinstance(data, list) else []):
        if inst.get("sourceId") == "standalone" and inst.get("installPath"):
            candidate = Path(inst["installPath"]) / "logs" / "comfyui.log"
            if candidate.exists():
                return candidate
    return None


def _log_path(which):
    """which: 'comfyui' | 'driver'
    - comfyui: prefers ComfyUI's live stdout at
      <installPath>/logs/comfyui.log (never rotated during a run).
      Falls back to the merged system.log inside the test-run dir
      (only present post-run, written by comfy-test's merge_logs.py).
    - driver: the driver's own session.log inside the test-run dir
      (populated live via the driver's log() function).
    """
    if which == "comfyui":
        live = _comfyui_stdout_log()
        if live is not None:
            return live
    d = _latest_run_dir()
    if not d:
        return None
    return d / ("logs/system.log" if which == "comfyui" else "session.log")


# ---------------------------------------------------------------------------
# HTTP + MJPEG server. Threaded so screencast pushes + log tails don't block
# each other.
# ---------------------------------------------------------------------------
INDEX_HTML = """<!doctype html>
<html><head><title>live: comfy-test desktop-dev</title><style>
* { box-sizing: border-box }
html, body { margin: 0; height: 100%; background: #111; color: #ddd; font-family: -apple-system, sans-serif; }
.grid {
  display: grid; height: 100vh; gap: 4px;
  grid-template-rows: 1fr 320px;
  grid-template-columns: 1fr 1fr;
  grid-template-areas: "screen screen" "leftlog rightlog";
}
.screen { grid-area: screen; display: flex; justify-content: center; align-items: center; background: #000; overflow: hidden; position: relative; }
.screen img { max-width: 100%; max-height: 100%; display: block; }
.status { position: absolute; top: 8px; left: 8px; padding: 4px 8px; background: rgba(0,0,0,.6); border-radius: 4px; font-family: SF Mono, monospace; font-size: 11px; color: #9c9; }
.panel { background: #0a0a0a; display: flex; flex-direction: column; min-height: 0; }
.panel .hdr { padding: 6px 10px; background: #1a1a1a; font-size: 12px; text-transform: uppercase; letter-spacing: .08em; color: #888; border-bottom: 1px solid #222; display: flex; justify-content: space-between; }
.panel .hdr .path { font-family: SF Mono, monospace; font-size: 10px; color: #555; text-transform: none; letter-spacing: 0; }
.panel pre { margin: 0; padding: 8px 10px; overflow: auto; flex: 1; font-family: "SF Mono", ui-monospace, monospace; font-size: 11px; line-height: 1.4; white-space: pre-wrap; word-break: break-word; color: #cfcfcf; }
.left  { grid-area: leftlog; }
.right { grid-area: rightlog; }
</style></head>
<body><div class="grid">
  <div class="screen">
    <img id="stream" src="/screen.mjpg" onerror="setTimeout(()=>this.src='/screen.mjpg?t='+Date.now(), 1500)"/>
    <div class="status" id="status">connecting…</div>
  </div>
  <div class="panel left">
    <div class="hdr"><span>comfyui</span><span class="path" id="path-comfyui">—</span></div>
    <pre id="log-comfyui"></pre>
  </div>
  <div class="panel right">
    <div class="hdr"><span>driver</span><span class="path" id="path-driver">—</span></div>
    <pre id="log-driver"></pre>
  </div>
</div>
<script>
async function pollStatus() {
  while (true) {
    try {
      const r = await fetch('/status'); const s = await r.json();
      const bits = [];
      if (s.cdp_port) bits.push('cdp :' + s.cdp_port);
      if (s.attached_url) bits.push('page ' + (s.attached_url.slice(-40)));
      if (s.last_frame_at) {
        const age = (Date.now()/1000 - s.last_frame_at);
        bits.push(age < 3 ? 'live' : ('idle ' + age.toFixed(0) + 's'));
      }
      if (s.error) bits.push('!' + s.error);
      document.getElementById('status').textContent = bits.join(' · ') || '—';
      document.getElementById('path-comfyui').textContent = s.log_comfyui || '(no run yet)';
      document.getElementById('path-driver').textContent = s.log_driver || '(no run yet)';
    } catch(e) {}
    await new Promise(r => setTimeout(r, 1000));
  }
}
async function tail(which, elId) {
  let offset = 0, lastPath = null;
  const el = document.getElementById(elId);
  while (true) {
    try {
      const r = await fetch('/log/' + which + '?offset=' + offset);
      const path = r.headers.get('X-Log-Path') || '';
      if (path !== lastPath) { el.textContent = ''; offset = 0; lastPath = path; continue; }
      const text = await r.text();
      offset = parseInt(r.headers.get('X-Log-Offset') || '0');
      if (text) {
        const nearBottom = (el.scrollTop + el.clientHeight) >= (el.scrollHeight - 30);
        el.textContent += text;
        if (nearBottom) el.scrollTop = el.scrollHeight;
      }
    } catch(e) {}
    await new Promise(r => setTimeout(r, 700));
  }
}
pollStatus(); tail('comfyui', 'log-comfyui'); tail('driver', 'log-driver');
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass  # quiet

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, "text/html; charset=utf-8", INDEX_HTML.encode())
        elif path == "/screen.mjpg":
            self._stream_mjpeg()
        elif path == "/status":
            d = _latest_run_dir()
            body = {
                **_status,
                "log_comfyui": str(_log_path("comfyui")) if _log_path("comfyui") else None,
                "log_driver": str(_log_path("driver")) if _log_path("driver") else None,
                "run_dir": str(d) if d else None,
            }
            self._send(200, "application/json", json.dumps(body).encode())
        elif path == "/log/comfyui":
            self._send_log("comfyui")
        elif path == "/log/driver":
            self._send_log("driver")
        else:
            self._send(404, "text/plain", b"nope")

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_log(self, which):
        p = _log_path(which)
        qs = self.path.split("?", 1)[1] if "?" in self.path else ""
        offset = 0
        for kv in qs.split("&"):
            if kv.startswith("offset="):
                try: offset = int(kv[7:])
                except: offset = 0
        if not p or not p.exists():
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("X-Log-Path", str(p) if p else "")
            self.send_header("X-Log-Offset", "0")
            self.end_headers()
            return
        size = p.stat().st_size
        if offset > size:  # log rotated / smaller; restart
            offset = 0
        try:
            with open(p, "rb") as f:
                f.seek(offset)
                chunk = f.read(64 * 1024)
        except Exception as e:
            chunk = f"[read error: {e}]".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("X-Log-Path", str(p))
        self.send_header("X-Log-Offset", str(offset + len(chunk)))
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(chunk)

    def _stream_mjpeg(self):
        boundary = b"--frame"
        self.send_response(200)
        self.send_header("Age", "0")
        self.send_header("Cache-Control", "no-cache, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()
        last_seq = -1
        try:
            while True:
                with _frame_cond:
                    if _frame_seq == last_seq:
                        _frame_cond.wait(timeout=5)
                    frame = _latest_jpeg
                    seq = _frame_seq
                if frame is None:
                    time.sleep(0.5)
                    continue
                if seq == last_seq:
                    continue
                last_seq = seq
                header = (b"\r\n" + boundary + b"\r\n"
                          + b"Content-Type: image/jpeg\r\n"
                          + b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n")
                try:
                    self.wfile.write(header)
                    self.wfile.write(frame)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
        except Exception as e:
            print(f"[mjpeg] client dropped: {e}", flush=True)


class ThreadedTCP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    t = threading.Thread(target=_screencast_loop, daemon=True)
    t.start()
    print(f"live viewer on http://0.0.0.0:{PORT}/", flush=True)
    srv = ThreadedTCP(("0.0.0.0", PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
