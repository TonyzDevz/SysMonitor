"""
System Monitor - Web version
Serves a mobile-friendly dashboard so phones on the same Wi-Fi can view it.
Usage:  python SystemWeb.py    ->  http://<PC-IP>:5072
API:    http://<PC-IP>:5072/api  (JSON snapshot + history)
"""
import json
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil

PORT = 5072
UPDATE_INTERVAL = 2.0
HISTORY = 60
MONITOR_DRIVES = ["C:\\", "E:\\", "F:\\"]

_lock = threading.Lock()
_state = {"snap": None, "history": {}}
_history = {
    "cpu": deque(maxlen=HISTORY),
    "ram": deque(maxlen=HISTORY),
    "gpu": deque(maxlen=HISTORY),
    "vram": deque(maxlen=HISTORY),
    **{d: deque(maxlen=HISTORY) for d in MONITOR_DRIVES},
}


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

    with _lock:
        _state["snap"] = snap
        _state["history"] = {k: list(v) for k, v in _history.items()}


def sampler_loop():
    psutil.cpu_percent(interval=1)  # prime
    while True:
        try:
            sample()
        except Exception:
            pass
        time.sleep(UPDATE_INTERVAL)


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>System Monitor</title>
<style>
  :root { --bg:#1e1e2e; --card:#2a2a3d; --fg:#dcdcdc; --accent:#7c9eff;
          --good:#4caf50; --warn:#ff9800; --crit:#f44336; --muted:#9a9ab0; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { background:var(--bg); color:var(--fg); font-family:-apple-system,
         "Segoe UI", Roboto, sans-serif; padding-bottom:24px; }
  header { padding:12px 16px 0; display:flex; align-items:baseline; gap:10px; }
  h1 { font-size:1.1rem; }
  #clock { color:var(--muted); font-size:.85rem; margin-left:auto; }
  nav { display:flex; gap:8px; padding:10px 12px; position:sticky; top:0;
        background:var(--bg); z-index:5; }
  nav button { flex:1; padding:10px 4px; border:none; border-radius:10px;
        background:var(--card); color:var(--fg); font-size:.95rem; font-weight:600; }
  nav button.active { background:var(--accent); color:#fff; }
  .tab { display:none; padding:8px 12px; }
  .tab.active { display:block; }
  .cards { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:10px; }
  .card { flex:1; min-width:140px; background:var(--card); border-radius:12px;
        padding:10px 12px; }
  .card h3 { font-size:.72rem; color:var(--accent); letter-spacing:.06em;
        text-transform:uppercase; margin-bottom:4px; }
  .card .val { font-size:1.7rem; font-weight:700; }
  .card .sub { font-size:.78rem; color:var(--muted); margin-top:2px;
        white-space:pre-line; }
  canvas { width:100%; height:140px; background:var(--card); border-radius:12px;
        margin-bottom:10px; display:block; }
  canvas.small { height:100px; margin-bottom:8px; }
  .card.mini { min-width:90px; padding:8px; flex:1 1 0; }
  .card.mini .val { font-size:1.35rem; }
  .card.mini .sub { font-size:.7rem; }
  .row { display:flex; align-items:center; gap:10px; background:var(--card);
        border-radius:8px; padding:8px 10px; margin-bottom:6px; font-size:.85rem; }
  .row .name { width:70px; color:var(--muted); }
  .row .track { flex:1; height:8px; background:#3a3a50; border-radius:4px; overflow:hidden; }
  .row .fill { height:100%; border-radius:4px; transition:width .4s; }
  .row .pct { width:40px; text-align:right; font-weight:600; }
  h2.section { font-size:.72rem; color:var(--muted); letter-spacing:.08em;
        text-transform:uppercase; margin:8px 4px 6px; }
</style>
</head>
<body>
<header><h1>🖥 System Monitor <small style="color:var(--muted)">v1</small></h1><span id="clock"></span></header>
<nav>
  <button class="active" data-tab="cpu">CPU</button>
  <button data-tab="ram">RAM</button>
  <button data-tab="gpu">GPU</button>
  <button data-tab="disk">Storage</button>
</nav>

<div class="tab active" id="tab-cpu">
  <div class="cards">
    <div class="card"><h3>CPU Usage</h3><div class="val" id="cpu-val">--</div>
      <div class="sub" id="cpu-sub"></div></div>
    <div class="card"><h3>Speed</h3><div class="val" id="cpu-freq">--</div>
      <div class="sub" id="cpu-cores"></div></div>
  </div>
  <canvas id="cpu-chart"></canvas>
  <h2 class="section">Per core</h2>
  <div id="cpu-cores-list"></div>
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

function drawChart(id, data, color, label){
  const cv=document.getElementById(id);
  const dpr=window.devicePixelRatio||1;
  const w=cv.clientWidth, h=cv.clientHeight;
  cv.width=w*dpr; cv.height=h*dpr;
  const ctx=cv.getContext('2d');
  ctx.scale(dpr,dpr);
  ctx.clearRect(0,0,w,h);
  const pad=8, cw=w-2*pad, ch=h-2*pad;
  // grid
  ctx.strokeStyle='#3a3a50';
  [0,.25,.5,.75,1].forEach(f=>{
    const y=pad+ch*(1-f);
    ctx.beginPath(); ctx.moveTo(pad,y); ctx.lineTo(pad+cw,y); ctx.stroke();
  });
  if(data.length<2) { ctx.fillStyle='#9a9ab0'; ctx.fillText('waiting for data...',pad+8,pad+ch/2); return; }
  const pts=data.map((v,i)=>[pad+cw*i/(data.length-1), pad+ch*(1-Math.min(v,100)/100)]);
  ctx.beginPath();
  ctx.moveTo(pts[0][0],pad+ch);
  pts.forEach(p=>ctx.lineTo(p[0],p[1]));
  ctx.lineTo(pts[pts.length-1][0],pad+ch);
  ctx.closePath();
  ctx.fillStyle=color+'33'; ctx.fill();
  ctx.beginPath();
  pts.forEach((p,i)=>i?ctx.lineTo(p[0],p[1]):ctx.moveTo(p[0],p[1]));
  ctx.strokeStyle=color; ctx.lineWidth=2; ctx.stroke();
  ctx.fillStyle='#dcdcdc'; ctx.font='bold 11px sans-serif';
  ctx.fillText(label+'  '+data[data.length-1].toFixed(0)+'%', pad+6, pad+10);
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
    const list=document.getElementById('cpu-cores-list');
    cpu.per_core.forEach((p,i)=>barRow(list,'Core '+i,p));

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
        sub.textContent=fmtB(dv.used)+' used · '+fmtB(dv.free)+' free · '+fmtB(dv.total)+' total';
        drawChart(ch.id,h[paths[k]]||[],colFor(dv.pct),'Drive '+k);
        summary.push(k+' '+dv.pct.toFixed(0)+'%');
      }catch(err){ /* skip this drive this tick */ }
    });
    document.getElementById('disk-summary-text').textContent=summary.join('  ·  ');
  }catch(e){ /* server busy; retry next tick */ }
}
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api":
            with _lock:
                body = json.dumps({"snap": _state["snap"],
                                   "history": _state["history"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path in ("/", "/index.html"):
            body = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, *args):  # keep console quiet
        pass


def main():
    t = threading.Thread(target=sampler_loop, daemon=True)
    t.start()
    time.sleep(1.5)  # first sample ready before serving
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"System Monitor running on http://0.0.0.0:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()