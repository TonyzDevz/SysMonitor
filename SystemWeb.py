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


def detect_drives():
    """Every mounted local volume, sorted by letter (['C:\\', 'E:\\', ...])."""
    out = set()
    for p in psutil.disk_partitions(all=False):
        if not p.fstype or p.fstype.upper() == "CDROM":
            continue
        m = re.fullmatch(r"([A-Z]):\\?", p.device)
        if m:
            out.add(m.group(1) + ":\\")
    return sorted(out)


MONITOR_DRIVES = _drives = detect_drives()

_lock = threading.Lock()
_state = {"snap": None, "history": {}}
_net_prev = None  # (timestamp, bytes_recv, bytes_sent) for speed calculation
_screen_count = 1


def ensure_history():
    """Grow the history dict when drives are hot-added."""
    for d in _drives:
        for key in (d, d[0] + "_read", d[0] + "_write"):
            if key not in _history:
                _history[key] = deque(maxlen=HISTORY)


_history = {
    "cpu": deque(maxlen=HISTORY),
    "ram": deque(maxlen=HISTORY),
    "gpu": deque(maxlen=HISTORY),
    "vram": deque(maxlen=HISTORY),
    "net_down": deque(maxlen=HISTORY),
    "net_up": deque(maxlen=HISTORY),
    **{d: deque(maxlen=HISTORY) for d in _drives},
    **{f"{d[0]}_read": deque(maxlen=HISTORY) for d in _drives},
    **{f"{d[0]}_write": deque(maxlen=HISTORY) for d in _drives},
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


_CPU_MODEL = None


def cpu_model():
    """Full OS-reported CPU name (registry), cached for the process lifetime."""
    global _CPU_MODEL
    if _CPU_MODEL is None:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\SYSTEM\CentralProcessor\0") as k:
                _CPU_MODEL = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except Exception:
            _CPU_MODEL = None
    return _CPU_MODEL


_GPU_FALLBACK = None


def _gpu_fallback():
    """Non-NVIDIA GPU discovery via CIM: name + adapter RAM, cached."""
    global _GPU_FALLBACK
    if _GPU_FALLBACK is None:
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_VideoController | Select-Object -First 1 | "
                 "For-Object { $_.Name + '|' + $_.AdapterRAM }"],
                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            name, ram = out.decode().strip().splitlines()[0].split("|")
            _GPU_FALLBACK = {"name": name.strip(),
                             "vram_total_mb": (int(ram) / 1048576
                                               if ram.strip().isdigit() else None)}
        except Exception:
            _GPU_FALLBACK = False
    return _GPU_FALLBACK or None


