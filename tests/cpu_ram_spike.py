"""Quick CPU + RAM spike round (GPU/disk/net already proven)."""
import time, threading, multiprocessing as mp

DUR = 60

def cpu_worker():
    end = time.time() + DUR  # computed INSIDE the worker — child processes don't inherit globals
    x = 1.000001
    while time.time() < end:
        for _ in range(10000):
            x = x * 1.0000001 + 0.000001
            if x > 1e100:
                x = 1.000001

def ram_hog():
    blob = bytearray(int(2.5e9))
    # touch every 4KB page so the memory really commits
    for i in range(0, len(blob), 4096):
        blob[i] = 0xAA
    end = time.time() + DUR
    i = 0
    while time.time() < end:
        blob[i:i + 4096] = b"\xAA" * 4096
        i = (i + 1_000_000) % (len(blob) - 4096)
        time.sleep(0.2)

def main():
    print(f"CPU+RAM spike running {DUR}s...", flush=True)
    t = threading.Thread(target=ram_hog)
    t.start()
    pools = [mp.Process(target=cpu_worker) for _ in range(10)]
    for p in pools:
        p.start()
    t.join()
    for p in pools:
        p.join()
    print("done", flush=True)

if __name__ == "__main__":
    main()