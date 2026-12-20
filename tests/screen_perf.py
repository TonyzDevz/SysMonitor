"""Measure the real cost of the screen capture: grab+resize+JPEG time & sizes."""
import io, time
import mss
from PIL import Image

sct = mss.mss()
for i, mon in enumerate(sct.monitors[1:], start=1):
    # warm-up grab
    img = Image.frombytes("RGB", sct.grab(mon).size, sct.grab(mon).rgb)
    t0 = time.perf_counter()
    shot = sct.grab(mon)
    img = Image.frombytes("RGB", shot.size, shot.rgb)
    if img.width > 1280:
        img = img.resize((1280, img.height * 1280 // img.width), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    ms = (time.perf_counter() - t0) * 1000
    print(f"Screen {i}: {img.width}x{img.height}  {len(buf.getvalue())/1024:.0f}KB  {ms:.0f}ms per cycle")
print("done")