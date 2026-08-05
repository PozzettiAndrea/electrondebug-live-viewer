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
      <logs-root>/<run>/<branch>/<platform>/session.log.
    Both re-evaluated per request so a fresh run gets picked up
    without restarting the viewer.

Log roots are auto-discovered, since the location depends on how the run
was launched: `cds test` writes to <install>/logs (derived from the
persisted CDS_ROOT), a direct `comfy-test run` to ~/comfy-test-logs. All
known roots are searched and the newest run wins.

On Windows, %APPDATA%/%USERPROFILE% can name the SYSTEM account when this
is started from an agent harness or scheduled task. Every path resolver
here rejects such values and falls back to the real profile, otherwise the
video panel stays black forever with "no DevToolsActivePort".

Deps: stdlib + websocket-client (`pip install websocket-client`).

Environment variable overrides:
  LIVE_VIEWER_PORT       server port (default 8001)
  LIVE_VIEWER_CDP_FILE   path to DevToolsActivePort (override auto-detect)
  LIVE_VIEWER_LOGS_ROOT  log root(s) for auto-discovery; several may be
                         given, separated by os.pathsep (';' on Windows).
                         Overrides auto-discovery entirely.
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


# Electron userData dir names this app has shipped under, newest first. A
# rename must not require touching every resolver, so all of them iterate
# this list.
APP_NAME_VARIANTS = ("Comfy Desktop", "ComfyUI")


def _real_user_profile() -> Path:
    """The actual logged-in user's profile root on Windows.

    USERPROFILE/APPDATA can name the SYSTEM account when this server is
    started from an agent harness, a scheduled task, or a service-spawned
    shell -- in which case they point at
    C:\\Windows\\system32\\config\\systemprofile\\..., where Electron will
    never write anything. Mirrors _resolve_user_profile() in comfy-test's
    cli/_desktop_runner.py, which exists for exactly this reason.
    """
    up = os.environ.get("USERPROFILE", "")
    if up and "systemprofile" not in up.lower():
        return Path(up)
    name = os.environ.get("USERNAME", "")
    # Machine accounts appear as ANDREW-PC$; never a real profile.
    if name and name.upper() != "SYSTEM" and not name.endswith("$"):
        p = Path("C:/Users") / name
        if p.is_dir():
            return p
    for cand in sorted(glob.glob(r"C:\Users\*")):
        pp = Path(cand)
        if pp.name.lower() in ("default", "default user", "public", "all users"):
            continue
        if any((pp / "AppData/Roaming" / n).is_dir() for n in APP_NAME_VARIANTS):
            return pp
    return Path.home()


def _userdata_dir(app_name: str) -> Path:
    """<userData> for an Electron app, on the current platform."""
    if sys.platform == "win32":
        return _real_user_profile() / "AppData" / "Roaming" / app_name
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app_name
    return Path.home() / ".config" / app_name


def _default_cdp_port_file(app_name: str) -> Path:
    """DevToolsActivePort path, preferring a variant that actually exists.

    Electron writes it to `<userData>/DevToolsActivePort` when launched with
    `--remote-debugging-port=0`. `app_name` is tried first, then the other
    known variants, so a rename does not blank the viewer. Falls back to the
    requested name so callers always get a path to report.
    """
    names = [app_name] + [n for n in APP_NAME_VARIANTS if n != app_name]
    for n in names:
        p = _userdata_dir(n) / "DevToolsActivePort"
        if p.exists():
            return p
    return _userdata_dir(app_name) / "DevToolsActivePort"


def _cds_logs_root():
    """Where `cds test` writes, derived from the persisted CDS_ROOT.

    cds sets COMFY_TEST_LOGS_DIR only inside its own process, so a viewer
    started from a separate terminal never sees it. But CDS_ROOT *is* a
    persisted user env var, and cds's default is deterministic:
    config.py does INSTALL_DIR = CDS_ROOT.parent.parent, then
    run_direct() uses INSTALL_DIR/"logs". Returns None if CDS_ROOT is unset.
    """
    cds_root = os.environ.get("CDS_ROOT")
    if not cds_root:
        return None
    return Path(cds_root).parent.parent / "logs"


