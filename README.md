# SysMonitor

A lightweight web-based system monitor for Windows. It serves a dashboard —
desktop, tablet and phone friendly — showing live CPU, RAM, GPU, storage,
Wi-Fi and screen monitoring, auto-detected from the machine it runs on.
The entire application is a single Python file with the dashboard embedded
inside it.

## About this project

A hobby build of mine — a lightweight way to watch my PC from any device on my network.

## Tools & services used

| Category | Tool / service | What it does here |
|---|---|---|
| Runtime | **Python 3.12** | Runs the whole app: stdlib `http.server`, `winreg`, `threading`, `deque` |
| Libraries | **psutil** | CPU %, per-core load, RAM, swap, disk usage, disk I/O, network I/O |
| Libraries | **mss** | Fast screen capture of every monitor |
| Libraries | **Pillow** | Compresses screen grabs to JPEG and resizes for phones |
| Windows | **netsh** | Connected Wi-Fi SSID, signal, band, channel |
| Windows | **nvidia-smi** | GPU utilization, VRAM, temperature (NVIDIA cards) |
| Windows | **PowerShell CIM** (`Win32_VideoController`) | GPU name + VRAM fallback when nvidia-smi is absent |
| Windows | **Registry** (`ProcessorNameString`) | Full CPU model name on the CPU page |
| Windows | **Startup folder + `wscript` watchdog** | Auto-start at login, relaunch on crash, no admin rights |
| Bundled | **Tahoma TTF** (Microsoft) | Genuine Windows XP font, served from `/fonts/` for the XP theme |
| Bundled | **Bliss wallpaper** | Embedded base64 JPEG — the Windows XP desktop background |
| Version control | **git + GitHub** | History and backup (`github.com/TonyzDevz/SysMonitor`) |
| Development | **OpenCode + AI models** | AI pair-programming throughout development (see next section) |

Deliberate **non**-dependencies: no web framework, no database, no build
step, no charting library — charts are hand-drawn Canvas 2D, history is a
JSON file, the server is the standard library.

## AI-assisted development

This project was built with an AI assistant inside **OpenCode** (desktop
app). The models used during development are hosted by the `basalt`
provider (the "Basalt Abliterated" Qwen-based lineage); the AI drafted code,
CSS themes and documentation, and each change was reviewed, tested and
committed here. Note for clarity: **the AI model is a development tool only**
— it is not a runtime dependency, and SysMonitor runs fine without it.

## Installation (streamlined)

### Quick start — 3 steps

1. Install **Python 3.12** from <https://python.org> (tick *Add python.exe to PATH*).
2. Run the one-shot setup from this folder:

   ```powershell
   powershell -ExecutionPolicy Bypass -File setup.ps1
   ```

3. Open <http://127.0.0.1:5072>.

`setup.ps1` automates everything else: it verifies Python, installs the
three dependencies (user-site first, so locked-down installs work), creates
the Startup-folder shortcut that runs the watchdog at login, starts the
server if it isn't running, and health-checks the API.

### Manual install (equivalent, for reference)

```powershell
pip install psutil mss pillow
pythonw SystemWeb.py
```

Then optionally: copy a shortcut to `SystemWeb_watch.vbs` into your Startup
folder.

### Optional components

- **NVIDIA GPU stats** — requires `nvidia-smi` on PATH. Without it the GPU
  page still shows the card name + VRAM via CIM, and utilization/temp read
  "n/a" instead of failing.
- **Multiple monitors / drives** — detected automatically; nothing to edit.

## Features

- **CPU** — total %, clock speed, full model name from the registry, per-core
  load chart with a 0–100 % scale
- **RAM** — usage %, live chart, swap/pagefile detail
- **GPU** — utilization, VRAM used/total, temperature (nvidia-smi, CIM fallback)
- **Storage** — one card + live read/write activity chart **per detected
  drive** (1, 2, 3, 4… drives, hot-plug re-detected every ~30 s)
