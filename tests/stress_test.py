"""2-minute stress test: CPU, RAM, disk, network, GPU spikes for the dashboard."""
import os, sys, time, threading, subprocess, multiprocessing as mp

# make cupy find the nvidia DLLs we pip-installed
_nvidia = r"C:\Python312\Lib\site-packages\nvidia"
if os.path.isdir(_nvidia):
    os.environ["PATH"] = ";".join(
        os.path.join(_nvidia, d, "bin") for d in os.listdir(_nvidia)
        if os.path.isdir(os.path.join(_nvidia, d, "bin"))) + ";" + os.environ["PATH"]

DUR = 115
stop_at = None
report = []

def cpu_worker():
    x = 1.000001
    while time.time() < stop_at:
        for _ in range(10000):
            x = x * 1.0000001 + 0.000001
            if x > 1e100:
                x = 1.000001

def ram_hog():
    import psutil
    size = int(2.5e9)
    try:
        blob = bytearray(size)
        blob[::4096] = bytes(256)  # touch pages so it really commits
    except MemoryError:
        size = int(1e9)
        blob = bytearray(size)
        blob[::4096] = bytes(256)
    end = time.time() + DUR
    i = 0
    while time.time() < end:
        blob[i:i + 4096] = b"\xAA" * 4096
        i = (i + 1_000_000) % (len(blob) - 4096)
        time.sleep(0.2)
    del blob

def disk_load():
    path = r"E:\stress_tmp.bin"  # user-writable, 100GB free
    chunk = bytes(4 * 1024 * 1024)
    try:
        with open(path, "wb") as f:
            written = 0
            while time.time() < stop_at and written < 2 * 1024 * 1024 * 1024:
                f.write(chunk)
                written += len(chunk)
            f.flush()
        with open(path, "rb") as f:
            while f.read(8 * 1024 * 1024):
                pass
        report.append(f"disk: wrote+read {written // (1024*1024)}MB on E: OK")
    except Exception as e:
        report.append(f"disk: FAILED {e}")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

def net_load():
    url = "https://speed.cloudflare.com/__down?bytes=400000000"
    try:
        subprocess.run(["curl.exe", "-s", "-o", "NUL", "--max-time", str(DUR + 30), url],
                       creationflags=subprocess.CREATE_NO_WINDOW)
        report.append("net: 400MB download burst done")
    except Exception as e:
        report.append(f"net: {e}")

def gpu_load():
    try:
        import cupy as cp
    except ImportError as e:
        report.append(f"gpu: cupy unavailable ({e}) — skipped")
        return
    try:
        a = cp.random.random((4096, 4096), dtype=cp.float32)
        b = cp.random.random((4096, 4096), dtype=cp.float32)
        n = 0
        while time.time() < stop_at:
            a = (a @ b) * 1e-6
            n += 1
        cp.cuda.Stream.null.synchronize()
        report.append(f"gpu: {n} matrix multiplies on RTX 5070 Ti")
    except Exception as e:
        report.append(f"gpu: FAILED {e}")

def main():
    global stop_at
    stop_at = time.time() + DUR
    print(f"stress test running {DUR}s...", flush=True)

    threads = [
        threading.Thread(target=ram_hog),
        threading.Thread(target=disk_load),
        threading.Thread(target=net_load),
        threading.Thread(target=gpu_load),
    ]
    for t in threads:
        t.start()

    pools = [mp.Process(target=cpu_worker, args=()) for _ in range(min(10, mp.cpu_count()))]
    for p in pools:
        p.start()

    for t in threads:
        t.join()
    for p in pools:
        p.join()

    print("stress test finished", flush=True)
    print("\n".join(report), flush=True)

if __name__ == "__main__":
    main()