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
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>System Monitor</title>
<style>
  :root { --bg:#161624; --card:#22223a; --fg:#e8e8f0; --accent:#7c9eff;
          --accent2:#b06cff; --good:#3ddc84; --warn:#ffb74d; --crit:#ff5252;
          --muted:#8b8ba3; --line:#33334d; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { background:var(--bg); color:var(--fg); font-family:-apple-system,
         "Segoe UI", Roboto, sans-serif; padding-bottom:24px; }
  header { padding:16px 16px 10px; display:flex; align-items:baseline; gap:10px; }
  h1 { font-size:1.25rem; background:linear-gradient(90deg,var(--accent),var(--accent2));
       -webkit-background-clip:text; background-clip:text; color:transparent;
       font-weight:800; letter-spacing:.01em; }
  #clock { color:var(--muted); font-size:.8rem; margin-left:auto;
       background:var(--card); border-radius:999px; padding:4px 10px; }
  nav { display:flex; gap:6px; padding:10px 12px; position:sticky; top:0;
        background:var(--bg); z-index:5; }
  nav button { flex:1; padding:11px 4px; border:1px solid var(--line); border-radius:12px;
        background:var(--card); color:var(--muted); font-size:.92rem; font-weight:600;
        transition:all .25s; }
  nav button.active { background:linear-gradient(135deg,var(--accent),var(--accent2));
        color:#fff; border-color:transparent; box-shadow:0 4px 14px rgba(124,158,255,.35); }
  .tab { display:none; padding:8px 12px; }
  .tab.active { display:block; }
  header, nav, .tab { width:100%; max-width:1120px; margin-left:auto; margin-right:auto; }
  .cards { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:10px; }
  .card { flex:1; min-width:140px; background:var(--card); border:1px solid var(--line);
        border-radius:14px; padding:12px 14px; box-shadow:0 4px 12px rgba(0,0,0,.25); }
  .card h3 { font-size:.7rem; color:var(--accent); letter-spacing:.1em;
        text-transform:uppercase; margin-bottom:6px; font-weight:700; }
  .card .val { font-size:2rem; font-weight:800; letter-spacing:-.02em;
        font-variant-numeric:tabular-nums; }
  .card .sub { font-size:.78rem; color:var(--muted); margin-top:4px;
        white-space:pre-line; line-height:1.5; }
  canvas { width:100%; height:150px; background:var(--card); border:1px solid var(--line);
        border-radius:14px; margin-bottom:10px; display:block;
        box-shadow:0 4px 12px rgba(0,0,0,.25); }
  .row { display:flex; align-items:center; gap:10px; background:var(--card);
        border:1px solid var(--line); border-radius:10px; padding:9px 12px; margin-bottom:6px;
        font-size:.85rem; box-shadow:0 2px 8px rgba(0,0,0,.2); }
  .row .name { width:70px; color:var(--muted); font-weight:600; }
  .row .track { flex:1; height:10px; background:var(--line); border-radius:5px; overflow:hidden; }
  .row .fill { height:100%; border-radius:5px; transition:width .5s ease; }
  .row .pct { width:44px; text-align:right; font-weight:700; font-variant-numeric:tabular-nums; }
  h2.section { font-size:.7rem; color:var(--muted); letter-spacing:.12em;
        text-transform:uppercase; margin:10px 4px 8px; font-weight:700; }
  /* ---- HOME hardware overlay (HUD glass panels) ---- */
  .home-stage { position:relative; display:grid; grid-template-columns:repeat(3,1fr);
        gap:12px; padding:18px; border:1px solid var(--line); border-radius:16px;
        overflow:hidden; align-content:start; min-height:430px;
        background:
          radial-gradient(620px 320px at 18% 0%, rgba(124,158,255,.14), transparent 60%),
          radial-gradient(620px 320px at 92% 100%, rgba(176,108,255,.12), transparent 60%),
          repeating-linear-gradient(0deg, rgba(255,255,255,.028) 0 1px, transparent 1px 4px),
          var(--card); }
  .hud-card { position:relative; background:rgba(18,18,34,.55); backdrop-filter:blur(6px);
        border:1px solid rgba(124,158,255,.35); border-radius:12px; padding:14px 16px; }
  .hud-card::before, .hud-card::after { content:""; position:absolute; width:14px; height:14px;
        border:2px solid var(--accent); opacity:.85; }
  .hud-card::before { top:-2px; left:-2px; border-right:none; border-bottom:none; border-radius:8px 0 0 0; }
  .hud-card::after { bottom:-2px; right:-2px; border-left:none; border-top:none; border-radius:0 0 8px 0; }
  .hud-tag { font-size:.62rem; letter-spacing:.24em; color:var(--accent); font-weight:800; }
  .hud-name { font-size:1rem; font-weight:800; margin:6px 0 8px; }
  .hud-val { font-size:2rem; font-weight:800; font-variant-numeric:tabular-nums; }
  .hud-bar { height:8px; border-radius:4px; background:var(--line); overflow:hidden; margin:10px 0 6px; }
  .hud-bar i { display:block; height:100%; width:0%; border-radius:4px;
        background:linear-gradient(90deg,var(--accent),var(--accent2)); transition:width .5s ease; }
  .hud-sub { font-size:.75rem; color:var(--muted); line-height:1.55; white-space:pre-line; }
  .hud-card.wide { grid-column:1 / -1; }
  @media (max-width:760px){ .home-stage { grid-template-columns:1fr; } }
</style>
</head>
<body>
<header><h1>System Monitor <small style="color:var(--muted);-webkit-text-fill-color:var(--muted)">V2.209</small></h1><span id="clock"></span></header>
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
  <div class="home-stage">
    <div class="hud-card">
      <div class="hud-tag">CPU</div>
      <div class="hud-name">AMD Ryzen 9800 X3D</div>
      <div class="hud-val" id="home-cpu-val">--</div>
      <div class="hud-bar"><i id="home-cpu-bar"></i></div>
      <div class="hud-sub" id="home-cpu-sub">sampling…</div>
    </div>
    <div class="hud-card">
      <div class="hud-tag">MEMORY</div>
      <div class="hud-name">2 × 32 GB DDR5</div>
      <div class="hud-val" id="home-ram-val">--</div>
      <div class="hud-bar"><i id="home-ram-bar"></i></div>
      <div class="hud-sub" id="home-ram-sub">sampling…</div>
    </div>
    <div class="hud-card">
      <div class="hud-tag">GPU</div>
      <div class="hud-name">G-Force RTX 5070 TI</div>
      <div class="hud-val" id="home-gpu-val">--</div>
      <div class="hud-bar"><i id="home-gpu-bar"></i></div>
      <div class="hud-sub" id="home-gpu-sub">sampling…</div>
    </div>
    <div class="hud-card wide">
      <div class="hud-tag">AUTO-DETECTED</div>
      <div class="hud-sub" id="home-detect" style="margin-top:8px">scanning hardware…</div>
    </div>
  </div>
</div>

<div class="tab" id="tab-cpu">
  <div class="cards">
    <div class="card"><h3>CPU Usage</h3><div class="val" id="cpu-val">--</div>
      <div class="sub" id="cpu-sub"></div></div>
    <div class="card"><h3>Speed</h3><div class="val" id="cpu-freq">--</div>
      <div class="sub" id="cpu-cores"></div></div>
  </div>
  <canvas id="cpu-chart"></canvas>
  <h2 class="section">Per-core load</h2>
  <canvas id="cores-chart" style="height:180px"></canvas>
</div>

<div class="tab" id="tab-ram">
  <div class="cards">
    <div class="card"><h3>Memory Used</h3><div class="val" id="ram-val">--</div>
      <div class="sub" id="ram-sub"></div></div>
    <div class="card"><h3>Swap / Pagefile</h3><div class="val" id="swap-val">--</div>
      <div class="sub" id="swap-sub"></div></div>
  </div>
  <canvas id="ram-chart"></canvas>
  <div class="cards"><div class="card" style="flex:2">
    <h3>Details</h3><div class="sub" id="ram-detail"></div></div></div>
</div>

<div class="tab" id="tab-gpu">
  <div class="cards">
    <div class="card"><h3>GPU Utilization</h3><div class="val" id="gpu-val">--</div>
      <div class="sub">NVIDIA RTX 5070 Ti</div></div>
    <div class="card"><h3>VRAM</h3><div class="val" id="vram-val">--</div>
      <div class="sub" id="vram-sub"></div></div>
    <div class="card"><h3>Temp</h3><div class="val" id="gpu-temp">--</div>
      <div class="sub">critical at 100 °C</div></div>
  </div>
  <canvas id="gpu-chart"></canvas>
  <canvas id="vram-chart"></canvas>
</div>

<div class="tab" id="tab-disk">
  <div class="row" id="disk-summary" style="font-size:.95rem">
    <span class="name" style="width:auto">All drives:</span>
    <span id="disk-summary-text" style="font-weight:600">-- · -- · --</span>
  </div>
  <div class="cards">
    <div class="card"><h3>Drive C:</h3><div class="val" id="c-val">--</div>
      <div class="sub" id="c-sub"></div></div>
  </div>
  <canvas id="c-chart"></canvas>
  <div class="cards">
    <div class="card"><h3>Drive E:</h3><div class="val" id="e-val">--</div>
      <div class="sub" id="e-sub"></div></div>
  </div>
  <canvas id="e-chart"></canvas>
  <div class="cards">
    <div class="card"><h3>Drive F:</h3><div class="val" id="f-val">--</div>
      <div class="sub" id="f-sub"></div></div>
  </div>
  <canvas id="f-chart"></canvas>
</div>

<div class="tab" id="tab-wifi">
  <div class="cards">
    <div class="card"><h3>Network</h3><div class="val" id="wifi-ssid">--</div>
      <div class="sub" id="wifi-net-sub"></div></div>
    <div class="card"><h3>Signal</h3><div class="val" id="wifi-signal">--</div>
      <div class="sub" id="wifi-signal-sub"></div></div>
  </div>
  <div class="cards">
    <div class="card"><h3>⬇ Download</h3><div class="val" id="net-down">--</div>
      <div class="sub">live throughput</div></div>
    <div class="card"><h3>⬆ Upload</h3><div class="val" id="net-up">--</div>
      <div class="sub">live throughput</div></div>
  </div>
  <canvas id="net-down-chart"></canvas>
  <canvas id="net-up-chart"></canvas>
  <div class="cards"><div class="card" style="flex:2">
    <h3>Details</h3><div class="sub" id="wifi-detail"></div></div></div>
</div>

<div class="tab" id="tab-screen">
  <div class="card" style="flex:1;padding:8px">
    <h3>Screen 1 <span id="screen1-time" style="float:right;color:var(--muted);font-size:.75rem">--</span></h3>
    <a href="/screen.jpg" target="_blank" rel="noopener">
      <img id="screen1-img" alt="PC screen 1"
        style="width:100%;border-radius:8px;display:block"
        src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">
    </a>
    <div class="sub" id="screen1-sub" style="margin-top:6px">Tap image for full size · refreshes every 4s</div>
  </div>
  <div class="card" style="flex:1;padding:8px">
    <h3>Screen 2 <span id="screen2-time" style="float:right;color:var(--muted);font-size:.75rem">--</span></h3>
    <a href="/screen2.jpg" target="_blank" rel="noopener">
      <img id="screen2-img" alt="PC screen 2"
        style="width:100%;border-radius:8px;display:block"
        src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">
    </a>
    <div class="sub" id="screen2-sub" style="margin-top:6px">Tap image for full size · refreshes every 4s</div>
  </div>
</div>

<script>
const fmtB = n => {
  const u=['B','KB','MB','GB','TB']; let i=0;
  while(n>=1024&&i<u.length-1){n/=1024;i++}
  return n.toFixed(n>=100?0:1)+' '+u[i];
};
const colFor = p => p>=90?'#ff5252':p>=70?'#ffb74d':'#3ddc84'; // hex — canvas can't use CSS vars

// tab switching
document.querySelectorAll('nav button').forEach(b=>b.addEventListener('click',()=>{
  document.querySelectorAll('nav button').forEach(x=>x.classList.remove('active'));
  document.querySelectorAll('.tab').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  document.getElementById('tab-'+b.dataset.tab).classList.add('active');
}));

function niceCeil(x){
  const steps=[1,2,5,10,20,50,100,200,500,1000,2000,5000,10000];
  for(const s of steps){ if(x<=s) return s; }
  return Math.ceil(x/10000)*10000;
}
function drawChart(id, data, color, label, auto){
  const cv=document.getElementById(id);
  const dpr=window.devicePixelRatio||1;
  const w=cv.clientWidth, h=cv.clientHeight;
  if(w<20||h<20) return; // tab hidden — skip until visible
  cv.width=w*dpr; cv.height=h*dpr;
  const ctx=cv.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,w,h);
  const pad=36, padR=14, top=28, cw=w-pad-padR, ch=h-top-14;
  const ymax = auto ? Math.max(niceCeil(Math.max(...data,0.0001)*1.1), 1) : 100;
  const fmtTick = v => auto ? (v>=10? Math.round(v) : v>=1? v.toFixed(1) : v.toFixed(2)) : v+'%';
  // grid + axis labels
  ctx.strokeStyle='#33334d'; ctx.lineWidth=1;
  [0,.25,.5,.75,1].forEach(f=>{
    const y=top+ch*(1-f);
    ctx.beginPath(); ctx.moveTo(pad,y); ctx.lineTo(pad+cw,y); ctx.stroke();
    ctx.fillStyle='#8b8ba3'; ctx.font='10px sans-serif';
    ctx.fillText(fmtTick(ymax*f), 2, y+3);
  });
  if(data.length<2){ ctx.fillStyle='#8b8ba3'; ctx.font='12px sans-serif';
    ctx.fillText('gathering data…', pad+8, top+ch/2); return; }
  const pts=data.map((v,i)=>[pad+cw*i/(data.length-1), top+ch*(1-Math.min(Math.max(v,0),ymax)/ymax)]);
  // smooth curve through midpoints
  function tracePath(c){
    c.beginPath();
    c.moveTo(pts[0][0],pts[0][1]);
    for(let i=1;i<pts.length;i++){
      const mx=(pts[i-1][0]+pts[i][0])/2, my=(pts[i-1][1]+pts[i][1])/2;
      c.quadraticCurveTo(pts[i-1][0],pts[i-1][1],mx,my);
    }
    c.lineTo(pts[pts.length-1][0],pts[pts.length-1][1]);
  }
  // fill + curve + endpoint drawn offscreen so both ends can fade out
  const off=document.createElement('canvas');
  off.width=cv.width; off.height=cv.height;
  const oc=off.getContext('2d');
  oc.setTransform(dpr,0,0,dpr,0,0);
  const grad=oc.createLinearGradient(0,top,0,top+ch+14);
  grad.addColorStop(0,color+'44'); grad.addColorStop(1,color+'00');
  tracePath(oc);
  oc.lineTo(pts[pts.length-1][0],top+ch+14);
  oc.lineTo(pts[0][0],top+ch+14);
  oc.closePath();
  oc.fillStyle=grad; oc.fill();
  tracePath(oc);
  oc.strokeStyle=color; oc.lineWidth=2.5; oc.lineJoin='round'; oc.stroke();
  const last=pts[pts.length-1];
  oc.beginPath(); oc.arc(last[0],last[1],4,0,Math.PI*2);
  oc.fillStyle=color; oc.fill();
  oc.beginPath(); oc.arc(last[0],last[1],8,0,Math.PI*2);
  oc.fillStyle=color+'33'; oc.fill();
  oc.globalCompositeOperation='destination-in';
  const fade=oc.createLinearGradient(pad,0,pad+cw,0);
  fade.addColorStop(0,'rgba(0,0,0,0)');
  fade.addColorStop(0.07,'rgba(0,0,0,1)');
  fade.addColorStop(0.93,'rgba(0,0,0,1)');
  fade.addColorStop(1,'rgba(0,0,0,0)');
  oc.fillStyle=fade; oc.fillRect(0,0,w,h);
  ctx.save(); ctx.setTransform(1,0,0,1,0,0);
  ctx.drawImage(off,0,0);
  ctx.restore();
  // label + current value badge
  ctx.fillStyle='#e8e8f0'; ctx.font='bold 12px sans-serif';
  ctx.fillText(label, pad+4, 12);
  const txt=data[data.length-1].toFixed(0)+'%';
  ctx.font='bold 12px sans-serif';
  const tw=ctx.measureText(txt).width;
  ctx.fillStyle='#22223a';
  if(ctx.roundRect){ ctx.beginPath(); ctx.roundRect(pad+cw-tw-12,4,tw+12,18,9); ctx.fill(); }
  else { ctx.fillRect(pad+cw-tw-12,4,tw+12,18); }
  ctx.fillStyle=color;
  ctx.fillText(txt, pad+cw-tw-6, 17);
}

