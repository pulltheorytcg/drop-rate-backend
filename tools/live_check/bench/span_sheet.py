"""Contact sheets for reviewing proposed spans by eye (private output, never commit).

    python span_sheet.py <folder> --spans [--per-sheet 8] [--tile 360]
        one tile per span (its middle frame), captioned with the span number and times
    python span_sheet.py <folder> --timeline 5
        one tile every 5 seconds, captioned with time and which span (if any) covers it
    python span_sheet.py <folder> --span <first_frame> [--frames 6]
        evenly spaced frames from inside one span, larger, for reading a card

Sheets go to <bench>/_sheets/review/. Standard library and Pillow only.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import bench_root, list_frames, private_dir, read_spans  # noqa: E402


def tile(path: Path, width: int, crop: tuple[float, float, float, float] | None = None) -> Image.Image:
    with Image.open(path) as im:
        im = im.convert("RGB")
        if crop:
            w, h = im.size
            im = im.crop((int(crop[0] * w), int(crop[1] * h), int(crop[2] * w), int(crop[3] * h)))
        h = round(im.height * width / im.width)
        return im.resize((width, h), Image.BILINEAR)


def sheet(tiles: list[tuple[Image.Image, str]], cols: int) -> Image.Image:
    tw = max(t.width for t, _ in tiles)
    th = max(t.height for t, _ in tiles)
    rows = -(-len(tiles) // cols)
    out = Image.new("RGB", (cols * tw, rows * th), "black")
    draw = ImageDraw.Draw(out)
    for i, (t, caption) in enumerate(tiles):
        x, y = (i % cols) * tw, (i // cols) * th
        out.paste(t, (x, y))
        draw.rectangle([x, y, x + 8 + 7 * len(caption), y + 16], fill="black")
        draw.text((x + 3, y + 2), caption, fill="yellow")
    return out


def fmt(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--spans", action="store_true")
    ap.add_argument("--timeline", type=float)
    ap.add_argument("--span", type=int, help="first_frame of one span")
    ap.add_argument("--frames", type=int, default=6)
    ap.add_argument("--per-sheet", type=int, default=8)
    ap.add_argument("--cols", type=int, default=4)
    ap.add_argument("--tile", type=int, default=360)
    ap.add_argument("--start", type=int, default=0, help="first span number (spans mode)")
    ap.add_argument("--crop", type=str, help="x0,y0,x1,y1 as fractions of the frame")
    args = ap.parse_args(argv)
    root = (args.bench or bench_root()).resolve()
    frames = list_frames(root / args.folder)
    by_number = {f.number: f for f in frames}
    spans = read_spans(root / "spans" / f"{args.folder}.csv")
    out_dir = private_dir("_sheets", "review", root=root)
    crop = tuple(float(x) for x in args.crop.split(",")) if args.crop else None
    written = []
    if args.spans:
        chosen = list(enumerate(spans))[args.start:]
        for k in range(0, len(chosen), args.per_sheet):
            part = chosen[k:k + args.per_sheet]
            tiles = []
            for n, sp in part:
                inside = [f for f in frames if sp["first_frame"] <= f.number <= sp["last_frame"]
                          and sp["start_ms"] <= f.ms <= sp["end_ms"]]
                mid = inside[len(inside) // 2]
                tiles.append((tile(mid.path, args.tile, crop),
                              f"#{n} {fmt(sp['start_ms'])}-{fmt(sp['end_ms'])} f{sp['first_frame']}"))
            target = out_dir / f"{args.folder}_spans_{part[0][0]:03d}-{part[-1][0]:03d}.jpg"
            sheet(tiles, args.cols).save(target, quality=85)
            written.append(target)
    elif args.timeline:
        step = int(args.timeline * 1000)
        picks, t = [], frames[0].ms
        for f in frames:
            if f.ms >= t:
                picks.append(f)
                t = f.ms + step
        for k in range(0, len(picks), args.per_sheet):
            part = picks[k:k + args.per_sheet]
            tiles = []
            for f in part:
                hit = next((n for n, sp in enumerate(spans) if sp["start_ms"] <= f.ms <= sp["end_ms"]), None)
                tiles.append((tile(f.path, args.tile, crop), f"{fmt(f.ms)} " + (f"#{hit}" if hit is not None else "-")))
            target = out_dir / f"{args.folder}_timeline_{k:04d}.jpg"
            sheet(tiles, args.cols).save(target, quality=85)
            written.append(target)
    elif args.span is not None:
        sp = next(s for s in spans if s["first_frame"] == args.span)
        inside = [f for f in frames if sp["start_ms"] <= f.ms <= sp["end_ms"]]
        n = min(args.frames, len(inside))
        picks = [inside[round(i * (len(inside) - 1) / max(n - 1, 1))] for i in range(n)]
        tiles = [(tile(f.path, args.tile, crop), f"f{f.number} {fmt(f.ms)}") for f in picks]
        target = out_dir / f"{args.folder}_span_{args.span}.jpg"
        sheet(tiles, args.cols).save(target, quality=88)
        written.append(target)
    for w in written:
        print(w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
