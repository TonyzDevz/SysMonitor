"""
System Monitor - Web version
Serves a mobile-friendly dashboard so phones on the same Wi-Fi can view it.
Usage:  python SystemWeb.py    ->  http://<PC-IP>:5072
API:    http://<PC-IP>:5072/api  (JSON snapshot + history)
"""
import io
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mss
import psutil
from PIL import Image

PORT = 5072
UPDATE_INTERVAL = 2.0
HISTORY = 60
MONITOR_DRIVES = ["C:\\", "E:\\", "F:\\"]

_lock = threading.Lock()
_state = {"snap": None, "history": {}}
_net_prev = None  # (timestamp, bytes_recv, bytes_sent) for speed calculation
_history = {
    "cpu": deque(maxlen=HISTORY),
    "ram": deque(maxlen=HISTORY),
    "gpu": deque(maxlen=HISTORY),
    "vram": deque(maxlen=HISTORY),
    "net_down": deque(maxlen=HISTORY),
    "net_up": deque(maxlen=HISTORY),
    **{d: deque(maxlen=HISTORY) for d in MONITOR_DRIVES},
    **{f"{d[0]}_read": deque(maxlen=HISTORY) for d in MONITOR_DRIVES},
    **{f"{d[0]}_write": deque(maxlen=HISTORY) for d in MONITOR_DRIVES},
}

_io_prev = None   # (timestamp, per-disk counters) for per-drive read/write speed
_drive_map = None  # "C:\" -> "PhysicalDrive1" etc., cached at first use


def get_drive_map():
    """Map drive letters to psutil physical-drive keys via Get-Partition."""
    global _drive_map
    if _drive_map is not None:
        return _drive_map
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
             'Get-Partition | Where-Object { $_.DriveLetter } | '
             'ForEach-Object { "$($_.DriveLetter),$($_.DiskNumber)" }'],
            timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
            stderr=subprocess.DEVNULL)
        _drive_map = {}
        for line in out.decode().splitlines():
            letter, num = line.strip().split(",")
            _drive_map[letter + ":\\"] = "PhysicalDrive" + num
    except Exception:
        _drive_map = {}
    return _drive_map


_HERE = os.path.dirname(os.path.abspath(__file__))
_HISTORY_FILE = os.path.join(_HERE, "SystemWeb_history.json")


def save_history():
    """Write chart history to disk so it survives restarts."""
    try:
        with open(_HISTORY_FILE, "w") as f:
            json.dump({k: list(v) for k, v in _history.items()}, f)
    except OSError:
        pass


def load_history():
    """Restore chart history from disk at startup (charts fill instantly)."""
    try:
        with open(_HISTORY_FILE) as f:
            saved = json.load(f)
        for k, v in saved.items():
            if k in _history and isinstance(v, list):
                _history[k].extend(v[-HISTORY:])
    except (OSError, ValueError):
        pass


def get_wifi_stats():
    """Read connected Wi-Fi details via netsh (SSID, signal, rates, channel)."""
    try:
        out = subprocess.check_output(
            ["netsh", "wlan", "show", "interfaces"],
            timeout=6, creationflags=subprocess.CREATE_NO_WINDOW,
            stderr=subprocess.DEVNULL)
        text = out.decode("utf-8", errors="replace")
        for block in re.split(r"\r?\n\s*\r?\n", text):
            state = re.search(r"State\s*:\s*(\w+)", block)
            if not state or state.group(1).lower() != "connected":
                continue
            def grab(pattern, default=None):
                m = re.search(pattern, block)
                return m.group(1).strip() if m else default
            return {
                "ssid": grab(r"SSID\s*:\s*(.+)"),
                "signal": grab(r"Signal[^:]*:\s*(\d+)"),
                "rssi": grab(r"Rssi\s*:\s*(-?\d+)"),
                "rx_mbps": grab(r"Receive rate[^:]*:\s*([\d.]+)"),
                "tx_mbps": grab(r"Transmit rate[^:]*:\s*([\d.]+)"),
                "channel": grab(r"Channel\s*:\s*(\d+)"),
                "band": grab(r"Band\s*:\s*(.+)", "?"),
                "radio": grab(r"Radio type[^:]*:\s*(.+)", "?"),
                "adapter": grab(r"Description\s*:\s*(.+)"),
            }
    except Exception:
        return None
    return None


def fmt_bytes(n):
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    return f"{n / (1 << 10):.1f} KB"


def get_gpu_stats():
    try:
        out = subprocess.check_output(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            timeout=4, creationflags=subprocess.CREATE_NO_WINDOW)
        line = out.decode("utf-8").strip().splitlines()[0]
        util, used, total, temp = [float(x.strip()) for x in line.split(",")]
        return {"util": util, "vram_used_mb": used, "vram_total_mb": total,
                "temp": temp}
    except Exception:
        return None


def sample():
    global _net_prev, _io_prev
    per_core = psutil.cpu_percent(interval=None, percpu=True)
    cpu_pct = sum(per_core) / len(per_core)
    freq = psutil.cpu_freq().current if psutil.cpu_freq() else 0.0
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()

    snap = {
        "time": time.strftime("%H:%M:%S"),
        "cpu": {"pct": cpu_pct, "per_core": per_core,
                "freq_ghz": round(freq / 1000, 2),
                "cores": psutil.cpu_count()},
        "ram": {"used": mem.used, "total": mem.total, "avail": mem.available,
                "pct": mem.percent},
        "swap": {"used": swap.used, "total": swap.total, "pct": swap.percent},
        "gpu": get_gpu_stats(),
        "disks": {},
    }
    for drive in MONITOR_DRIVES:
        try:
            u = psutil.disk_usage(drive)
            snap["disks"][drive] = {
                "used": u.used, "free": u.free, "total": u.total,
                "pct": u.percent}
        except OSError:
            snap["disks"][drive] = None

    # per-drive read/write throughput (MB/s) from physical disk counters
    dio = psutil.disk_io_counters(perdisk=True)
    now_t = time.time()
    dmap = get_drive_map()
    if _io_prev:
        dt = max(now_t - _io_prev[0], 0.001)
        snap["io"] = {}
        for drive in MONITOR_DRIVES:
            key = dmap.get(drive)
            if key and key in dio and key in _io_prev[1]:
                cur, prev = dio[key], _io_prev[1][key]
                snap["io"][drive] = {
                    "read_mbps": max((cur.read_bytes - prev.read_bytes) * 8 / dt / 1e6, 0),
                    "write_mbps": max((cur.write_bytes - prev.write_bytes) * 8 / dt / 1e6, 0),
                }
            else:
                snap["io"][drive] = None
    else:
        snap["io"] = None
    _io_prev = (now_t, dio)

    snap["wifi"] = get_wifi_stats()

    # live network throughput (Mbps) from byte counters between samples
    io = psutil.net_io_counters()
    now = time.time()
    if _net_prev:
        dt = max(now - _net_prev[0], 0.001)
        snap["net"] = {
            "down_mbps": max((io.bytes_recv - _net_prev[1]) * 8 / dt / 1e6, 0),
            "up_mbps": max((io.bytes_sent - _net_prev[2]) * 8 / dt / 1e6, 0),
        }
    else:
        snap["net"] = None
    _net_prev = (now, io.bytes_recv, io.bytes_sent)

    # history
    _history["cpu"].append(cpu_pct)
    _history["ram"].append(mem.percent)
    if snap["gpu"]:
        _history["gpu"].append(snap["gpu"]["util"])
        _history["vram"].append(
            snap["gpu"]["vram_used_mb"] / snap["gpu"]["vram_total_mb"] * 100)
    else:
        _history["gpu"].append(0)
        _history["vram"].append(0)
    for d in MONITOR_DRIVES:
        _history[d].append(snap["disks"][d]["pct"] if snap["disks"][d] else 0)
        io_d = (snap.get("io") or {}).get(d)
        _history[d[0] + "_read"].append(io_d["read_mbps"] if io_d else 0)
        _history[d[0] + "_write"].append(io_d["write_mbps"] if io_d else 0)
    n = snap["net"]
    _history["net_down"].append(n["down_mbps"] if n else 0)
    _history["net_up"].append(n["up_mbps"] if n else 0)

    with _lock:
        _state["snap"] = snap
        _state["history"] = {k: list(v) for k, v in _history.items()}