function drawDualChart(id, rd, wr, label){
  // two auto-scaled curves: disk read (green) + write (purple), MB/s
  const cv=document.getElementById(id);
  const dpr=window.devicePixelRatio||1;
  const w=cv.clientWidth, h=cv.clientHeight;
  if(w<20||h<20) return;
  cv.width=w*dpr; cv.height=h*dpr;
  const ctx=cv.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,w,h);
  const pad=36, padR=14, top=28, cw=w-pad-padR, ch=h-top-14;
  const peak=Math.max(Math.max(...rd,0),Math.max(...wr,0));
  const ymax=Math.max(niceCeil(peak*1.1),0.01);
  const fmtTick=v=> v>=10?Math.round(v):v>=1?v.toFixed(1):v.toFixed(2);
  ctx.strokeStyle='#33334d'; ctx.lineWidth=1;
  [0,.25,.5,.75,1].forEach(f=>{
    const y=top+ch*(1-f);
    ctx.beginPath(); ctx.moveTo(pad,y); ctx.lineTo(pad+cw,y); ctx.stroke();
    ctx.fillStyle='#8b8ba3'; ctx.font='10px sans-serif';
    ctx.fillText(fmtTick(ymax*f),2,y+3);
  });
  if(rd.length<2&&wr.length<2){
    ctx.fillStyle='#8b8ba3'; ctx.font='12px sans-serif';
    ctx.fillText('gathering data…',pad+8,top+ch/2); return;
  }
  function trace(data,color){
    if(data.length<2) return;
    const pts=data.map((v,i)=>[pad+cw*i/Math.max(data.length-1,1),
      top+ch*(1-Math.min(Math.max(v,0),ymax)/ymax)]);
    const off=document.createElement('canvas');
    off.width=cv.width; off.height=cv.height;
    const oc=off.getContext('2d');
    oc.setTransform(dpr,0,0,dpr,0,0);
    const grad=oc.createLinearGradient(0,top,0,top+ch+14);
    grad.addColorStop(0,color+'44'); grad.addColorStop(1,color+'00');
    function line(){
      oc.beginPath(); oc.moveTo(pts[0][0],pts[0][1]);
      for(let i=1;i<pts.length;i++){
        const mx=(pts[i-1][0]+pts[i][0])/2, my=(pts[i-1][1]+pts[i][1])/2;
        oc.quadraticCurveTo(pts[i-1][0],pts[i-1][1],mx,my);
      }
      oc.lineTo(pts[pts.length-1][0],pts[pts.length-1][1]);
    }
    line();
    oc.lineTo(pts[pts.length-1][0],top+ch+14);
    oc.lineTo(pts[0][0],top+ch+14);
    oc.closePath();
    oc.fillStyle=grad; oc.fill();
    line();
    oc.strokeStyle=color; oc.lineWidth=2.5; oc.lineJoin='round'; oc.stroke();
    const last=pts[pts.length-1];
    oc.beginPath(); oc.arc(last[0],last[1],4,0,Math.PI*2); oc.fillStyle=color; oc.fill();
    oc.beginPath(); oc.arc(last[0],last[1],8,0,Math.PI*2); oc.fillStyle=color+'33'; oc.fill();
    oc.globalCompositeOperation='destination-in';
    const fade=oc.createLinearGradient(pad,0,pad+cw,0);
    fade.addColorStop(0,'rgba(0,0,0,0)');
    fade.addColorStop(0.07,'rgba(0,0,0,1)');
    fade.addColorStop(0.93,'rgba(0,0,0,1)');
    fade.addColorStop(1,'rgba(0,0,0,0)');
    oc.fillStyle=fade; oc.fillRect(0,0,w,h);
    ctx.save(); ctx.setTransform(1,0,0,1,0,0);
    ctx.drawImage(off,0,0);
    ctx.restore();
  }
  trace(rd,'#3ddc84');
  trace(wr,'#b06cff');
  ctx.fillStyle='#e8e8f0'; ctx.font='bold 12px sans-serif';
  ctx.fillText(label,pad+4,12);
  ctx.font='bold 11px sans-serif';
  const r=(rd[rd.length-1]||0).toFixed(1), wv=(wr[wr.length-1]||0).toFixed(1);
  ctx.fillStyle='#3ddc84'; ctx.fillText('↓'+r, pad+cw-88, 17);
  ctx.fillStyle='#b06cff'; ctx.fillText('↑'+wv, pad+cw-42, 17);
  ctx.fillStyle='#8b8ba3'; ctx.font='10px sans-serif';
  ctx.fillText('MB/s', pad+cw-14, 17);
}

