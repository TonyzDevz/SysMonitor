# SysMonitor

A lightweight web based system monitor for Windows. It serves a mobile friendly dashboard that shows live CPU, RAM, GPU, storage activity, Wi-Fi and screen monitoring. The entire application is a single Python file with the dashboard HTML and JavaScript embedded inside it.

## Features

The CPU tab shows total usage, clock speed, core count and a per core chart. The RAM tab shows memory usage with a live chart. The GPU tab shows utilization, VRAM usage and temperature for NVIDIA cards via nvidia-smi. The Storage tab charts live read and write throughput in MB per second for drives C, E and F, so you can see data flowing in and out of each drive instead of just capacity. The WiFi tab shows the connected network, signal strength, link details and live download and upload throughput. The Screen tab shows periodic screenshots of every monitor so you can see what is happening on the PC desktop from your phone. Screenshots are captured every four seconds, downscaled to a maximum width of 1280 pixels and compressed as JPEG.

All charts keep sixty samples of history and scale their axes automatically. Chart history is saved to disk every ten seconds and reloaded at startup, so graphs are instantly full even after a crash or reboot.

## Technology

The backend uses Python 3.12 with psutil for system metrics, mss for screen capture and Pillow for image compression. The web server is built on the standard library http.server module with no framework. The frontend is hand written HTML, CSS and JavaScript using the Canvas 2D API for all charts, with no chart libraries and no build step. A VBScript watchdog keeps the server alive and a Startup folder shortcut launches it at login, all without administrator rights.

## Requirements

Install Python 3.12, then install the three dependencies:

    pip install psutil mss pillow

The GPU stress test in the tests folder additionally uses cupy-cuda12x. NVIDIA tools such as nvidia-smi must be available for GPU stats to appear.

## Configuration

The top of SystemWeb.py holds the main settings. PORT is 5072. UPDATE_INTERVAL is the seconds between samples, currently 2.0. HISTORY is the number of chart samples kept, currently 60. MONITOR_DRIVES lists the drives shown on the Storage tab, currently C, E and F. Change any of these and restart the server for them to take effect.

## Files

SystemWeb.py is the whole application: server, dashboard and screen capture. SystemWeb_v2.py is the preserved V2.209 dashboard (rollback copy). SystemWeb_v1.py is a backup of the original design. SystemWeb_watch.vbs is the watchdog script that relaunches the server if it ever exits. SystemWeb_history.json stores chart history between restarts and is generated at runtime. monitor_debug.log collects client side errors reported by the dashboard and is also generated at runtime. The tests folder holds stress test scripts for the CPU, RAM, GPU, disk and network, plus a screen capture performance measurement and a drive mapping helper.

## Running

Start the server in the foreground with:

    python SystemWeb.py

Start it hidden in the background with:

    Start-Process pythonw -ArgumentList 'E:\_Projects\SySmonitor\SystemWeb.py' -WindowStyle Hidden

Start it with the watchdog for full production behavior with:

    wscript.exe SystemWeb_watch.vbs

The server listens on port 5072. Locally the dashboard is at http://127.0.0.1:5072. If the port is already in use an instance is already running, check with Get-Process pythonw.

## HTTP endpoints

GET / serves the dashboard page. GET /api returns a JSON snapshot of every metric plus the full chart history. GET /screen.jpg returns the latest screenshot of the primary monitor and GET /screen2.jpg, /screen3.jpg and so on serve any additional monitors. POST /debug appends client side error reports to monitor_debug.log. Screen endpoints answer 503 until the first capture is ready.

## Auto start and resilience

At every login the shortcut named SystemWeb.lnk in the Startup folder (%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup) launches the watchdog. The watchdog checks every sixty seconds whether a pythonw process running SystemWeb.py exists and relaunches it within about a minute if it is missing. This survives crashes, reboots and requires no administrator rights.

## Limitations

The Screen tab is view only, there is no remote mouse or keyboard control, which would need full remote desktop software and administrator rights. The monitored drive letters are fixed in MONITOR_DRIVES and must be edited for different drives. The dashboard monitors one PC only. GPU stats require an NVIDIA GPU with nvidia-smi available.

## Rollback

To restore the original dashboard design, stop the server, copy SystemWeb_v1.py over SystemWeb.py and start it again. The watchdog will pick up whichever file is in place.

## Troubleshooting

If the page will not load, check that pythonw is running and that port 5072 answers with curl http://127.0.0.1:5072/api. If charts look wrong after a restart they refill within two minutes, or sooner if SystemWeb_history.json exists. Client side errors are recorded in monitor_debug.log. The full version history is in git, use git log to see every change and git checkout to restore an earlier state.

## Version

The current version is **V3.000 — Aurora Glass Edition**: animated aurora backdrop, glassmorphism cards, gradient gauge rings on the Home overlay, glow-stroke charts with faded ends, staggered tab entrance animations and a floating pill navigation bar. All V2.209 features (per-core graph, centered layout, edge-fade charts, Home hardware overlay) are carried forward.

The previous **V2.209** is preserved two ways for rollback: the file copy `SystemWeb_v2.py` in this folder, and the git history. To roll back: stop the server, copy `SystemWeb_v2.py` over `SystemWeb.py`, start again — the watchdog picks up whichever file is in place.

Recent milestones: V3.000 aurora glass rewrite · V2.209.x home hardware overlay, per-core graph with % scale, centered layouts, graph edge fades · V2.209 storage activity charts, dual monitor screen capture, chart history persistence.
