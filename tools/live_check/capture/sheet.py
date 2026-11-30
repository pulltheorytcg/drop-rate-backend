"""Make a contact sheet of evenly spaced frames from one capture folder.

Usage: python sheet.py <folder> [count] [cols] [start_fraction] [end_fraction]
Writes _sheets/<folder>_<start>-<end>.jpg in the private benchmark folder. Private test data; never commit.
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from paths import bench_root, private_dir  # noqa: E402

root = bench_root()
folder = root / sys.argv[1]
count = int(sys.argv[2]) if len(sys.argv) > 2 else 12
cols = int(sys.argv[3]) if len(sys.argv) > 3 else 6
lo = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
hi = float(sys.argv[5]) if len(sys.argv) > 5 else 1.0

frames = sorted(folder.glob("f*.jpg"))
a, b = int(len(frames) * lo), max(int(len(frames) * hi) - 1, 0)
picks = [frames[a + round(i * (b - a) / max(count - 1, 1))] for i in range(count)]
tw, th = 300, 533
rows = -(-count // cols)
sheet = Image.new("RGB", (cols * tw, rows * th), "black")
draw = ImageDraw.Draw(sheet)
for i, path in enumerate(picks):
    im = Image.open(path)
    im.draft("RGB", (tw * 2, th * 2))
    im = im.convert("RGB").resize((tw, th))
    x, y = (i % cols) * tw, (i // cols) * th
    sheet.paste(im, (x, y))
    secs = int(path.stem.split("_")[1]) // 1000
    draw.rectangle([x, y, x + 58, y + 16], fill="black")
    draw.text((x + 3, y + 2), f"{secs // 60}:{secs % 60:02d}", fill="white")
out = private_dir("_sheets")
target = out / f"{folder.name}_{int(lo * 100)}-{int(hi * 100)}.jpg"
sheet.save(target, quality=82)
print(target, len(frames), "frames")