function barRow(container, name, pct){
  let row=document.getElementById('row-'+name);
  if(!row){
    row=document.createElement('div'); row.className='row'; row.id='row-'+name;
    row.innerHTML='<span class="name"></span><span class="track"><span class="fill"></span></span><span class="pct"></span>';
    row.querySelector('.name').textContent=name;
    container.appendChild(row);
  }
  row.querySelector('.fill').style.width=Math.min(pct,100)+'%';
  row.querySelector('.fill').style.background=colFor(pct);
  row.querySelector('.pct').textContent=pct.toFixed(0)+'%';
}

function drawCoresChart(vals){
  const cv=document.getElementById('cores-chart');
  const dpr=window.devicePixelRatio||1;
  const w=cv.clientWidth,h=cv.clientHeight;
  if(w<20||h<20) return;
  cv.width=w*dpr; cv.height=h*dpr;
  const ctx=cv.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,w,h);
  const padL=34,padR=8,top=24,bot=16;
  const cw=w-padL-padR, ch=h-top-bot;
  ctx.fillStyle='#8b8ba3'; ctx.font='bold 10px sans-serif'; ctx.textAlign='left';
  ctx.fillText('PER-CORE LOAD %',padL,14);
  ctx.font='10px sans-serif'; ctx.textAlign='right';
  [100,75,50,25,0].forEach(v=>{
    const y=top+ch*(1-v/100);
    ctx.strokeStyle='#33334d'; ctx.lineWidth=1;
    ctx.beginPath(); ctx.moveTo(padL,y); ctx.lineTo(padL+cw,y); ctx.stroke();
    ctx.fillStyle='#8b8ba3';
    ctx.fillText(String(v),padL-6,y+3);
  });
  const n=vals.length||1, bw=cw/n;
  const off=document.createElement('canvas');
  off.width=cv.width; off.height=cv.height;
  const oc=off.getContext('2d');
  oc.setTransform(dpr,0,0,dpr,0,0);
  oc.textAlign='center';
  vals.forEach((v,i)=>{
    const bwid=Math.max(3,bw*0.62), x=padL+i*bw+(bw-bwid)/2;
    const bh=ch*Math.min(Math.max(v,0),100)/100, y=top+ch-bh;
    const c=colFor(v);
    const grad=oc.createLinearGradient(0,y,0,top+ch);
    grad.addColorStop(0,c); grad.addColorStop(1,c+'22');
    oc.fillStyle=grad; oc.fillRect(x,y,bwid,Math.max(bh,1));
    oc.fillStyle='#8b8ba3'; oc.font='9px sans-serif';
    oc.fillText(String(i),x+bwid/2,top+ch+11);
  });
  oc.globalCompositeOperation='destination-in';
  const fade=oc.createLinearGradient(padL,0,padL+cw,0);
  fade.addColorStop(0,'rgba(0,0,0,0)');
  fade.addColorStop(0.07,'rgba(0,0,0,1)');
  fade.addColorStop(0.93,'rgba(0,0,0,1)');
  fade.addColorStop(1,'rgba(0,0,0,0)');
  oc.fillStyle=fade; oc.fillRect(0,0,w,h);
  ctx.save(); ctx.setTransform(1,0,0,1,0,0);
  ctx.drawImage(off,0,0);
  ctx.restore();
}

