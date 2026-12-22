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

<div class="xpdesk">
  <div><div class="ic">🖥️</div>My Computer</div>
  <div><div class="ic">🗑️</div>Recycle Bin</div>
</div>
<div class="xptaskbar">
  <button class="xpstart" id="xpStart">🪟 start</button>
  <div class="xptask"><button id="xpTaskBtn">📊 SysMonitor</button></div>
  <div class="xptray"><span>🔊</span><span id="xpClock">--:-- --</span></div>
</div>
<div id="xpStartMenu">
  <div class="xphead"><b>SysMonitor</b>&nbsp;XP</div>
  <button data-tab="home">🏠 Home</button>
  <button data-tab="cpu">💻 CPU</button>
  <button data-tab="ram">🧠 RAM</button>
  <button data-tab="gpu">🎮 GPU</button>
  <button data-tab="disk">💾 Storage</button>
  <button data-tab="wifi">📶 WiFi</button>
  <button data-tab="screen">🖥 Screen</button>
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
/* ---- xp start menu ---- */
$('xpStart').addEventListener('click',e=>{
  e.stopPropagation();
  $('xpStartMenu').classList.toggle('open');
});
document.addEventListener('click',e=>{
  const m=$('xpStartMenu');
  if(m.classList.contains('open') && !m.contains(e.target) && e.target.id!=='xpStart')
    m.classList.remove('open');
});
$('xpStartMenu').querySelectorAll('button').forEach(b=>{
  b.addEventListener('click',()=>{
    document.querySelectorAll('nav button').forEach(x=>
      x.classList.toggle('active',x.dataset.tab===b.dataset.tab));
    tabEls.forEach(t=>t.classList.toggle('active',t.id==='tab-'+b.dataset.tab));
    $('xpStartMenu').classList.remove('open');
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