def _logs_roots() -> list:
    """Every dir that might hold run trees. Newest match wins downstream.

    LIVE_VIEWER_LOGS_ROOT overrides everything and accepts several paths
    separated by os.pathsep. Otherwise search all known roots, because which
    one is used depends on how the run was launched: `cds test` writes to
    <install>/logs (D:\\logs here) while a direct `comfy-test run` falls back
    to ~/comfy-test-logs. Searching both means the viewer does not care.
    """
    override = os.environ.get("LIVE_VIEWER_LOGS_ROOT")
    if override:
        return [Path(x) for x in override.split(os.pathsep) if x]
    roots, seen = [], set()
    for cand in (os.environ.get("COMFY_TEST_LOGS_DIR"),
                 _cds_logs_root(),
                 _real_user_profile() / "comfy-test-logs",
                 _real_user_profile() / "logs"):
        if not cand:
            continue
        p = Path(cand)
        if str(p).lower() not in seen:
            seen.add(str(p).lower())
            roots.append(p)
    return roots


APP_NAME = os.environ.get("LIVE_VIEWER_APP_NAME", "Comfy Desktop")
PORT = int(os.environ.get("LIVE_VIEWER_PORT", "8001"))


def _browser_ui_port_file():
    """DevToolsActivePort of comfy-test's browser-UI window, if one is up.

    comfy-test hands the ComfyUI frontend over to a real browser window after
    the node install, because Comfy Desktop's own Electron window never
    presents frames on a headless Windows box -- so a screencast attached to
    the Electron endpoint shows nothing while the actual test runs elsewhere.
    That browser gets its own CDP port, written under the run's debug dir.

    Prefer it when present: it is the window the test is actually driving.
    """
    run = _latest_run_dir()
    if not run:
        return None
    p = run / "debug" / "electron_inspect" / "browser-ui-profile" / "DevToolsActivePort"
    try:
        if not p.is_file():
            return None
        port = int(p.read_text().splitlines()[0].strip())
    except (OSError, ValueError, IndexError):
        return None
    # The file outlives the run that wrote it, so a finished run would pin us
    # to a dead port until the next one starts. Only use it if something is
    # actually listening, otherwise fall back to the Electron endpoint.
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=1):
            return p
    except Exception:
        return None


def _cdp_port_file() -> Path:
    """Resolved per call, not cached at import: the app may not be running
    yet when the viewer starts, and the file appears mid-session."""
    override = os.environ.get("LIVE_VIEWER_CDP_FILE")
    if override:
        return Path(override)
    return _browser_ui_port_file() or _default_cdp_port_file(APP_NAME)


# ---------------------------------------------------------------------------
# Screencast thread: connects to Comfy Desktop CDP, streams frames into a
# shared latest-frame slot; MJPEG consumers block on a Condition.
# ---------------------------------------------------------------------------
_latest_jpeg = None
_frame_cond = threading.Condition()
_frame_seq = 0
_status = {"cdp_port": None, "attached_url": None, "last_frame_at": 0, "error": None}