// ---- debug plumbing: send anything that goes wrong back to the server ----
function reportDebug(msg){
  fetch('/debug',{method:'POST',body:JSON.stringify({
    t:new Date().toISOString(), ua:navigator.userAgent.slice(0,120), msg:String(msg)
  })}).catch(()=>{});
}
window.addEventListener('error', e=>reportDebug('ERR: '+e.message+' @ '+(e.filename||'?')+':'+e.lineno));
window.addEventListener('unhandledrejection', e=>reportDebug('REJECT: '+e.reason));

async function refresh(){
  try{
    const r=await fetch('/api'); const d=await r.json(); const h=d.history;
    document.getElementById('clock').textContent='updated '+d.snap.time;

    // CPU
    const cpu=d.snap.cpu;
    document.getElementById('cpu-val').textContent=cpu.pct.toFixed(0)+'%';
    document.getElementById('cpu-val').style.color=colFor(cpu.pct);
    document.getElementById('cpu-sub').textContent='avg over '+cpu.cores+' logical cores';
    document.getElementById('cpu-freq').textContent=cpu.freq_ghz.toFixed(2)+' GHz';
    document.getElementById('cpu-cores').textContent=cpu.cores+' logical cores';
    drawChart('cpu-chart',h.cpu,'#7c9eff','CPU');
    drawCoresChart(cpu.per_core);

    // RAM
    const ram=d.snap.ram, swap=d.snap.swap;
    document.getElementById('ram-val').textContent=ram.pct.toFixed(0)+'%';
    document.getElementById('ram-val').style.color=colFor(ram.pct);
    document.getElementById('ram-sub').textContent=fmtB(ram.used)+' used of '+fmtB(ram.total);
    document.getElementById('swap-val').textContent=swap.pct.toFixed(0)+'%';
    document.getElementById('swap-sub').textContent=fmtB(swap.used)+' of '+fmtB(swap.total);
    drawChart('ram-chart',h.ram,'#7c9eff','RAM');
    document.getElementById('ram-detail').textContent=
      'Total:     '+fmtB(ram.total)+'\n'+
      'In use:    '+fmtB(ram.used)+'\n'+
      'Available: '+fmtB(ram.avail)+'\n'+
      'Swap used: '+fmtB(swap.used)+' / '+fmtB(swap.total);

    // GPU
    const g=d.snap.gpu;
    const gEls=['gpu-val','vram-val','gpu-temp'];
    if(!g){
      gEls.forEach(id=>document.getElementById(id).textContent='N/A');
      document.getElementById('vram-sub').textContent='nvidia-smi unavailable';
    }else{
      document.getElementById('gpu-val').textContent=g.util.toFixed(0)+'%';
      document.getElementById('gpu-val').style.color=colFor(g.util);
      const vp=g.vram_used_mb/g.vram_total_mb*100;
      document.getElementById('vram-val').textContent=vp.toFixed(0)+'%';
      document.getElementById('vram-val').style.color=colFor(vp);
      document.getElementById('vram-sub').textContent=fmtB(g.vram_used_mb*1048576)+' of '+fmtB(g.vram_total_mb*1048576);
      document.getElementById('gpu-temp').textContent=g.temp.toFixed(0)+' °C';
    }
    drawChart('gpu-chart',h.gpu,'#7c9eff','GPU');
    drawChart('vram-chart',h.vram,'#b06cff','VRAM');

    // HOME hardware overlay: live telemetry under static spec labels
    const setH=(id,txt,col)=>{const el=document.getElementById(id); el.textContent=txt; if(col) el.style.color=col;};
    const setBar=(id,p)=>{document.getElementById(id).style.width=Math.min(Math.max(p,0),100)+'%';};
    setH('home-cpu-val', cpu.pct.toFixed(0)+'%', colFor(cpu.pct));
    setBar('home-cpu-bar', cpu.pct);
    setH('home-cpu-sub', cpu.freq_ghz.toFixed(2)+' GHz · '+cpu.cores+' logical cores');
    setH('home-ram-val', ram.pct.toFixed(0)+'%', colFor(ram.pct));
    setBar('home-ram-bar', ram.pct);
    setH('home-ram-sub', fmtB(ram.used)+' used of '+fmtB(ram.total)+' available');
    if(g){
      setH('home-gpu-val', g.util.toFixed(0)+'%', colFor(g.util));
      setBar('home-gpu-bar', g.util);
      setH('home-gpu-sub', 'VRAM '+fmtB(g.vram_used_mb*1048576)+' / '+fmtB(g.vram_total_mb*1048576)+
                          ' · '+g.temp.toFixed(0)+' °C');
    }else{
      setH('home-gpu-val','N/A'); setBar('home-gpu-bar',0);
      setH('home-gpu-sub','nvidia-smi unavailable');
    }
    const det=[];
    for(const k in (d.snap.disks||{})){
      const dv=d.snap.disks[k];
      if(dv) det.push('Drive '+k+':  '+dv.pct.toFixed(0)+'% used · '+fmtB(dv.used)+' of '+fmtB(dv.total));
    }
    if(d.snap.wifi && d.snap.wifi.ssid)
      det.push('WiFi:  '+d.snap.wifi.ssid+' · signal '+parseFloat(d.snap.wifi.signal||0).toFixed(0)+'%');
    if(d.snap.net)
      det.push('Network:  ↓'+d.snap.net.down_mbps.toFixed(1)+' / ↑'+d.snap.net.up_mbps.toFixed(1)+' Mbps');
    document.getElementById('home-detect').textContent=
      det.join('\n')||'no extra components reported';

    // WiFi + live network speed
    const colSig = s => s>=70?'#3ddc84':s>=50?'#ffb74d':'#ff5252';
    const fmtSpeed = m => m>=1 ? m.toFixed(1)+' Mbps' : (m*1000).toFixed(0)+' Kbps';
    const w=d.snap.wifi, n=d.snap.net;
    document.getElementById('net-down').textContent = n ? fmtSpeed(n.down_mbps) : '--';
    document.getElementById('net-up').textContent = n ? fmtSpeed(n.up_mbps) : '--';
    drawChart('net-down-chart', h.net_down||[], '#3ddc84', 'Download', true);
    drawChart('net-up-chart', h.net_up||[], '#b06cff', 'Upload', true);
    if(!w){
      document.getElementById('wifi-ssid').textContent='Off';
      document.getElementById('wifi-net-sub').textContent='No connected Wi-Fi network';
      document.getElementById('wifi-signal').textContent='N/A';
      document.getElementById('wifi-signal-sub').textContent='';
      document.getElementById('wifi-detail').textContent='Wi-Fi not connected or unavailable';
    }else{
      document.getElementById('wifi-ssid').textContent=w.ssid||'?';
      document.getElementById('wifi-net-sub').textContent='band '+w.band+' · channel '+w.channel+' · '+w.radio;
      const sig=parseFloat(w.signal||0);
      document.getElementById('wifi-signal').textContent=sig.toFixed(0)+'%';
      document.getElementById('wifi-signal').style.color=colSig(sig);
      document.getElementById('wifi-signal-sub').textContent='RSSI '+w.rssi+' dBm (0 = best)';
      document.getElementById('wifi-detail').textContent=
        'Adapter:  '+(w.adapter||'?')+'\n'+
        'Band:     '+w.band+'\n'+
        'Channel:  '+w.channel+'\n'+
        'Radio:    '+w.radio+'\n'+
        'Signal:   '+w.signal+'% (RSSI '+w.rssi+' dBm)';
    }

    // Storage — C, E, F only (each isolated so one failure can't stop the others)
    const summary=[];
    const keys=['C:','E:','F:'];
    const paths={'C:':'C:\\','E:':'E:\\','F:':'F:\\'};
    keys.forEach(k=>{
      try{
        const dv=d.snap.disks[paths[k]];
        const el=document.getElementById(k[0].toLowerCase()+'-val');
        const sub=document.getElementById(k[0].toLowerCase()+'-sub');
        const ch=document.getElementById(k[0].toLowerCase()+'-chart');
        if(!dv){ el.textContent='N/A'; sub.textContent='drive not available'; return; }
        el.textContent=dv.pct.toFixed(0)+'%';
        el.style.color=colFor(dv.pct);
        const io=d.snap.io&&d.snap.io[paths[k]];
        const rate=io?('  ·  ↓ '+io.read_mbps.toFixed(1)+' read / ↑ '+io.write_mbps.toFixed(1)+' write MB/s'):'  ·  measuring…';
        sub.textContent=fmtB(dv.used)+' used · '+fmtB(dv.free)+' free'+rate;
        drawDualChart(ch.id,h[k[0]+'_read']||[],h[k[0]+'_write']||[],'Drive '+k+' activity');
        summary.push(k+' '+dv.pct.toFixed(0)+'%');
      }catch(err){ reportDebug('DISK LOOP '+k+' THREW: '+err.message); }
    });
    document.getElementById('disk-summary-text').textContent=summary.join('  ·  ');
  }catch(e){ reportDebug('REFRESH THREW: '+e.message+' | '+(e.stack||'').split('\n')[1]); }
}
function updateScreen(){
  // only poll while the Screen tab is visible (saves phone data)
  const tab=document.getElementById('tab-screen');
  if(!tab||!tab.classList.contains('active')) return;
  const pair=(n,path)=>{
    const img=document.getElementById('screen'+n+'-img');
    const probe=new Image();
    probe.onload=()=>{
      img.src=probe.src;
      img.style.height='auto';
      const d=new Date();
      document.getElementById('screen'+n+'-time').textContent=
        d.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'});
      document.getElementById('screen'+n+'-sub').textContent=
        probe.width+'×'+probe.height+' · tap for full size · refreshes every 4s';
    };
    probe.onerror=()=>{ /* no monitor / not ready yet — keep last image */ };
    probe.src=path+'?t='+Date.now();
  };
  pair(1,'/screen.jpg');
  pair(2,'/screen2.jpg');
}
setInterval(updateScreen, 4000);

refresh();
setInterval(refresh, 2000);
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