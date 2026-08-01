# electrondebug-live-viewer

Browser-based live viewer for Chromium DevTools Protocol (CDP) endpoints on
Electron apps. Streams the app's window as MJPEG video plus tails two log
files in a single browser page.

Built for iterating on ComfyUI Desktop / `comfy-test --desktop-dev` runs
without needing screen recording permissions, VNC, or a physical display —
frames come from Chromium's compositor via `Page.startScreencast`, so the
viewer works even for apps running under a background/SSH session.

## Layout

```
┌─────────────────────────────────────────────────────────┐
│                                                         │
│               live video of app window                  │
│              (Page.startScreencast frames)              │
│                                                         │
├────────────────────────┬────────────────────────────────┤
│  application log       │  driver / test-harness log     │
│  (system.log, tailed)  │  (session.log, tailed)         │
└────────────────────────┴────────────────────────────────┘
```

## Usage

```bash
pip install websocket-client
python server.py
```

Open in a browser: `http://<host-ip>:8001/`

The viewer:
- Discovers the CDP port by reading `<userData>/DevToolsActivePort`
- Auto-attaches when the target app comes up
- Emits screencast frames continuously; falls back to periodic
  `Page.captureScreenshot` for idle pages that don't compositor-update
- Auto-discovers the newest test-run dir in `~/logs/` for the two log
  tails (patterns configurable — see below)

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `LIVE_VIEWER_PORT` | `8001` | HTTP port to serve on |
| `LIVE_VIEWER_APP_NAME` | `Comfy Desktop` | Electron app's userData dir name |
| `LIVE_VIEWER_CDP_FILE` | (auto) | Override path to DevToolsActivePort |
| `LIVE_VIEWER_LOGS_ROOT` | `~/logs` | Base dir for log auto-discovery |

Default `LIVE_VIEWER_CDP_FILE` per OS:
- macOS: `~/Library/Application Support/<APP_NAME>/DevToolsActivePort`
- Windows: `%APPDATA%\<APP_NAME>\DevToolsActivePort`
- Linux: `~/.config/<APP_NAME>/DevToolsActivePort`

## Target-app requirements

The Electron app must be launched with `--remote-debugging-port=<port>`
(the viewer picks up any port via the DevToolsActivePort file, so `=0`
is fine). Since Chromium 111+, also pass `--remote-allow-origins=*` so
the WebSocket handshake isn't rejected:

```bash
# macOS
open -a "Comfy Desktop" --args --remote-debugging-port=0 --remote-allow-origins='*'

# Windows
"Comfy Desktop.exe" --remote-debugging-port=0 --remote-allow-origins=*
```

## Endpoints

| Path | Purpose |
|---|---|
| `GET /` | Three-panel HTML UI |
| `GET /screen.mjpg` | MJPEG stream (multipart/x-mixed-replace) |
| `GET /status` | JSON: CDP port, attached URL, last frame timestamp, log paths |
| `GET /log/comfyui?offset=N` | Tail of the app log from byte offset N |
| `GET /log/driver?offset=N` | Tail of the driver log from byte offset N |

## Deps

- Python 3.10+ (works on 3.12, 3.13, 3.14)
- `websocket-client` (only non-stdlib dep)

## License

MIT