# Where the video comes from. Switch at runtime via GET /source?mode=...
#   cdp    - Page.startScreencast (the original path). Shows nothing when the
#            Electron window is not presenting, which is its normal state on a
#            headless Windows box: the window renders black and every CDP
#            capture hangs.
#   shots  - newest host_*.jpg written by comfy-test's session-1 screen-capture
#            loop (the Windows counterpart of macOS's /usr/sbin/screencapture).
#            Photographs the whole desktop, so it works regardless of what
#            chromium is doing.
#   auto   - cdp while it is producing frames, shots once it goes quiet.
_SOURCE_MODES = ("auto", "cdp", "shots")
_source_mode = "auto"
_shots_status = {"active": False, "path": None, "n": 0}
# How stale the cdp stream must get before `auto` falls back to shots.
_AUTO_FALLBACK_AFTER_S = 6.0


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
            cdp_port_file = _cdp_port_file()
            if not cdp_port_file.exists():
                _status["error"] = (f"no DevToolsActivePort at {cdp_port_file} "
                                    f"— is Comfy Desktop running?")
                _status["cdp_port"] = None
                time.sleep(1.5)
                continue
            port = int(cdp_port_file.read_text().splitlines()[0].strip())
            _status["cdp_port"] = port
            page = _find_active_page(port)
            if not page:
                # Don't clobber a more specific error. _find_active_page sets
                # "json/list: <err>" when the port itself is dead — which is
                # what a stale DevToolsActivePort looks like after the app
                # exits. Reporting "no page targets yet" for that sends you
                # hunting for a rendering bug instead of a dead process.
                if not str(_status.get("error", "")).startswith("json/list:"):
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
            #
            # fromSurface=False is load-bearing: the default (True) asks the
            # compositor for the composited window surface, which a
            # minimized/occluded/non-committing window never produces — the
            # request then hangs forever, the watchdog stops firing, and the
            # canvas never returns after a reload. False renders from the
            # renderer process instead and needs no surface. Same reason
            # comfy-test's page.screenshot() times out at 30s on this box.
            msg_id += 1
            ws.send(json.dumps({"id": msg_id, "method": "Page.captureScreenshot",
                                "params": {"format": "jpeg", "quality": 70,
                                               "fromSurface": False}}))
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
                                            "params": {"format": "jpeg", "quality": 70,
                                               "fromSurface": False}}))
                        last_capture_at = now
                    continue
                if not raw:
                    break
                m = json.loads(raw)
                if m.get("method") == "Page.screencastFrame":
                    data = base64.b64decode(m["params"]["data"])
                    sid = m["params"]["sessionId"]
                    _publish_cdp_frame(data)
                    msg_id += 1
                    ws.send(json.dumps({"id": msg_id, "method": "Page.screencastFrameAck",
                                        "params": {"sessionId": sid}}))
                elif "result" in m and isinstance(m.get("result"), dict) and "data" in m["result"]:
                    # captureScreenshot response — same handling as a stream frame.
                    _publish_cdp_frame(base64.b64decode(m["result"]["data"]))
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


def _publish_cdp_frame(data):
    """Hand a CDP frame to the MJPEG stream, unless the user pinned `shots`.

    Both producers share `_latest_jpeg`. Without this gate the screencast loop
    kept publishing while the screenshots loop published too, so the picture
    alternated between the two sources ~once a second -- which looked like the
    `screenshots` button flickering back to video.

    `last_frame_at` is still updated even when the frame is dropped: it tracks
    CDP *liveness*, and `auto` keys off it. Letting it go stale while pinned to
    `shots` would make a later switch back to `auto` wrongly conclude CDP is
    dead. Converse of the note in _shots_loop, which never touches it.
    """
    global _latest_jpeg, _frame_seq
    with _frame_cond:
        _status["last_frame_at"] = time.time()
        if _source_mode == "shots":
            return
        _latest_jpeg = data
        # Only bump seq when the image really changed; a bump with identical
        # bytes makes the stream resend a duplicate frame.
        _frame_seq += 1
        _frame_cond.notify_all()


def _shots_dir():
    """Frames dir of the newest run, where host_*.jpg land."""
    d = _latest_run_dir()
    return (d / "debug" / "electron_inspect" / "frames") if d else None


def _newest_shot(where):
    """Path of the highest-numbered host_*.jpg, or None.

    Sorted by name, not mtime: the writer pads to 6 digits so lexical order is
    numeric order, and it avoids picking a half-written file whose mtime is
    newest but whose bytes are incomplete.
    """
    if not where or not where.is_dir():
        return None
    names = sorted(p for p in where.glob("host_*.jpg"))
    return names[-1] if names else None


def _shots_loop():
    """Feed the newest screen-capture JPEG into the same slot the MJPEG
    stream reads, so switching source needs no change downstream."""
    global _latest_jpeg, _frame_seq
    last_sent = None
    while True:
        try:
            use_shots = _source_mode == "shots" or (
                _source_mode == "auto"
                and time.time() - (_status.get("last_frame_at") or 0)
                > _AUTO_FALLBACK_AFTER_S
            )
            if not use_shots:
                _shots_status["active"] = False
                time.sleep(0.5)
                continue
            shot = _newest_shot(_shots_dir())
            _shots_status["active"] = True
            _shots_status["path"] = str(shot) if shot else None
            if shot and shot != last_sent:
                data = shot.read_bytes()
                if data:
                    last_sent = shot
                    _shots_status["n"] += 1
                    with _frame_cond:
                        _latest_jpeg = data
                        _frame_seq += 1
                        # Deliberately NOT touching last_frame_at: that tracks
                        # cdp liveness, and auto-mode keys off it. Bumping it
                        # here would make auto flip straight back to cdp.
                        _frame_cond.notify_all()
        except Exception:
            pass
        time.sleep(0.7)