def sampler_loop():
    psutil.cpu_percent(interval=1)  # prime
    ticks = 0
    while True:
        try:
            sample()
            ticks += 1
            if ticks % 5 == 0:      # persist history every ~10s
                save_history()
        except Exception:
            pass
        time.sleep(UPDATE_INTERVAL)


_screen_lock = threading.Lock()
_screen_state = {}       # monitor number (1-based) -> {jpeg, time, w, h}
SCREEN_INTERVAL = 4.0     # seconds between screen grabs
SCREEN_MAX_WIDTH = 1280   # downscale so it looks good on a phone


_screen_err_last = {}  # monitor idx -> last error-log timestamp


def _screen_err(idx, exc):
    """Log a screen-capture failure, throttled to once a minute per monitor."""
    now = time.time()
    if now - _screen_err_last.get(idx, 0) < 60:
        return
    _screen_err_last[idx] = now
    try:
        log = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "screen_errors.log")
        with open(log, "a", encoding="utf-8") as f:
            f.write("%s monitor %s: %s: %s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), idx,
                       type(exc).__name__, exc))
    except Exception:
        pass


def screen_loop():
    """Capture every monitor periodically and cache a JPEG each."""
    time.sleep(4)  # let the desktop settle after login
    sct = mss.MSS()
    while True:
        # mss caches the monitor list on first access, so a monitor that
        # appears late after boot (slow display init) would never be seen.
        # Recreate the instance each pass to re-enumerate; close() first so
        # the desktop DC / DIB are released (no handle leak).
        try:
            sct.close()
        except Exception:
            pass
        try:
            sct = mss.MSS()
        except Exception as exc:
            _screen_err(0, exc)
            time.sleep(SCREEN_INTERVAL)
            continue
        for idx, mon in enumerate(sct.monitors[1:], start=1):
            try:
                shot = sct.grab(mon)
                img = Image.frombytes("RGB", shot.size, shot.rgb)
                if img.width > SCREEN_MAX_WIDTH:
                    img = img.resize((SCREEN_MAX_WIDTH,
                                      img.height * SCREEN_MAX_WIDTH // img.width),
                                     Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=70)
                with _screen_lock:
                    _screen_state[idx] = {
                        "jpeg": buf.getvalue(),
                        "time": time.time(),
                        "w": img.width, "h": img.height}
            except Exception as exc:
                _screen_err(idx, exc)
        time.sleep(SCREEN_INTERVAL)


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Rubik+Bubbles&display=swap" rel="stylesheet">
<title>SysMonitor V3</title>
<style>
  :root{
    --bg:#07070d; --panel:rgba(255,255,255,.045); --line:rgba(255,255,255,.09);
    --fg:#eef0f8; --muted:#8b90a8; --c1:#22d3ee; --c2:#a78bfa; --c3:#f472b6;
    --good:#34d399; --warn:#fbbf24; --crit:#fb7185;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  html{scroll-behavior:smooth}
  body{background:var(--bg);color:var(--fg);min-height:100vh;overflow-x:hidden;
    font-family:-apple-system,"Segoe UI",Roboto,sans-serif;}
  /* ---- aurora backdrop ---- */
  .aurora{position:fixed;inset:0;z-index:-1;overflow:hidden;pointer-events:none}
  .aurora i{position:absolute;border-radius:50%;filter:blur(90px);opacity:.5;mix-blend-mode:screen}
  .aurora i:nth-child(1){width:52vw;height:52vw;left:-12vw;top:-18vw;
    background:radial-gradient(circle,#0e7490,transparent 65%);animation:drift1 26s ease-in-out infinite alternate}
  .aurora i:nth-child(2){width:46vw;height:46vw;right:-14vw;top:6vw;
    background:radial-gradient(circle,#6d28d9,transparent 65%);animation:drift2 32s ease-in-out infinite alternate}
  .aurora i:nth-child(3){width:44vw;height:44vw;left:24vw;bottom:-22vw;
    background:radial-gradient(circle,#9d174d,transparent 65%);animation:drift3 38s ease-in-out infinite alternate}
  @keyframes drift1{to{transform:translate(9vw,7vw) scale(1.15)}}
  @keyframes drift2{to{transform:translate(-8vw,10vw) scale(.9)}}
  @keyframes drift3{to{transform:translate(6vw,-9vw) scale(1.1)}}

  .shell{max-width:1180px;margin:0 auto;padding:20px 18px 40px}
  header{display:flex;align-items:center;gap:12px;padding:6px 2px 14px}
  .brand{font-size:1.35rem;font-weight:900;letter-spacing:.06em;
    background:linear-gradient(90deg,var(--c1),var(--c2),var(--c3));
    -webkit-background-clip:text;background-clip:text;color:transparent}
  .ver{font-size:.62rem;font-weight:800;letter-spacing:.18em;color:#0b0b12;
    background:linear-gradient(90deg,var(--c1),var(--c2));border-radius:999px;padding:4px 10px}
  header .spacer{margin-left:auto}
  .pill{display:flex;align-items:center;gap:7px;font-size:.74rem;color:var(--muted);
    background:var(--panel);border:1px solid var(--line);border-radius:999px;padding:6px 12px;
    backdrop-filter:blur(10px)}
  .dot{width:7px;height:7px;border-radius:50%;background:var(--good);
    box-shadow:0 0 8px var(--good);animation:pulse 2s infinite}
  @keyframes pulse{50%{opacity:.45}}

  nav{position:sticky;top:10px;z-index:9;display:flex;gap:6px;flex-wrap:wrap;
    background:rgba(10,10,18,.55);border:1px solid var(--line);border-radius:16px;
    padding:7px;backdrop-filter:blur(14px);box-shadow:0 10px 30px rgba(0,0,0,.45)}
  nav button{flex:1;min-width:86px;padding:10px 6px;border:1px solid transparent;border-radius:11px;
    background:transparent;color:var(--muted);font-size:.86rem;font-weight:700;cursor:pointer;
    transition:all .25s}
  nav button:hover{color:var(--fg);background:rgba(255,255,255,.05)}
  nav button.active{color:#0b0b12;background:linear-gradient(120deg,var(--c1),var(--c2));
    box-shadow:0 6px 18px rgba(34,211,238,.35)}

  .tab{display:none;padding:18px 2px}
  .tab.active{display:block;animation:rise .45s cubic-bezier(.2,.7,.2,1) both}
  @keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
  .tab.active > *{animation:rise .5s cubic-bezier(.2,.7,.2,1) both}
  .tab.active > *:nth-child(2){animation-delay:.06s}
  .tab.active > *:nth-child(3){animation-delay:.12s}
  .tab.active > *:nth-child(4){animation-delay:.18s}

  .cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:14px}
  .card{flex:1;min-width:170px;position:relative;background:var(--panel);border:1px solid var(--line);
    border-radius:16px;padding:15px 17px;backdrop-filter:blur(12px);
    box-shadow:0 8px 24px rgba(0,0,0,.35);transition:transform .25s,box-shadow .25s,border-color .25s}
  .card:hover{transform:translateY(-3px);border-color:rgba(34,211,238,.45);
    box-shadow:0 14px 34px rgba(0,0,0,.5),0 0 0 1px rgba(34,211,238,.2)}
  .card h3{font-size:.64rem;font-weight:800;letter-spacing:.2em;color:var(--c1);
    text-transform:uppercase;margin-bottom:8px}
  .card .val{font-size:2.1rem;font-weight:900;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
  .card .sub{font-size:.76rem;color:var(--muted);margin-top:5px;white-space:pre-line;line-height:1.55}
  .bar{height:7px;border-radius:4px;background:rgba(255,255,255,.08);overflow:hidden;margin-top:10px}
  .bar i{display:block;height:100%;width:0;border-radius:4px;
    background:linear-gradient(90deg,var(--c1),var(--c2),var(--c3));transition:width .6s cubic-bezier(.2,.7,.2,1)}
  canvas.chart{width:100%;height:160px;display:block;margin-bottom:14px;border-radius:16px;
    background:var(--panel);border:1px solid var(--line);backdrop-filter:blur(12px);
    box-shadow:0 8px 24px rgba(0,0,0,.35)}
  h2.section{font-size:.66rem;font-weight:800;letter-spacing:.22em;color:var(--muted);
    text-transform:uppercase;margin:14px 4px 10px}

  /* ---- home gauges ---- */
  .stage{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
  .gauge-card{display:flex;flex-direction:column;align-items:center;text-align:center;gap:4px;
    background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:20px 14px;
    backdrop-filter:blur(12px);box-shadow:0 10px 30px rgba(0,0,0,.4);
    transition:transform .25s,border-color .25s}
  .gauge-card:hover{transform:translateY(-3px);border-color:rgba(167,139,250,.5)}
  .gauge-card canvas{width:112px;height:112px}
  .gauge-card .gname{font-size:.95rem;font-weight:800;margin-top:6px}
  .gauge-card .gsub{font-size:.72rem;color:var(--muted);line-height:1.5;white-space:pre-line}
  .wide{grid-column:1 / -1}
  @media (max-width:820px){.stage{grid-template-columns:1fr}}

  .screen-card img{width:100%;border-radius:12px;display:block;cursor:zoom-in}
  footer{margin-top:26px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;
    font-size:.66rem;letter-spacing:.14em;color:var(--muted)}
  /* ---- day theme (night is the default palette above) ---- */
  html[data-theme="day"]{
    --bg:#e8eef7; --panel:rgba(255,255,255,.62); --line:rgba(23,32,58,.14);
    --fg:#161d2e; --muted:#5a6478;
  }
  html[data-theme="day"] .aurora i{mix-blend-mode:multiply;opacity:.22}
  html[data-theme="day"] nav{background:rgba(255,255,255,.65)}
  html[data-theme="day"] nav button{color:#5a6478}
  html[data-theme="day"] nav button:hover{color:#161d2e;background:rgba(20,30,60,.06)}
  #themeBtn{cursor:pointer;font-weight:700;color:var(--fg)}
  #themeBtn:hover{border-color:rgba(34,211,238,.5)}
  /* ---- customization menu ---- */
  #menu{position:fixed;right:18px;top:64px;z-index:30;width:252px;display:none;
    background:rgba(12,12,20,.85);border:1px solid var(--line);border-radius:16px;padding:14px;
    backdrop-filter:blur(16px);box-shadow:0 18px 50px rgba(0,0,0,.55)}
  html[data-theme="day"] #menu{background:rgba(255,255,255,.9)}
  #menu.open{display:block;animation:rise .3s both}
  #menu h4{font-size:.62rem;letter-spacing:.22em;color:var(--c1);margin:4px 0 8px;font-weight:800}
  #menu h4+a{margin-top:14px}
  #menu h4:nth-of-type(2){margin-top:16px}
  .swatches{display:grid;grid-template-columns:1fr 1fr;gap:8px}
  .swatch{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:10px;cursor:pointer;
    border:1px solid var(--line);background:rgba(128,128,148,.08);color:var(--fg);
    font-size:.72rem;font-weight:700;font-family:inherit}
  .swatch i{width:16px;height:16px;border-radius:50%;flex:none;border:1px solid rgba(128,128,148,.35)}
  .swatch.sel{border-color:var(--c1);box-shadow:0 0 0 1px var(--c1)}
  .dots{display:flex;gap:10px}
  .dotbtn{width:26px;height:26px;border-radius:50%;cursor:pointer;border:2px solid transparent;
    box-shadow:0 2px 8px rgba(0,0,0,.35)}
  .dotbtn.sel{border-color:#fff}
  /* ---- liquid chrome theme (mirror-polished, violet-lit, per reference art) ---- */
  html[data-theme="chrome"]{--fg:#f2eefc;--muted:#a79bc4;--line:rgba(196,181,253,.30);
    --panel:rgba(18,12,30,.60)}
  html[data-theme="chrome"] body{background:
    radial-gradient(900px 500px at 50% 110%, rgba(124,58,237,.45), transparent 62%),
    radial-gradient(720px 430px at 84% -10%, rgba(76,29,149,.32), transparent 60%),
    #050308 fixed}
  html[data-theme="chrome"] .aurora i{opacity:.5;mix-blend-mode:screen;filter:blur(80px)}
  html[data-theme="chrome"] #menu{background:rgba(16,10,26,.92)}
  html[data-theme="chrome"] .card,html[data-theme="chrome"] .gauge-card{position:relative;overflow:hidden;
    background:
      linear-gradient(160deg, rgba(255,255,255,.30) 0%, rgba(255,255,255,.05) 18%,
        rgba(10,6,18,.72) 42%, rgba(40,26,68,.55) 62%, rgba(255,255,255,.16) 88%,
        rgba(255,255,255,.04) 100%),
      linear-gradient(180deg,#17102a,#0b0714);
    border-color:rgba(196,181,253,.45);
    box-shadow:0 14px 40px rgba(0,0,0,.65), inset 0 1px 0 rgba(255,255,255,.5),
      inset 0 -1px 0 rgba(124,58,237,.35)}
  html[data-theme="chrome"] .card::after,html[data-theme="chrome"] .gauge-card::after{
    content:"";position:absolute;inset:0;pointer-events:none;border-radius:inherit;
    background:linear-gradient(115deg,transparent 38%,rgba(255,255,255,.75) 46%,
      rgba(196,181,253,.35) 50%,rgba(255,255,255,.65) 54%,transparent 62%);
    background-size:300% 100%;animation:sheen 6.5s linear infinite}
  @keyframes sheen{from{background-position:150% 0}to{background-position:-150% 0}}
  html[data-theme="chrome"] .brand,html[data-theme="chrome"] .card .val,
  html[data-theme="chrome"] .gauge-card .gname{
    font-family:"Rubik Bubbles","Arial Rounded MT Bold",ui-rounded,sans-serif;
    letter-spacing:.03em}
  html[data-theme="chrome"] .brand{
    background:linear-gradient(180deg,#ffffff 0%,#eef2f6 16%,#98a2ad 32%,#20262f 46%,
      #b6c0ca 55%,#eef2f6 66%,#d08c4e 84%,#8a5a30 100%);
    -webkit-background-clip:text;background-clip:text;
    filter:drop-shadow(0 3px 10px rgba(0,0,0,.8)) drop-shadow(0 0 14px rgba(196,181,253,.35))}
  html[data-theme="chrome"] .card .val{
    background:linear-gradient(180deg,#ffffff 0%,#e8edf2 22%,#8d97a3 40%,#242a35 52%,
      #b6c0ca 60%,#eef2f6 70%,#c98d5a 88%);
    -webkit-background-clip:text;background-clip:text;color:transparent;
    filter:drop-shadow(0 2px 6px rgba(0,0,0,.75))}
  html[data-theme="chrome"] .gauge-card .gname{color:#f2ede4;
    text-shadow:0 2px 8px rgba(0,0,0,.8)}
  html[data-theme="chrome"] nav{background:linear-gradient(180deg,rgba(32,22,52,.88),rgba(12,8,20,.92));
    border-color:rgba(196,181,253,.35)}
  html[data-theme="chrome"] nav button{color:#bfb3dd}
  html[data-theme="chrome"] nav button:hover{color:#fff;background:rgba(196,181,253,.10)}
  /* ---- basalt theme (volcanic obsidian) ---- */
  html[data-theme="basalt"]{--bg:#0c0c10;--panel:rgba(255,255,255,.035);
    --line:rgba(255,122,69,.16);--fg:#f3ede7;--muted:#9a8f86}
  html[data-theme="basalt"] .aurora i:nth-child(1){background:radial-gradient(circle,#7c2d12,transparent 65%)}
  html[data-theme="basalt"] .aurora i:nth-child(2){background:radial-gradient(circle,#4c1d95,transparent 65%)}
  html[data-theme="basalt"] .aurora i:nth-child(3){background:radial-gradient(circle,#7f1d1d,transparent 65%)}
</style>
</head>
<body>
<div class="aurora"><i></i><i></i><i></i></div>
<div class="shell">
  <header>
    <span class="brand">SYSMONITOR</span>
    <span class="ver">V3.000</span>
    <span class="spacer"></span>
    <button class="pill" id="themeBtn">🎨 Customize</button>
    <span class="pill"><span class="dot"></span><span id="clock">connecting…</span></span>
    <div id="menu">
      <h4>THEME</h4>
      <div class="swatches" id="themeSwatches"></div>
      <h4>ACCENT</h4>
      <div class="dots" id="accentDots"></div>
    </div>
  </header>

  <nav>
    <button class="active" data-tab="home">🏠 Home</button>
    <button data-tab="cpu">💻 CPU</button>
    <button data-tab="ram">🧠 RAM</button>
    <button data-tab="gpu">🎮 GPU</button>
    <button data-tab="disk">💾 Storage</button>
    <button data-tab="wifi">📶 WiFi</button>
    <button data-tab="screen">🖥 Screen</button>
  </nav>

  <div class="tab active" id="tab-home">
    <div class="stage">
      <div class="gauge-card">
        <canvas id="home-cpu-g"></canvas>
        <div class="gname">AMD Ryzen 9800 X3D</div>
        <div class="gsub" id="home-cpu-sub">sampling…</div>
      </div>
      <div class="gauge-card">
        <canvas id="home-ram-g"></canvas>
        <div class="gname">2 × 32 GB DDR5</div>
        <div class="gsub" id="home-ram-sub">sampling…</div>
      </div>
      <div class="gauge-card">
        <canvas id="home-gpu-g"></canvas>
        <div class="gname">G-Force RTX 5070 TI</div>
        <div class="gsub" id="home-gpu-sub">sampling…</div>
      </div>
      <div class="gauge-card wide">
        <div class="gname" style="color:var(--c1);letter-spacing:.2em;font-size:.66rem">AUTO-DETECTED</div>
        <div class="gsub" id="home-detect" style="text-align:left;width:100%">scanning hardware…</div>
      </div>
    </div>
  </div>

  <div class="tab" id="tab-cpu">
    <div class="cards">
      <div class="card"><h3>CPU Usage</h3><div class="val" id="cpu-val">--</div>
        <div class="sub" id="cpu-sub"></div><div class="bar"><i id="cpu-bar"></i></div></div>
      <div class="card"><h3>Speed</h3><div class="val" id="cpu-freq">--</div>
        <div class="sub" id="cpu-cores"></div></div>
    </div>
    <canvas class="chart" id="cpu-chart"></canvas>
    <h2 class="section">Per-core load</h2>
    <canvas class="chart" id="cores-chart" style="height:180px"></canvas>
  </div>

  <div class="tab" id="tab-ram">
    <div class="cards">
      <div class="card"><h3>Memory Used</h3><div class="val" id="ram-val">--</div>
        <div class="sub" id="ram-sub"></div><div class="bar"><i id="ram-bar"></i></div></div>
      <div class="card"><h3>Swap / Pagefile</h3><div class="val" id="swap-val">--</div>
        <div class="sub" id="swap-sub"></div></div>
    </div>
    <canvas class="chart" id="ram-chart"></canvas>
    <div class="cards"><div class="card" style="flex:2">
      <h3>Details</h3><div class="sub" id="ram-detail"></div></div></div>
  </div>

  <div class="tab" id="tab-gpu">
    <div class="cards">
      <div class="card"><h3>GPU Utilization</h3><div class="val" id="gpu-val">--</div>
        <div class="sub">G-Force RTX 5070 TI</div><div class="bar"><i id="gpu-bar"></i></div></div>
      <div class="card"><h3>VRAM</h3><div class="val" id="vram-val">--</div>
        <div class="sub" id="vram-sub"></div><div class="bar"><i id="vram-bar"></i></div></div>
      <div class="card"><h3>Temp</h3><div class="val" id="gpu-temp">--</div>
        <div class="sub">critical at 100 °C</div></div>
    </div>
    <canvas class="chart" id="gpu-chart"></canvas>
    <canvas class="chart" id="vram-chart"></canvas>
  </div>

  <div class="tab" id="tab-disk">
    <div class="cards"><div class="card" style="flex:2">
      <h3>All drives</h3><div class="sub" id="disk-summary-text" style="font-size:.95rem;color:var(--fg)">—</div>
    </div></div>
    <div class="cards">
      <div class="card"><h3>Drive C:</h3><div class="val" id="c-val">--</div>
        <div class="sub" id="c-sub"></div><div class="bar"><i id="c-bar"></i></div></div>
      <div class="card"><h3>Drive E:</h3><div class="val" id="e-val">--</div>
        <div class="sub" id="e-sub"></div><div class="bar"><i id="e-bar"></i></div></div>
      <div class="card"><h3>Drive F:</h3><div class="val" id="f-val">--</div>
        <div class="sub" id="f-sub"></div><div class="bar"><i id="f-bar"></i></div></div>
    </div>
    <canvas class="chart" id="c-chart"></canvas>
    <canvas class="chart" id="e-chart"></canvas>
    <canvas class="chart" id="f-chart"></canvas>
  </div>

  <div class="tab" id="tab-wifi">
    <div class="cards">
      <div class="card"><h3>Network</h3><div class="val" id="wifi-ssid" style="font-size:1.3rem">--</div>
        <div class="sub" id="wifi-net-sub"></div></div>
      <div class="card"><h3>Signal</h3><div class="val" id="wifi-signal">--</div>
        <div class="sub" id="wifi-signal-sub"></div><div class="bar"><i id="wifi-bar"></i></div></div>
    </div>
    <div class="cards">
      <div class="card"><h3>⬇ Download</h3><div class="val" id="net-down">--</div>
        <div class="sub">live throughput</div></div>
      <div class="card"><h3>⬆ Upload</h3><div class="val" id="net-up">--</div>
        <div class="sub">live throughput</div></div>
    </div>
    <canvas class="chart" id="net-down-chart"></canvas>
    <canvas class="chart" id="net-up-chart"></canvas>
    <div class="cards"><div class="card" style="flex:2">
      <h3>Details</h3><div class="sub" id="wifi-detail"></div></div></div>
  </div>

  <div class="tab" id="tab-screen">
    <div class="cards">
      <div class="card screen-card" style="flex:1;padding:10px">
        <h3>Monitor 1</h3>
        <img id="screen1-img" alt="screen 1">
        <div class="sub" id="screen1-sub" style="margin-top:8px">waiting for capture…</div>
        <div class="sub" id="screen1-time"></div>
      </div>
      <div class="card screen-card" style="flex:1;padding:10px">
        <h3>Monitor 2</h3>
        <img id="screen2-img" alt="screen 2">
        <div class="sub" id="screen2-sub" style="margin-top:8px">waiting for capture…</div>
        <div class="sub" id="screen2-time"></div>
      </div>
    </div>
  </div>

  <footer>
    <span>SYSMONITOR V3.000 · AURORA GLASS EDITION</span>
    <span>psutil + nvidia-smi · 2s POLL · TAILNET READY</span>
  </footer>
</div>

<script>
"use strict";
const $=id=>document.getElementById(id);
const colFor=p=>p>=90?'#fb7185':p>=70?'#fbbf24':'#34d399';
function fmtB(b){
  if(b>=1099511627776) return (b/1099511627776).toFixed(1)+' TB';
  if(b>=1073741824) return (b/1073741824).toFixed(1)+' GB';
  if(b>=1048576) return (b/1048576).toFixed(0)+' MB';
  return (b/1024).toFixed(0)+' KB';
}
function niceCeil(x){
  const steps=[1,2,5,10,20,50,100,200,500,1000,2000,5000,10000];
  for(const s of steps){ if(x<=s) return s; }
  return Math.ceil(x/10000)*10000;
}

/* ---- gauge ring ---- */
function drawGauge(id,pct,color){
  const cv=$(id); if(!cv) return;
  const dpr=window.devicePixelRatio||1, s=112;
  if(cv.width!==s*dpr){ cv.width=s*dpr; cv.height=s*dpr; }
  const ctx=cv.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,s,s);
  const cx=s/2, cy=s/2, r=45, a0=Math.PI*0.75, a1=Math.PI*2.25;
  ctx.lineCap='round'; ctx.lineWidth=9;
  ctx.strokeStyle=C.track;
  ctx.beginPath(); ctx.arc(cx,cy,r,a0,a1); ctx.stroke();
  const grad=ctx.createLinearGradient(0,0,s,s);
  grad.addColorStop(0,ACC.c1); grad.addColorStop(1,color);
  ctx.strokeStyle=grad; ctx.shadowColor=color; ctx.shadowBlur=12;
  ctx.beginPath();
  ctx.arc(cx,cy,r,a0,a0+(a1-a0)*Math.min(Math.max(pct,0),100)/100);
  ctx.stroke(); ctx.shadowBlur=0;
  ctx.fillStyle=C.fg; ctx.font='900 22px '+C.font;
  ctx.textAlign='center'; ctx.textBaseline='middle';
  ctx.fillText(Math.round(pct)+'%',cx,cy);
}

/* ---- line chart: glow stroke, gradient fill, faded ends ---- */
function chartBase(cv){
  const dpr=window.devicePixelRatio||1;
  const w=cv.clientWidth, h=cv.clientHeight;
  if(w<20||h<20) return null;
  cv.width=w*dpr; cv.height=h*dpr;
  const ctx=cv.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,w,h);
  return {ctx,w,h,dpr};
}
function gridAndFade(ctx,w,h,pad,padR,top,ch,fmtTick,ymax){
  ctx.strokeStyle=C.grid; ctx.lineWidth=1;
  ctx.fillStyle=C.muted; ctx.font='10px sans-serif'; ctx.textAlign='left';
  [0,.25,.5,.75,1].forEach(f=>{
    const y=top+ch*(1-f);
    ctx.beginPath(); ctx.moveTo(pad,y); ctx.lineTo(pad+w-pad-padR,y); ctx.stroke();
    ctx.fillText(fmtTick(ymax*f),2,y+3);
  });
}
function fadeMask(oc,w,h,x0,x1){
  oc.globalCompositeOperation='destination-in';
  const g=oc.createLinearGradient(x0,0,x1,0);
  g.addColorStop(0,'rgba(0,0,0,0)');
  g.addColorStop(0.07,'rgba(0,0,0,1)');
  g.addColorStop(0.93,'rgba(0,0,0,1)');
  g.addColorStop(1,'rgba(0,0,0,0)');
  oc.fillStyle=g; oc.fillRect(0,0,w,h);
}
function smoothPath(c,pts){
  c.beginPath(); c.moveTo(pts[0][0],pts[0][1]);
  for(let i=1;i<pts.length;i++){
    const mx=(pts[i-1][0]+pts[i][0])/2, my=(pts[i-1][1]+pts[i][1])/2;
    c.quadraticCurveTo(pts[i-1][0],pts[i-1][1],mx,my);
  }
  c.lineTo(pts[pts.length-1][0],pts[pts.length-1][1]);
}
function drawChart(id,data,color,label,auto){
  const cv=$(id); if(!cv) return;
  const B=chartBase(cv); if(!B) return;
  const {ctx,w,h,dpr}=B;
  const pad=36,padR=14,top=28,ch=h-top-14,cw=w-pad-padR;
  const ymax=auto?Math.max(niceCeil(Math.max(...data,0.0001)*1.1),1):100;
  const fmt=v=>auto?(v>=10?Math.round(v):v>=1?v.toFixed(1):v.toFixed(2)):v+'%';
  gridAndFade(ctx,w,h,pad,padR,top,ch,fmt,ymax);
  if(data.length<2){ ctx.fillStyle=C.muted; ctx.font='12px sans-serif';
    ctx.fillText('gathering data…',pad+8,top+ch/2); return; }
  const pts=data.map((v,i)=>[pad+cw*i/(data.length-1),
    top+ch*(1-Math.min(Math.max(v,0),ymax)/ymax)]);
  const off=document.createElement('canvas'); off.width=w*dpr; off.height=h*dpr;
  const oc=off.getContext('2d'); oc.setTransform(dpr,0,0,dpr,0,0);
  const grad=oc.createLinearGradient(0,top,0,top+ch+14);
  grad.addColorStop(0,color+'55'); grad.addColorStop(1,color+'00');
  smoothPath(oc,pts);
  oc.lineTo(pts[pts.length-1][0],top+ch+14); oc.lineTo(pts[0][0],top+ch+14);
  oc.closePath(); oc.fillStyle=grad; oc.fill();
  smoothPath(oc,pts);
  oc.strokeStyle=color; oc.lineWidth=2.5; oc.lineJoin='round';
  oc.shadowColor=color; oc.shadowBlur=12; oc.stroke(); oc.shadowBlur=0;
  const last=pts[pts.length-1];
  oc.beginPath(); oc.arc(last[0],last[1],4,0,Math.PI*2); oc.fillStyle=color; oc.fill();
  oc.beginPath(); oc.arc(last[0],last[1],9,0,Math.PI*2); oc.fillStyle=color+'33'; oc.fill();
  fadeMask(oc,w,h,pad,pad+cw);
  ctx.save(); ctx.setTransform(1,0,0,1,0,0); ctx.drawImage(off,0,0); ctx.restore();
  ctx.fillStyle=C.fg; ctx.font='bold 12px sans-serif'; ctx.textAlign='left';
  ctx.fillText(label,pad+4,14);
  const txt=data[data.length-1].toFixed(auto?1:0)+(auto?'':'%');
  ctx.font='bold 12px sans-serif';
  const tw=ctx.measureText(txt).width;
  ctx.fillStyle=C.badge;
  if(ctx.roundRect){ ctx.beginPath(); ctx.roundRect(pad+cw-tw-14,4,tw+14,20,10); ctx.fill(); }
  else ctx.fillRect(pad+cw-tw-14,4,tw+14,20);
  ctx.fillStyle=color; ctx.fillText(txt,pad+cw-tw-7,18);
}
function drawDualChart(id,rd,wr,label){
  const cv=$(id); if(!cv) return;
  const B=chartBase(cv); if(!B) return;
  const {ctx,w,h,dpr}=B;
  const pad=36,padR=14,top=28,ch=h-top-14,cw=w-pad-padR;
  const peak=Math.max(Math.max(...rd,0),Math.max(...wr,0));
  const ymax=Math.max(niceCeil(peak*1.1),0.01);
  const fmt=v=>v>=10?Math.round(v):v>=1?v.toFixed(1):v.toFixed(2);
  gridAndFade(ctx,w,h,pad,padR,top,ch,fmt,ymax);
  if(rd.length<2&&wr.length<2){ ctx.fillStyle=C.muted; ctx.font='12px sans-serif';
    ctx.fillText('gathering data…',pad+8,top+ch/2); return; }
  function trace(data,color){
    if(data.length<2) return;
    const pts=data.map((v,i)=>[pad+cw*i/Math.max(data.length-1,1),
      top+ch*(1-Math.min(Math.max(v,0),ymax)/ymax)]);
    const off=document.createElement('canvas'); off.width=w*dpr; off.height=h*dpr;
    const oc=off.getContext('2d'); oc.setTransform(dpr,0,0,dpr,0,0);
    const grad=oc.createLinearGradient(0,top,0,top+ch+14);
    grad.addColorStop(0,color+'44'); grad.addColorStop(1,color+'00');
    smoothPath(oc,pts);
    oc.lineTo(pts[pts.length-1][0],top+ch+14); oc.lineTo(pts[0][0],top+ch+14);
    oc.closePath(); oc.fillStyle=grad; oc.fill();
    smoothPath(oc,pts);
    oc.strokeStyle=color; oc.lineWidth=2.5; oc.lineJoin='round';
    oc.shadowColor=color; oc.shadowBlur=10; oc.stroke(); oc.shadowBlur=0;
    fadeMask(oc,w,h,pad,pad+cw);
    ctx.save(); ctx.setTransform(1,0,0,1,0,0); ctx.drawImage(off,0,0); ctx.restore();
  }
  trace(rd,'#34d399'); trace(wr,'#a78bfa');
  ctx.fillStyle=C.fg; ctx.font='bold 12px sans-serif'; ctx.textAlign='left';
  ctx.fillText(label,pad+4,14);
  ctx.fillStyle='#34d399'; ctx.fillText('↓'+(rd[rd.length-1]||0).toFixed(1),pad+cw-92,17);
  ctx.fillStyle='#a78bfa'; ctx.fillText('↑'+(wr[wr.length-1]||0).toFixed(1),pad+cw-44,17);
}
function drawCoresChart(vals){
  const cv=$('cores-chart'); if(!cv) return;
  const B=chartBase(cv); if(!B) return;
  const {ctx,w,h,dpr}=B;
  const padL=34,padR=8,top=24,bot=16,ch=h-top-bot,cw=w-padL-padR;
  ctx.fillStyle=C.muted; ctx.font='bold 10px sans-serif'; ctx.textAlign='left';
  ctx.fillText('PER-CORE LOAD %',padL,14);
  ctx.font='10px sans-serif'; ctx.textAlign='right';
  [100,75,50,25,0].forEach(v=>{
    const y=top+ch*(1-v/100);
    ctx.strokeStyle=C.grid;
    ctx.beginPath(); ctx.moveTo(padL,y); ctx.lineTo(padL+cw,y); ctx.stroke();
    ctx.fillStyle=C.muted; ctx.fillText(String(v),padL-6,y+3);
  });
  const n=vals.length||1, bw=cw/n;
  const off=document.createElement('canvas'); off.width=w*dpr; off.height=h*dpr;
  const oc=off.getContext('2d'); oc.setTransform(dpr,0,0,dpr,0,0); oc.textAlign='center';
  vals.forEach((v,i)=>{
    const bwid=Math.max(3,bw*0.62), x=padL+i*bw+(bw-bwid)/2;
    const bh=ch*Math.min(Math.max(v,0),100)/100, y=top+ch-bh;
    const grad=oc.createLinearGradient(0,y,0,top+ch);
    grad.addColorStop(0,colFor(v)); grad.addColorStop(1,colFor(v)+'22');
    oc.fillStyle=grad; oc.fillRect(x,y,bwid,Math.max(bh,1));
    oc.fillStyle=C.muted; oc.font='9px sans-serif';
    oc.fillText(String(i),x+bwid/2,top+ch+11);
  });
  fadeMask(oc,w,h,padL,padL+cw);
  ctx.save(); ctx.setTransform(1,0,0,1,0,0); ctx.drawImage(off,0,0); ctx.restore();
}

/* ---- customization menu: themes + accents ---- */
const C={grid:'rgba(255,255,255,.06)',muted:'#8b90a8',fg:'#eef0f8',
         badge:'rgba(10,10,18,.85)',track:'rgba(255,255,255,.08)',font:'sans-serif'};
const THEMES=[
  ['night','Night','linear-gradient(135deg,#07070d,#22d3ee)'],
  ['day','Day','linear-gradient(135deg,#e8eef7,#a5b4fc)'],
  ['chrome','Liquid Chrome','linear-gradient(135deg,#0b0714,#c4b5fd 45%,#4c1d95 62%,#e9e4f7)'],
  ['basalt','Basalt','linear-gradient(135deg,#0c0c10,#7c2d12 60%,#ff7a45)'],
];
const ACCENTS=[
  ['aurora',['#22d3ee','#a78bfa','#f472b6']],
  ['violet',['#8b5cf6','#d946ef','#f472b6']],
  ['ember',['#ff7a45','#fbbf24','#fb7185']],
  ['mint',['#34d399','#22d3ee','#a3e635']],
];
let ACC={c1:ACCENTS[0][1][0],c2:ACCENTS[0][1][1],c3:ACCENTS[0][1][2]};
let mode='night', accent='aurora';
try{
  mode=localStorage.getItem('sysmon-theme')||'night';
  accent=localStorage.getItem('sysmon-accent')||'aurora';
}catch(e){}
function themePalette(m){
  const day=m==='day', chrome=m==='chrome';
  C.grid = chrome?'rgba(196,181,253,.18)': day?'rgba(20,30,60,.10)':'rgba(255,255,255,.06)';
  C.muted= chrome?'#a79bc4': day?'#5a6478':'#8b90a8';
  C.fg   = chrome?'#f2eefc': day?'#161d2e':'#eef0f8';
  C.badge= chrome?'rgba(12,8,20,.88)': day?'rgba(255,255,255,.9)':'rgba(10,10,18,.85)';
  C.track= chrome?'rgba(196,181,253,.22)': day?'rgba(20,30,60,.10)':'rgba(255,255,255,.08)';
  C.font = chrome?'"Rubik Bubbles",sans-serif':'sans-serif';
}
function applyAll(redraw){
  document.documentElement.dataset.theme=mode;
  const a=ACCENTS.find(x=>x[0]===accent)||ACCENTS[0];
  ACC={c1:a[1][0],c2:a[1][1],c3:a[1][2]};
  const st=document.documentElement.style;
  st.setProperty('--c1',ACC.c1); st.setProperty('--c2',ACC.c2); st.setProperty('--c3',ACC.c3);
  themePalette(mode);
  try{
    localStorage.setItem('sysmon-theme',mode);
    localStorage.setItem('sysmon-accent',accent);
  }catch(e){}
  document.querySelectorAll('#themeSwatches .swatch').forEach(el=>el.classList.toggle('sel',el.dataset.k===mode));
  document.querySelectorAll('#accentDots .dotbtn').forEach(el=>el.classList.toggle('sel',el.dataset.k===accent));
  if(redraw) refresh();
}
const swWrap=$('themeSwatches');
THEMES.forEach(t=>{
  const b=document.createElement('button');
  b.className='swatch'; b.dataset.k=t[0];
  const i=document.createElement('i'); i.style.background=t[2];
  b.appendChild(i); b.appendChild(document.createTextNode(t[1]));
  b.addEventListener('click',()=>{ mode=t[0]; applyAll(true); });
  swWrap.appendChild(b);
});
const dotWrap=$('accentDots');
ACCENTS.forEach(a=>{
  const b=document.createElement('button');
  b.className='dotbtn'; b.dataset.k=a[0]; b.title=a[0];
  b.style.background='linear-gradient(135deg,'+a[1][0]+','+a[1][1]+','+a[1][2]+')';
  b.addEventListener('click',()=>{ accent=a[0]; applyAll(true); });
  dotWrap.appendChild(b);
});
$('themeBtn').addEventListener('click',e=>{
  e.stopPropagation();
  $('menu').classList.toggle('open');
});
document.addEventListener('click',e=>{
  const m=$('menu');
  if(m.classList.contains('open') && !m.contains(e.target) && e.target.id!=='themeBtn')
    m.classList.remove('open');
});
applyAll(false);

/* ---- tabs ---- */
const tabEls=document.querySelectorAll('.tab');
document.querySelectorAll('nav button').forEach(b=>{
  b.addEventListener('click',()=>{
    document.querySelectorAll('nav button').forEach(x=>x.classList.toggle('active',x===b));
    tabEls.forEach(t=>t.classList.toggle('active',t.id==='tab-'+b.dataset.tab));
  });
});

/* ---- debug plumbing ---- */
function reportDebug(msg){
  fetch('/debug',{method:'POST',body:JSON.stringify({
    t:new Date().toISOString(), ua:navigator.userAgent.slice(0,120), msg:String(msg)
  })}).catch(()=>{});
}
window.addEventListener('error',e=>reportDebug('ERR: '+e.message+' @ '+(e.filename||'?')+':'+e.lineno));
window.addEventListener('unhandledrejection',e=>reportDebug('REJECT: '+e.reason));

async function refresh(){
  try{
    const r=await fetch('/api'); const d=await r.json(); const h=d.history;
    $('clock').textContent='updated '+d.snap.time;
    const set=(id,t,c)=>{const e=$(id); e.textContent=t; if(c) e.style.color=c;};
    const bar=(id,p)=>{ $(id).style.width=Math.min(Math.max(p,0),100)+'%'; };

    const cpu=d.snap.cpu;
    set('cpu-val',cpu.pct.toFixed(0)+'%',colFor(cpu.pct)); bar('cpu-bar',cpu.pct);
    set('cpu-sub','avg over '+cpu.cores+' logical cores');
    set('cpu-freq',cpu.freq_ghz.toFixed(2)+' GHz');
    set('cpu-cores',cpu.cores+' logical cores');
    drawChart('cpu-chart',h.cpu,ACC.c1,'CPU',false);
    drawCoresChart(cpu.per_core);

    const ram=d.snap.ram, swap=d.snap.swap;
    set('ram-val',ram.pct.toFixed(0)+'%',colFor(ram.pct)); bar('ram-bar',ram.pct);
    set('ram-sub',fmtB(ram.used)+' used of '+fmtB(ram.total));
    set('swap-val',swap.pct.toFixed(0)+'%');
    set('swap-sub',fmtB(swap.used)+' of '+fmtB(swap.total));
    drawChart('ram-chart',h.ram,ACC.c2,'RAM',false);
    set('ram-detail','Total:     '+fmtB(ram.total)+'\nIn use:    '+fmtB(ram.used)+
      '\nAvailable: '+fmtB(ram.avail)+'\nSwap used: '+fmtB(swap.used)+' / '+fmtB(swap.total));

    const g=d.snap.gpu;
    if(!g){
      ['gpu-val','vram-val','gpu-temp'].forEach(id=>set(id,'N/A'));
      set('vram-sub','nvidia-smi unavailable'); bar('gpu-bar',0); bar('vram-bar',0);
    }else{
      set('gpu-val',g.util.toFixed(0)+'%',colFor(g.util)); bar('gpu-bar',g.util);
      const vp=g.vram_used_mb/g.vram_total_mb*100;
      set('vram-val',vp.toFixed(0)+'%'); bar('vram-bar',vp);
      set('vram-sub',fmtB(g.vram_used_mb*1048576)+' of '+fmtB(g.vram_total_mb*1048576));
      set('gpu-temp',g.temp.toFixed(0)+' °C');
    }
    drawChart('gpu-chart',h.gpu,ACC.c3,'GPU',false);
    drawChart('vram-chart',h.vram,ACC.c2,'VRAM',false);

    // HOME gauges
    drawGauge('home-cpu-g',cpu.pct,colFor(cpu.pct));
    set('home-cpu-sub',cpu.pct.toFixed(0)+'% · '+cpu.freq_ghz.toFixed(2)+' GHz · '+cpu.cores+' cores');
    drawGauge('home-ram-g',ram.pct,colFor(ram.pct));
    set('home-ram-sub',fmtB(ram.used)+' / '+fmtB(ram.total)+' · '+ram.pct.toFixed(0)+'%');
    if(g){
      drawGauge('home-gpu-g',g.util,colFor(g.util));
      set('home-gpu-sub',g.util.toFixed(0)+'% · VRAM '+fmtB(g.vram_used_mb*1048576)+
        ' / '+fmtB(g.vram_total_mb*1048576)+' · '+g.temp.toFixed(0)+' °C');
    }else{ drawGauge('home-gpu-g',0,'#fb7185'); set('home-gpu-sub','nvidia-smi unavailable'); }
    const det=[];
    for(const k in (d.snap.disks||{})){
      const dv=d.snap.disks[k];
      if(dv) det.push('Drive '+k+':  '+dv.pct.toFixed(0)+'% used · '+fmtB(dv.used)+' of '+fmtB(dv.total));
    }
    if(d.snap.wifi&&d.snap.wifi.ssid)
      det.push('WiFi:  '+d.snap.wifi.ssid+' · signal '+parseFloat(d.snap.wifi.signal||0).toFixed(0)+'%');
    if(d.snap.net)
      det.push('Network:  ↓'+d.snap.net.down_mbps.toFixed(1)+' / ↑'+d.snap.net.up_mbps.toFixed(1)+' Mbps');
    set('home-detect',det.join('\n')||'no extra components reported');

    // WiFi + network
    const colSig=s=>s>=70?'#34d399':s>=50?'#fbbf24':'#fb7185';
    const fmtSpeed=m=>m>=1?m.toFixed(1)+' Mbps':(m*1000).toFixed(0)+' Kbps';
    const w=d.snap.wifi, n=d.snap.net;
    set('net-down',n?fmtSpeed(n.down_mbps):'--');
    set('net-up',n?fmtSpeed(n.up_mbps):'--');
    drawChart('net-down-chart',h.net_down||[],'#34d399','Download',true);
    drawChart('net-up-chart',h.net_up||[],'#a78bfa','Upload',true);
    if(!w){
      set('wifi-ssid','Off'); set('wifi-net-sub','No connected Wi-Fi network');
      set('wifi-signal','N/A'); set('wifi-signal-sub',''); bar('wifi-bar',0);
      set('wifi-detail','Wi-Fi not connected or unavailable');
    }else{
      set('wifi-ssid',w.ssid||'?');
      set('wifi-net-sub','band '+w.band+' · channel '+w.channel+' · '+w.radio);
      const sig=parseFloat(w.signal||0);
      set('wifi-signal',sig.toFixed(0)+'%',colSig(sig)); bar('wifi-bar',sig);
      set('wifi-signal-sub','RSSI '+w.rssi+' dBm (0 = best)');
      set('wifi-detail','Adapter:  '+(w.adapter||'?')+'\nBand:     '+w.band+
        '\nChannel:  '+w.channel+'\nRadio:    '+w.radio+
        '\nSignal:   '+w.signal+'% (RSSI '+w.rssi+' dBm)');
    }

    // Storage
    const summary=[];
    ['C:','E:','F:'].forEach(k=>{
      try{
        const p=k[0]+':\\';
        const dv=d.snap.disks[p];
        const L=k[0].toLowerCase();
        if(!dv){ set(L+'-val','N/A'); set(L+'-sub','drive not available'); bar(L+'-bar',0); return; }
        set(L+'-val',dv.pct.toFixed(0)+'%',colFor(dv.pct)); bar(L+'-bar',dv.pct);
        const io=d.snap.io&&d.snap.io[p];
        const rate=io?('  ·  ↓ '+io.read_mbps.toFixed(1)+' read / ↑ '+io.write_mbps.toFixed(1)+' write MB/s'):'  ·  measuring…';
        set(L+'-sub',fmtB(dv.used)+' used · '+fmtB(dv.free)+' free'+rate);
        drawDualChart(L+'-chart',h[L+'_read']||[],h[L+'_write']||[],'Drive '+k+' activity');
        summary.push(k+' '+dv.pct.toFixed(0)+'%');
      }catch(err){ reportDebug('DISK LOOP '+k+' THREW: '+err.message); }
    });
    set('disk-summary-text',summary.join('  ·  '));
  }catch(e){ reportDebug('REFRESH THREW: '+e.message+' | '+((e.stack||'').split('\n')[1]||'')); }
}
function updateScreen(){
  const tab=$('tab-screen');
  if(!tab||!tab.classList.contains('active')) return;
  const pair=(num,path)=>{
    const img=$('screen'+num+'-img');
    const probe=new Image();
    probe.onload=()=>{
      img.src=probe.src;
      $('screen'+num+'-time').textContent=
        new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'});
      $('screen'+num+'-sub').textContent=probe.width+'×'+probe.height+' · tap for full size · refreshes every 4s';
    };
    probe.onerror=()=>{};
    probe.src=path+'?t='+Date.now();
  };
  pair(1,'/screen.jpg'); pair(2,'/screen2.jpg');
}
setInterval(updateScreen,4000);
refresh();
setInterval(refresh,2000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/debug":
            length = int(self.headers.get("Content-Length", 0))
            data = self.rfile.read(length)
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "monitor_debug.log"), "ab") as f:
                f.write(data + b"\n")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_error(404)

    def do_GET(self):
        if self.path == "/api":
            with _lock:
                body = json.dumps({"snap": _state["snap"],
                                   "history": _state["history"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.split("?")[0].startswith("/screen"):
            m = re.fullmatch(r"/screen(\d*)\.jpg", self.path.split("?")[0])
            idx = int(m.group(1) or "1") if m else None
            with _screen_lock:
                st = _screen_state.get(idx)
            body = st["jpeg"] if st else None
            if body:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(503)  # capture not ready / monitor missing
                self.send_header("Content-Length", "0")
                self.end_headers()
        elif self.path in ("/", "/index.html"):
            body = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, *args):  # keep console quiet
        pass


def main():
    load_history()  # charts are instantly full even after a restart
    t = threading.Thread(target=sampler_loop, daemon=True)
    t.start()
    s = threading.Thread(target=screen_loop, daemon=True)
    s.start()
    time.sleep(1.5)  # first sample ready before serving
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"System Monitor running on http://0.0.0.0:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
