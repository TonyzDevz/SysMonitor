"""Disk I/O burst: spike E: (write+read) and C: (write+read) so the
new storage activity graphs move on the dashboard."""
import os, time

def burst(path, size_mb, label):
    chunk = bytes(8 * 1024 * 1024)  # 8MB zero chunk
    try:
        with open(path, "wb") as f:
            for _ in range(size_mb):
                f.write(chunk)
            f.flush()
        # read it all back
        with open(path, "rb") as f:
            while f.read(16 * 1024 * 1024):
                pass
        print(f"{label}: wrote+read {size_mb}MB OK", flush=True)
    except Exception as e:
        print(f"{label}: FAILED {e}", flush=True)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

print("disk I/O burst starting...", flush=True)
burst(r"E:\disk_spike.bin", 1500, "E:")   # big spike on E: (102GB free)
burst(r"C:\Users\Antho\disk_spike_tmp.bin", 50, "C:")  # small safe spike on C: (only 0.7GB free)
print("done", flush=True)