def get_gpu_stats():
    try:
        out = subprocess.check_output(
            ["nvidia-smi",
             "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            timeout=4, creationflags=subprocess.CREATE_NO_WINDOW)
        line = out.decode("utf-8").strip().splitlines()[0]
        name, util, used, total, temp = line.split(",")
        return {"name": name.strip(), "util": float(util),
                "vram_used_mb": float(used), "vram_total_mb": float(total),
                "temp": float(temp)}
    except Exception:
        fb = _gpu_fallback()
        if fb:
            return {"name": fb["name"], "util": None, "vram_used_mb": None,
                    "vram_total_mb": fb["vram_total_mb"], "temp": None,
                    "fallback": True}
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
                "cores": psutil.cpu_count(),
                "model": cpu_model()},
        "ram": {"used": mem.used, "total": mem.total, "avail": mem.available,
                "pct": mem.percent},
        "swap": {"used": swap.used, "total": swap.total, "pct": swap.percent},
        "gpu": get_gpu_stats(),
        "drives": list(_drives),
        "screens": _screen_count,
        "disks": {},
    }
    for drive in _drives:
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
        for drive in _drives:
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
    for d in _drives:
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
            if ticks % 15 == 0:     # hot-plug: re-detect drives every ~30s
                nd = detect_drives()
                if nd != _drives:
                    _drives[:] = nd
                    ensure_history()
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
    global _screen_count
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
            _screen_count = len(sct.monitors) - 1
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
  @font-face{font-family:"XP Tahoma";src:url("/fonts/tahoma.ttf") format("truetype");
    font-weight:400;font-display:swap}
  @font-face{font-family:"XP Tahoma";src:url("/fonts/tahomabd.ttf") format("truetype");
    font-weight:700;font-display:swap}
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
  /* ---- windows xp (luna) theme ---- */
  html[data-theme="xp"]{--fg:#20242c;--muted:#4a4a44;--line:#939394;--panel:#ece9d8}
  html[data-theme="xp"] body{background:url(data:image/jpeg;base64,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) center/cover no-repeat fixed;padding-bottom:42px;font-family:"XP Tahoma",Tahoma,"Segoe UI",sans-serif}
  html[data-theme="xp"] .aurora{display:none}
  html[data-theme="xp"] nav{background:linear-gradient(180deg,#f6f5ee,#d9d5c5);border:1px solid #939394;
    border-radius:8px;padding:4px;box-shadow:0 2px 8px rgba(0,0,0,.35)}
  html[data-theme="xp"] nav button{border-radius:4px;border:1px solid #aca897;color:#20242c;
    font-family:"XP Tahoma",Tahoma,"Segoe UI",sans-serif}
  html[data-theme="xp"] nav button:hover{background:linear-gradient(180deg,#fff,#e3ecf7);border-color:#7a9cc4}
  html[data-theme="xp"] nav button.active{background:linear-gradient(180deg,#0a6cff,#0854d4);color:#fff;
    border-color:#083ea0;box-shadow:inset 0 1px 0 rgba(255,255,255,.4)}
  html[data-theme="xp"] .card,html[data-theme="xp"] .gauge-card{background:#ece9d8;border:1px solid #939394;
    border-radius:6px;box-shadow:3px 3px 12px rgba(0,0,0,.35);position:relative}
  html[data-theme="xp"] .card h3{background:linear-gradient(180deg,#0a6cff,#0854d4 45%,#0640b8);color:#fff;
    margin:-10px -10px 10px;padding:6px 10px;border-bottom:1px solid #063ea0;
    text-shadow:0 1px 1px rgba(0,0,0,.5);font-family:"XP Tahoma",Tahoma;letter-spacing:.04em}
  html[data-theme="xp"] .card .val{color:#08317e;font-family:"XP Tahoma",Tahoma}
  html[data-theme="xp"] .card .sub,html[data-theme="xp"] .gsub{color:#4a4a44}
  html[data-theme="xp"] .gauge-card .gname{color:#08317e;font-family:"XP Tahoma",Tahoma}
  html[data-theme="xp"] .bar{background:#cfcabb;box-shadow:inset 1px 1px 2px rgba(0,0,0,.25)}
  html[data-theme="xp"] canvas.chart{background:#fff;border:1px solid #939394;border-radius:2px;
    box-shadow:inset 1px 1px 3px rgba(0,0,0,.15)}
  html[data-theme="xp"] h2.section{color:#08317e}
  html[data-theme="xp"] .brand{background:linear-gradient(180deg,#083ea0,#0a6cff 40%,#7db4ff 62%,#083ea0);
    -webkit-background-clip:text;background-clip:text;
    font-family:"Franklin Gothic Medium",Tahoma,sans-serif;letter-spacing:.02em;
    filter:drop-shadow(0 1px 0 rgba(255,255,255,.95)) drop-shadow(0 2px 5px rgba(0,0,0,.45))}
  html[data-theme="xp"] .ver{background:linear-gradient(180deg,#5cb85c,#2d7c2d);color:#fff;border-radius:4px}
  html[data-theme="xp"] #menu{background:rgba(236,233,216,.97)}
  /* xp taskbar + start menu + desktop icons */
  .xptaskbar{display:none}
  html[data-theme="xp"] .xptaskbar{display:flex;position:fixed;left:0;right:0;bottom:0;height:34px;z-index:40;
    align-items:stretch;background:linear-gradient(180deg,#245edc 0%,#1941a5 10%,#1941a5 90%,#0f2c7e 100%);
    border-top:1px solid #3f7bff;box-shadow:0 -2px 8px rgba(0,0,0,.45)}
  .xpstart{display:flex;align-items:center;gap:7px;padding:0 20px 0 10px;border:none;cursor:pointer;
    background:linear-gradient(180deg,#5cb85c 0%,#3ea23e 12%,#2d7c2d 80%,#1d5c1d 100%);
    border-radius:0 12px 12px 0;color:#fff;font-style:italic;font-weight:800;font-size:15px;
    font-family:"XP Tahoma",Tahoma;box-shadow:2px 0 6px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.45)}
  .xpstart:hover{filter:brightness(1.12)}
  .xptask{flex:1;display:flex;align-items:center;padding:0 6px}
  .xptask button{background:linear-gradient(180deg,#3c74e8,#245edc 40%,#1a47b8);border:1px solid #123a9e;
    border-radius:3px;color:#fff;font-family:"XP Tahoma",Tahoma;font-size:11px;padding:5px 12px;
    box-shadow:inset 0 1px 0 rgba(255,255,255,.3)}
  .xptray{display:flex;align-items:center;gap:8px;padding:0 14px;font-family:"XP Tahoma",Tahoma;font-size:11px;color:#fff;
    background:linear-gradient(180deg,#18b6f3 0%,#0f8fd6 45%,#0a6cb0 100%);border-left:1px solid #0a5a94;
    box-shadow:inset 1px 0 0 rgba(255,255,255,.35)}
  #xpStartMenu{display:none;position:fixed;left:6px;bottom:36px;width:262px;z-index:41;overflow:hidden;
    border-radius:8px 8px 0 0;border:1px solid #0a5a94;background:#fff;box-shadow:4px -2px 18px rgba(0,0,0,.5)}
  #xpStartMenu.open{display:block;animation:rise .22s both}
  #xpStartMenu .xphead{background:linear-gradient(90deg,#0a6cff,#3f8fff);color:#fff;font-family:"XP Tahoma",Tahoma;
    font-weight:800;padding:9px 12px;font-size:13px;text-shadow:0 1px 2px rgba(0,0,0,.5)}
  #xpStartMenu button{display:flex;gap:10px;align-items:center;width:100%;padding:9px 14px;border:none;
    background:#fff;font-family:"XP Tahoma",Tahoma;font-size:12px;color:#08317e;cursor:pointer}
  #xpStartMenu button:hover{background:linear-gradient(90deg,#3f8fff,#7db4ff);color:#fff}
  .xpdesk{display:none}
  html[data-theme="xp"] .xpdesk{display:block;position:fixed;right:16px;bottom:46px;z-index:5;text-align:center;
    font-family:"XP Tahoma",Tahoma;font-size:11px;color:#fff;text-shadow:0 1px 2px #000;pointer-events:none}
  .xpdesk div{margin-top:12px}
  .xpdesk .ic{font-size:30px;filter:drop-shadow(1px 2px 2px rgba(0,0,0,.6))}
  /* ---- xp desktop takeover: shell hidden, real windows instead ---- */
  html[data-theme="xp"] .shell{display:none}
  html[data-theme="xp"] body{overflow:hidden}
  .xpdock{display:none}
  html[data-theme="xp"] .xpdock{display:flex;flex-direction:column;gap:14px;position:fixed;left:12px;top:12px;z-index:6}
  .xpdock .dicon{width:84px;text-align:center;cursor:pointer;color:#fff;font-family:Tahoma;font-size:10.5px;
    text-shadow:0 1px 2px #000;padding:5px 2px;border:1px dotted transparent;border-radius:3px}
  .xpdock .dicon:hover{background:rgba(10,60,180,.35);border-color:rgba(160,200,255,.65)}
  .xpdock .dicon .ic{font-size:34px;filter:drop-shadow(1px 2px 2px rgba(0,0,0,.65))}
  .xpwin{position:fixed;z-index:20;min-width:300px;max-width:92vw;background:#ece9d8;
    border:1px solid #08317e;border-radius:8px 8px 0 0;
    box-shadow:5px 7px 24px rgba(0,0,0,.55),inset 0 0 0 1px rgba(255,255,255,.3);
    font-family:Tahoma,"Segoe UI",sans-serif}
  .xpwin .tbar{display:flex;align-items:center;gap:8px;padding:6px 8px;cursor:move;user-select:none;
    background:linear-gradient(180deg,#0a6cff 0%,#3f8fff 10%,#123f9e 62%,#0a2f86 100%);
    border-radius:7px 7px 0 0;color:#fff;font-size:12px;font-weight:700;
    text-shadow:0 1px 2px rgba(0,0,0,.6)}
  .xpwin .tbar .ttl{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .xpwin .tbar .wb{width:20px;height:20px;flex:none;border:1px solid rgba(255,255,255,.7);border-radius:3px;
    background:linear-gradient(180deg,#3f8fff,#1a47b8);color:#fff;font-size:12px;line-height:17px;
    text-align:center;cursor:pointer;font-family:Tahoma}
  .xpwin .tbar .wb.x{background:linear-gradient(180deg,#f28b82,#d64545 60%,#b02a2a);border-color:#ffb4ae}
  .xpwin .tbar .wb:hover{filter:brightness(1.18)}
  .xpwin .wbody{padding:12px 14px;color:#20242c;font-size:12px;max-height:72vh;overflow:auto}
  .xpwin .wbody h4{font-size:11px;letter-spacing:.06em;color:#08317e;margin:0 0 8px}
  .xpwin .wrow{display:flex;justify-content:space-between;gap:10px;padding:4px 0;
    border-bottom:1px dotted #b5b09a}
  .xpwin .wrow b{font-variant-numeric:tabular-nums}
  .xpwin .wbody img{width:100%;border:1px solid #939394;margin-top:8px}
  .xptask .wbtn{background:linear-gradient(180deg,#3c74e8,#1a47b8);border:1px solid #123a9e;border-radius:3px;
    color:#fff;font-family:Tahoma;font-size:11px;padding:5px 10px;margin-right:4px;max-width:150px;
    overflow:hidden;text-overflow:ellipsis;white-space:nowrap;box-shadow:inset 0 1px 0 rgba(255,255,255,.3)}
  .xptask .wbtn.act{background:linear-gradient(180deg,#1a47b8,#123a9e);box-shadow:inset 0 2px 5px rgba(0,0,0,.45)}
  #xpStartMenu .xphead{display:flex;align-items:center}
  #xpStartMenu .xphead .wb{margin-left:auto;width:18px;height:18px;line-height:15px;
    border:1px solid rgba(255,255,255,.8);border-radius:3px;background:linear-gradient(180deg,#f28b82,#c33);
    color:#fff;cursor:pointer;font-size:11px;text-align:center;font-family:Tahoma}
  #xpMenuBody{max-height:62vh;overflow:auto}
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
      <div class="card"><h3>Processor</h3>
        <div class="sub" id="cpu-model" style="font-size:.92rem;color:var(--fg);white-space:normal;line-height:1.45">detecting…</div></div>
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
    <div class="cards" id="diskCards"></div>
    <div id="diskCharts"></div>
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
    <div class="cards"><div class="card" style="flex:2">
      <h3>Detected monitors</h3>
      <div class="sub" id="screen-summary" style="font-size:.95rem;color:var(--fg)">scanning…</div>
    </div></div>
    <div class="cards" id="screenCards"></div>
  </div>

  <footer>
    <span>SYSMONITOR V3.000 · AURORA GLASS EDITION</span>
    <span>psutil + nvidia-smi · 2s POLL · TAILNET READY</span>
  </footer>
</div>

<div class="xpdock" id="xpdock"></div>
<div class="xpdesk">
  <div id="icMyComp"><div class="ic">🖥️</div>My Computer</div>
  <div id="icRecycle"><div class="ic">🗑️</div>Recycle Bin</div>
</div>
<div class="xptaskbar">
  <button class="xpstart" id="xpStart">🪟 start</button>
  <div class="xptask"><button id="xpTaskBtn">🖥 Show desktop</button>
    <div id="xpTaskWins" style="display:flex;flex:1;overflow:hidden"></div></div>
  <div class="xptray"><span>🔊</span><span id="xpClock">--:-- --</span></div>
</div>
<div id="xpStartMenu">
  <div class="xphead"><b>SysMonitor</b>&nbsp;XP<span class="wb" id="xpMenuX">×</span></div>
  <div id="xpMenuBody"></div>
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
  ['xp','Windows XP','linear-gradient(165deg,#4a90e2 0%,#87ceeb 38%,#7cb342 55%,#4e8c2f 78%)'],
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
  const day=m==='day', chrome=m==='chrome', xp=m==='xp';
  C.grid = xp?'rgba(0,0,0,.10)': chrome?'rgba(196,181,253,.18)': day?'rgba(20,30,60,.10)':'rgba(255,255,255,.06)';
  C.muted= xp?'#4a4a44': chrome?'#a79bc4': day?'#5a6478':'#8b90a8';
  C.fg   = xp?'#20242c': chrome?'#f2eefc': day?'#161d2e':'#eef0f8';
  C.badge= xp?'rgba(255,255,255,.92)': chrome?'rgba(12,8,20,.88)': day?'rgba(255,255,255,.9)':'rgba(10,10,18,.85)';
  C.track= xp?'rgba(0,0,0,.12)': chrome?'rgba(196,181,253,.22)': day?'rgba(20,30,60,.10)':'rgba(255,255,255,.08)';
  C.font = xp?'"XP Tahoma",Tahoma,sans-serif': chrome?'"Rubik Bubbles",sans-serif':'sans-serif';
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

/* ---- dynamic hardware UI builders ---- */
function ensureDiskUI(drives){
  const wrap=$('diskCards'), charts=$('diskCharts');
  drives.forEach(k=>{
    const L=k[0];
    if($('dval-'+L)) return;
    const card=document.createElement('div');
    card.className='card';
    card.innerHTML='<h3>Drive '+L+':</h3><div class="val" id="dval-'+L+'">--</div>'+
      '<div class="sub" id="dsub-'+L+'"></div><div class="bar"><i id="dbar-'+L+'"></i></div>';
    wrap.appendChild(card);
    const cv=document.createElement('canvas');
    cv.className='chart'; cv.id='dchart-'+L;
    charts.appendChild(cv);
  });
}
let LAST_SNAP=null;
function ensureScreenUI(n){
  const wrap=$('screenCards');
  while(wrap.children.length<n){
    const i=wrap.children.length+1;
    const card=document.createElement('div');
    card.className='card screen-card';
    card.style.flex='1'; card.style.padding='10px';
    card.innerHTML='<h3>Monitor '+i+'</h3><img id="screen'+i+'-img" alt="screen '+i+'">'+
      '<div class="sub" id="screen'+i+'-sub" style="margin-top:8px">waiting for capture…</div>'+
      '<div class="sub" id="screen'+i+'-time"></div>';
    wrap.appendChild(card);
  }
  while(wrap.children.length>n) wrap.removeChild(wrap.lastChild);
}

/* ---- tabs ---- */
const tabEls=document.querySelectorAll('.tab');
document.querySelectorAll('nav button').forEach(b=>{
  b.addEventListener('click',()=>{
    document.querySelectorAll('nav button').forEach(x=>x.classList.toggle('active',x===b));
    tabEls.forEach(t=>t.classList.toggle('active',t.id==='tab-'+b.dataset.tab));
  });
});
/* ---- xp desktop: apps as windows ---- */
const XPAPPS=[
  ['cpu','💻','CPU Monitor'],
  ['ram','🧠','Memory'],
  ['gpu','🎮','GPU'],
  ['disk','💾','My Computer'],
  ['wifi','📶','Network'],
  ['screen','🖥','Displays'],
  ['recycle','🗑️','Recycle Bin'],
];
let zTop=20;
const openWins={};
function xpRow(k,v){ return '<div class="wrow"><span>'+k+'</span><b>'+v+'</b></div>'; }
function xpOpen(id){
  const ex=openWins[id];
  if(ex&&!ex.closed){ ex.min=false; ex.el.style.display='block'; focusWin(ex); taskSync(); return; }
  const app=XPAPPS.find(a=>a[0]===id); if(!app) return;
  const n=Object.keys(openWins).length;
  const w=document.createElement('div');
  w.className='xpwin';
  w.style.left=(70+(n%6)*28)+'px';
  w.style.top=(50+(n%6)*24)+'px';
  w.innerHTML='<div class="tbar"><span>'+app[1]+'</span><span class="ttl">'+app[2]+'</span>'+
    '<span class="wb m">–</span><span class="wb x">×</span></div>'+
    '<div class="wbody" id="xwb-'+id+'"></div>';
  document.body.appendChild(w);
  const rec={el:w,id:id,min:false,closed:false};
  openWins[id]=rec;
  const tb=w.querySelector('.tbar');
  tb.addEventListener('pointerdown',e=>{
    if(e.target.classList.contains('wb')) return;
    focusWin(rec);
    const sx=e.clientX-w.offsetLeft, sy=e.clientY-w.offsetTop;
    const mv=ev=>{ w.style.left=Math.max(0,ev.clientX-sx)+'px';
                   w.style.top=Math.max(0,ev.clientY-sy)+'px'; };
    const up=()=>{ removeEventListener('pointermove',mv); removeEventListener('pointerup',up); };
    addEventListener('pointermove',mv); addEventListener('pointerup',up);
  });
  w.addEventListener('pointerdown',()=>focusWin(rec));
  w.querySelector('.wb.x').addEventListener('click',()=>{
    w.remove(); rec.closed=true; taskSync();
  });
  w.querySelector('.wb.m').addEventListener('click',()=>{
    rec.min=!rec.min; w.style.display=rec.min?'none':'block'; taskSync();
  });
  focusWin(rec); taskSync(); xpRender(id);
}
function focusWin(rec){ zTop++; rec.el.style.zIndex=zTop; taskSync(); }
function taskSync(){
  const bar=$('xpTaskWins'); if(!bar) return;
  bar.innerHTML='';
  for(const id in openWins){
    const r=openWins[id]; if(r.closed) continue;
    const app=XPAPPS.find(a=>a[0]===id);
    const b=document.createElement('button');
    b.className='wbtn'+(r.min?'':' act');
    b.textContent=(r.min?'🗗 ':'')+app[2];
    b.addEventListener('click',()=>{
      if(r.min){ r.min=false; r.el.style.display='block'; }
      focusWin(r);
    });
    bar.appendChild(b);
  }
}
function xpRender(id){
  const body=$('xwb-'+id);
  if(!body||!LAST_SNAP) return;
  const d=LAST_SNAP.snap;
  if(id==='cpu'){
    body.innerHTML='<h4>'+(d.cpu.model||'CPU')+'</h4>'+
      xpRow('Usage',d.cpu.pct.toFixed(0)+'%')+
      xpRow('Speed',d.cpu.freq_ghz.toFixed(2)+' GHz')+
      xpRow('Cores',d.cpu.cores)+
      '<div style="margin-top:8px">'+
      d.cpu.per_core.map((c,i)=>'<div class="wrow"><span>Core '+i+'</span><b>'+c.toFixed(0)+'%</b></div>').join('')+
      '</div>';
  }else if(id==='ram'){
    body.innerHTML='<h4>MEMORY</h4>'+
      xpRow('Used',fmtB(d.ram.used)+' of '+fmtB(d.ram.total))+
      xpRow('Load',d.ram.pct.toFixed(0)+'%')+
      xpRow('Available',fmtB(d.ram.avail))+
      xpRow('Swap',d.swap.pct.toFixed(0)+'%');
  }else if(id==='gpu'){
    if(!d.gpu){ body.innerHTML='<h4>GPU</h4>No GPU detected (nvidia-smi + CIM both empty).'; }
    else body.innerHTML='<h4>'+(d.gpu.name||'GPU')+'</h4>'+
      xpRow('Utilization',d.gpu.util==null?'n/a':d.gpu.util.toFixed(0)+'%')+
      xpRow('VRAM',d.gpu.vram_used_mb==null?'n/a':
        (d.gpu.vram_used_mb/1024).toFixed(1)+' / '+(d.gpu.vram_total_mb/1024).toFixed(1)+' GB')+
      xpRow('Temp',d.gpu.temp==null?'n/a':d.gpu.temp.toFixed(0)+' °C');
  }else if(id==='disk'){
    body.innerHTML='<h4>DETECTED DRIVES</h4>'+
      (d.drives||[]).map(k=>{
        const dv=(d.disks||{})[k];
        return dv?xpRow(k,dv.pct.toFixed(0)+'% used · '+fmtB(dv.free)+' free')
                 :xpRow(k,'n/a');
      }).join('')||'<h4>No drives detected</h4>';
  }else if(id==='wifi'){
    const w=d.wifi;
    body.innerHTML='<h4>NETWORK</h4>'+(w?
      xpRow('SSID',w.ssid||'?')+xpRow('Signal',parseFloat(w.signal||0).toFixed(0)+'%')+
      xpRow('Band',w.band||'?')+xpRow('Channel',w.channel||'?')
      :'Wi-Fi not connected');
  }else if(id==='screen'){
    const n=d.screens||1;
    body.innerHTML='<h4>'+n+' MONITOR'+(n===1?'':'S')+'</h4>'+
      Array.from({length:n},(_,i)=>'<img src="/screen'+(i===0?'':(i+1))+'.jpg?t='+Date.now()+
        '" alt="monitor '+(i+1)+'">').join('');
  }else if(id==='recycle'){
    body.innerHTML='<h4>RECYCLE BIN</h4><div style="text-align:center;padding:18px 0">'+
      '<div style="font-size:40px">🗑️</div>This folder is empty.<br>'+
      '<span style="color:#5a6472">'+(d.drives||[]).length+' drives mounted · nothing to restore</span></div>';
  }
}
/* desktop icons (double-click to launch) */
const dock=$('xpdock');
XPAPPS.filter(a=>a[0]!=='recycle').forEach(a=>{
  const d=document.createElement('div');
  d.className='dicon';
  d.innerHTML='<div class="ic">'+a[1]+'</div>'+a[2];
  d.addEventListener('dblclick',()=>xpOpen(a[0]));
  dock.appendChild(d);
});
$('icMyComp').addEventListener('dblclick',()=>xpOpen('disk'));
$('icRecycle').addEventListener('dblclick',()=>xpOpen('recycle'));
/* start menu contents */
const smBody=$('xpMenuBody');
XPAPPS.forEach(a=>{
  const b=document.createElement('button');
  b.textContent=a[1]+'  '+a[2];
  b.addEventListener('click',()=>{
    $('xpStartMenu').classList.remove('open');
    xpOpen(a[0]);
  });
  smBody.appendChild(b);
});
const sep=document.createElement('div');
sep.style.borderTop='1px solid #cfcabb'; sep.style.margin='6px 0';
smBody.appendChild(sep);
const cb=document.createElement('button');
cb.textContent='🎨  Customize theme';
cb.addEventListener('click',()=>{
  $('xpStartMenu').classList.remove('open');
  $('menu').classList.toggle('open');
});
smBody.appendChild(cb);
const ca=document.createElement('button');
ca.textContent='🧹  Close all windows';
ca.addEventListener('click',()=>{
  $('xpStartMenu').classList.remove('open');
  for(const id in openWins){ openWins[id].el.remove(); openWins[id].closed=true; }
  taskSync();
});
smBody.appendChild(ca);
$('xpMenuX').addEventListener('click',()=>$('xpStartMenu').classList.remove('open'));
$('xpTaskBtn').addEventListener('click',()=>{
  const any=Object.values(openWins).some(r=>!r.closed&&!r.min);
  for(const id in openWins){
    const r=openWins[id]; if(r.closed) continue;
    r.min=any; r.el.style.display=any?'none':'block';
  }
  taskSync();
});
/* ---- xp start menu toggle ---- */
$('xpStart').addEventListener('click',e=>{
  e.stopPropagation();
  $('xpStartMenu').classList.toggle('open');
});
document.addEventListener('click',e=>{
  const m=$('xpStartMenu');
  if(m.classList.contains('open') && !m.contains(e.target) && e.target.id!=='xpStart')
    m.classList.remove('open');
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
    LAST_SNAP=d;
    $('clock').textContent='updated '+d.snap.time;
    const hhmm=d.snap.time.split(':');
    const hr=parseInt(hhmm[0],10);
    $('xpClock').textContent=(hr%12||12)+':'+hhmm[1]+(hr>=12?' PM':' AM');
    const set=(id,t,c)=>{const e=$(id); e.textContent=t; if(c) e.style.color=c;};
    const bar=(id,p)=>{ $(id).style.width=Math.min(Math.max(p,0),100)+'%'; };

    const cpu=d.snap.cpu;
    set('cpu-val',cpu.pct.toFixed(0)+'%',colFor(cpu.pct)); bar('cpu-bar',cpu.pct);
    set('cpu-sub','avg over '+cpu.cores+' logical cores');
    set('cpu-freq',cpu.freq_ghz.toFixed(2)+' GHz');
    set('cpu-cores',cpu.cores+' logical cores');
    const cmEl=$('cpu-model');
    if(cmEl){ cmEl.textContent=cpu.model||'unknown processor'; cmEl.title=cpu.model||''; }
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

    // Storage — one card + activity chart per detected drive
    const drives=d.snap.drives||[];
    const summary=[];
    ensureDiskUI(drives);
    drives.forEach(k=>{
      try{
        const L=k[0];                      // backend history keys use the raw letter
        const dv=(d.snap.disks||{})[k];
        const valEl=$('dval-'+L), subEl=$('dsub-'+L), barEl=$('dbar-'+L);
        if(!valEl) return;
        if(!dv){ valEl.textContent='N/A'; subEl.textContent='drive not available';
                 barEl.style.width='0%'; return; }
        valEl.textContent=dv.pct.toFixed(0)+'%'; valEl.style.color=colFor(dv.pct);
        barEl.style.width=Math.min(dv.pct,100)+'%';
        const io=d.snap.io&&d.snap.io[k];
        const rate=io?('  ·  ↓ '+io.read_mbps.toFixed(1)+' read / ↑ '+io.write_mbps.toFixed(1)+' write MB/s'):'  ·  measuring…';
        subEl.textContent=fmtB(dv.used)+' used · '+fmtB(dv.free)+' free'+rate;
        drawDualChart('dchart-'+L,h[L+'_read']||[],h[L+'_write']||[],'Drive '+k+' activity');
        summary.push(k[0]+': '+dv.pct.toFixed(0)+'%');
      }catch(err){ reportDebug('DISK LOOP '+k+' THREW: '+err.message); }
    });
    set('disk-summary-text',drives.length+' drive'+(drives.length===1?'':'s')+
      ' detected · '+summary.join('  ·  '));

    // Screens — one live card per detected monitor
    const ns=d.snap.screens||1;
    const ssEl=$('screen-summary');
    if(ssEl) ssEl.textContent=ns+' monitor'+(ns===1?'':'s')+' detected · capturing every 4s';
    for(const id in openWins){
      const r=openWins[id];
      if(!r.closed&&!r.min) xpRender(id);
    }
  }catch(e){ reportDebug('REFRESH THREW: '+e.message+' | '+((e.stack||'').split('\n')[1]||'')); }
}
function updateScreen(){
  const tab=$('tab-screen');
  if(!tab||!tab.classList.contains('active')||!LAST_SNAP) return;
  const n=LAST_SNAP.snap.screens||1;
  ensureScreenUI(n);
  const pair=(num,path)=>{
    const img=$('screen'+num+'-img');
    if(!img) return;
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
  for(let i=1;i<=n;i++) pair(i, i===1?'/screen.jpg':'/screen'+i+'.jpg');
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
        elif self.path.split("?")[0].startswith("/fonts/"):
            name = os.path.basename(self.path.split("?")[0])
            fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "fonts", name)
            if name in ("tahoma.ttf", "tahomabd.ttf") and os.path.exists(fpath):
                with open(fpath, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "font/ttf")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)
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



