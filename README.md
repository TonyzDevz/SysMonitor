# SysMonitor

A lightweight web based system monitor for Windows. It serves a mobile friendly dashboard that shows live CPU, RAM, GPU, storage activity, Wi Fi and screen monitoring. The entire application is a single Python file with the dashboard HTML and JavaScript embedded inside it.

## Features

The CPU tab shows total usage, clock speed, core count and a per core chart. The RAM tab shows memory usage with a live chart. The GPU tab shows utilization, VRAM usage and temperature for NVIDIA cards via nvidia smi. The Storage tab charts live read and write throughput in MB per second for drives C, E and F, so you can see data flowing in and out of each drive instead of just capacity. The WiFi tab shows the connected network, signal strength, link details and live download and upload throughput. The Screen tab shows periodic screenshots of every monitor so you can see what is happening on the PC desktop from your phone.

All charts keep sixty samples of history and scale their axes automatically. Chart history is saved to disk every ten seconds and reloaded at startup, so graphs are instantly full even after a crash or reboot.

## Technology

The backend uses Python 3.12 with psutil for system metrics, mss for screen capture and Pillow for image compression. The web server is built on the standard library http.server module with no framework. The frontend is hand written HTML, CSS and JavaScript using the Canvas 2D API for all charts, with no chart libraries and no build step. A VBScript watchdog keeps the server alive and a Startup folder shortcut launches it at login, all without administrator rights.

## Files

SystemWeb.py is the whole application: server, dashboard and screen capture. SystemWeb_v1.py is a backup of the original design in case a rollback is ever needed. SystemWeb_watch.vbs is the watchdog script that relaunches the server if it ever exits. SystemWeb_history.json stores chart history between restarts and is generated at runtime. monitor_debug.log collects client side errors reported by the dashboard and is also generated at runtime. The tests folder holds stress test scripts for the CPU, RAM, GPU, disk and network, plus a screen capture performance measurement and a drive mapping helper.

## Running

Start the server in the foreground with:

    python SystemWeb.py

Start it hidden in the background with:

    Start-Process pythonw -ArgumentList 'E:\_Projects\SySmonitor\SystemWeb.py' -WindowStyle Hidden

Start it with the watchdog for full production behavior with:

    wscript.exe SystemWeb_watch.vbs

The server listens on port 5072. Locally the dashboard is at http://127.0.0.1:5072. If the port is already in use an instance is already running, check with Get Process pythonw.

## Auto start and resilience

At every login the Startup folder shortcut launches the watchdog. The watchdog checks every sixty seconds whether a pythonw process running SystemWeb.py exists and relaunches it within about a minute if it is missing. This survives crashes, reboots and requires no administrator rights.

## Version

The current version is V2.209. Recent milestones include the storage activity charts, dual monitor screen capture, chart history persistence, chart axis label spacing fixes and the relocation of all project files into E:\_Projects\SySmonitor with a git repository initialized.