- **Wi-Fi** — SSID, signal, band, channel, RSSI, live ↓/↑ throughput
- **Screens** — every detected monitor captured every 4 s and shown live
- **Windows XP desktop mode** — Bliss wallpaper, start menu, double-click
  desktop icons open draggable/minimizable windows for each monitor section,
  taskbar buttons, tray clock; scroll position survives live updates
- **Themes** — Night (aurora glass), Day, Liquid Chrome (mirror-polished),
  Basalt (volcanic obsidian), Windows XP — plus accent colour picker,
  all persisted per browser
- Chart history (60 samples) persisted to `SystemWeb_history.json`

## Technology

Backend: Python 3.12, `http.server` (ThreadingHTTPServer), psutil, mss,
Pillow. Frontend: hand-written HTML/CSS/JS in a single file, Canvas 2D
charts, CSS-variable theming. Watchdog: VBScript.
Git/GitHub for version control. AI-assisted development via OpenCode.

## Configuration

Settings live at the top of `SystemWeb.py`: `PORT` (5072),
`UPDATE_INTERVAL` (2.0 s), `HISTORY` (60 samples). Drives and monitors are
auto-detected — no drive list to maintain any more.

## HTTP endpoints

- `GET /` — dashboard · `GET /api` — JSON snapshot + history
- `GET /screen.jpg`, `/screen2.jpg`, … — one capture per monitor
- `GET /fonts/tahoma.ttf`, `/fonts/tahomabd.ttf` — bundled XP fonts
- `POST /debug` — client-side error reports → `monitor_debug.log`

## Auto-start & resilience

A Startup-folder shortcut launches `SystemWeb_watch.vbs`, which checks every
60 s whether the server process exists and relaunches it within ~a minute if
not. Survives crashes and reboots; no administrator rights needed.

## Limitations

- Screen tab is view-only (no remote mouse/keyboard — that needs full RDP).
- GPU temperature needs an NVIDIA GPU with nvidia-smi.
- Monitors one PC only.

## Rollback

`SystemWeb_v2.py` preserves the V2.209 dashboard and `SystemWeb_v1.py` the
original design; copy over `SystemWeb.py` and restart (the watchdog picks up
whichever file is in place). Full history is in git — `git log` /
`git checkout`. The pre-hash-migration SHA-1 `.git` backup lives in
`.git_sha1_old/` (gitignored; delete whenever you like).

## Troubleshooting

- Page won't load → check `pythonw` is running and port 5072 answers:
  `curl http://127.0.0.1:5072/api`
- Charts empty after restart → they refill within two minutes, or sooner
  from `SystemWeb_history.json`.
- Client-side errors → see `monitor_debug.log`.
- Git push complains about hash algorithm → the remote uses SHA-256;
  `git init --object-format=sha256` + `git fast-import` preserves history.

## Version definition

**Product name (formal, official):** *SysMonitor — Aurora Glass Edition*
**Version:** **1.1** — the permanent formal version of the product.
**Supersedes:** V2.209, which is retired. 2.209 lives on only as the
**"Basalt Abliterated" legacy line**: the archived lineage (the AI model
lineage that authored it) preserved as `SystemWeb_v2.py`, git tag `v2.209`,
and the git history. It receives no further feature work; bugs critical
enough to matter are ported forward into 1.1.

Versioning policy from here on: semantic `major.minor`. 1.1 is the baseline;
the internal iteration numbers used during development (V2.209.x, V3.000)
are folded into this line and no longer appear in the product UI.

Legacy transition dependencies that **are** maintained across 2.209 → 1.1
(all preserved in the current build): the watchdog contract
(`SystemWeb_watch.vbs` + Startup-folder shortcut), the `SystemWeb_history.json`
schema, the `/api` JSON shape (now with an added `product` identity block),
port 5072, the `/screen*.jpg` and
`/fonts/*` endpoint names, and the rollback files (`SystemWeb_v1.py`,
`SystemWeb_v2.py`).

Milestones: hardware auto-detection (drives / screens / CPU model / GPU) ·
Windows XP desktop mode + window manager · theme customization menu ·
Tahoma webfont · V2.209.x storage charts, dual monitor capture, history
persistence · V2.209 initial release.