def _latest_run_dir():
    """Newest test-run dir across all known roots and platform variants.

    Order doesn't matter — we score by mtime across the union, so whichever
    root the current run is writing to wins. Roots are re-read per call so
    the viewer can be started before a run and still pick it up."""
    hits = []
    for root in _logs_roots():
        for pat in _LOG_DIR_PATTERNS:
            hits.extend(glob.glob(str(root / pat)))
    if not hits:
        return None
    hits.sort(key=lambda p: os.path.getmtime(p))
    return Path(hits[-1])


def _comfy_desktop_installations_json() -> Path:
    """Path to Comfy Desktop's installations.json.

    Same variant-probing and SYSTEM-profile avoidance as the CDP port file:
    a raw %APPDATA% here silently blanks the comfyui.log panel.
    """
    names = [APP_NAME] + [n for n in APP_NAME_VARIANTS if n != APP_NAME]
    for n in names:
        p = _userdata_dir(n) / "installations.json"
        if p.is_file():
            return p
    return _userdata_dir(APP_NAME) / "installations.json"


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
.src { position: absolute; top: 8px; right: 8px; display: flex; gap: 4px; }
.src button { font: 11px/1 SF Mono, monospace; padding: 5px 9px; border: 1px solid #333; border-radius: 4px; background: rgba(0,0,0,.6); color: #999; cursor: pointer; }
.src button:hover { border-color: #555; color: #ccc; }
.src button.on { background: #2a4; border-color: #2a4; color: #041; }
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
    <div class="src">
      <button data-mode="auto">auto</button>
      <button data-mode="cdp">cdp</button>
      <button data-mode="shots">screenshots</button>
    </div>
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
      // Always say which mechanism is actually on screen. A black picture is
      // impossible to attribute otherwise -- cdp showing a dead window and
      // screenshots showing a dead window look identical.
      bits.push('src ' + s.source_mode +
                (s.source_mode === 'auto' ? '→' + s.source_live : '') +
                ' (' + s.shots_available + ' shots)');
      if (s.error) bits.push('!' + s.error);
      document.getElementById('status').textContent = bits.join(' · ') || '—';
      document.querySelectorAll('.src button').forEach(b =>
        b.classList.toggle('on', b.dataset.mode === s.source_mode));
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
document.querySelectorAll('.src button').forEach(b => {
  b.onclick = async () => {
    await fetch('/source?mode=' + b.dataset.mode);
    // Re-request the stream: the running multipart response keeps serving
    // from the shared slot, but a nudge makes the switch feel immediate.
    const img = document.getElementById('stream');
    img.src = '/screen.mjpg?t=' + Date.now();
  };
});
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
        elif path == "/source":
            global _source_mode
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            want = ""
            for kv in qs.split("&"):
                if kv.startswith("mode="):
                    want = kv[5:]
            if want in _SOURCE_MODES:
                _source_mode = want
                self._send(200, "application/json",
                           json.dumps({"mode": _source_mode}).encode())
            else:
                self._send(400, "application/json", json.dumps(
                    {"error": "mode must be one of "
                              + ", ".join(_SOURCE_MODES)}).encode())
        elif path == "/status":
            d = _latest_run_dir()
            shots_dir = _shots_dir()
            body = {
                **_status,
                "log_comfyui": str(_log_path("comfyui")) if _log_path("comfyui") else None,
                "log_driver": str(_log_path("driver")) if _log_path("driver") else None,
                "run_dir": str(d) if d else None,
                # Which mechanism is on screen right now -- never leave this
                # ambiguous, or a black picture is impossible to attribute.
                "source_mode": _source_mode,
                "source_live": "shots" if _shots_status["active"] else "cdp",
                "shots_available": len(list(shots_dir.glob("host_*.jpg")))
                                   if shots_dir and shots_dir.is_dir() else 0,
                "shots_sent": _shots_status["n"],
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
    threading.Thread(target=_shots_loop, daemon=True).start()
    print(f"live viewer on http://0.0.0.0:{PORT}/", flush=True)
    print(f"  source: {_source_mode}  (switch at /source?mode="
          f"{'|'.join(_SOURCE_MODES)} or with the buttons top-right)",
          flush=True)
    srv = ThreadedTCP(("0.0.0.0", PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
