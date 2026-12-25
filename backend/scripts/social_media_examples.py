"""Render the example social posts in docs/social-examples/ (example data only).

The "cards" here are plain placeholder pictures drawn by this script and labelled
EXAMPLE: they are not real card art, real stock or real prices. They only show the
layouts. Real posts use Drop Rate's own verified stock picture of the exact printing
(``social_media_store.stock_picture_for_social``).

Usage (repo root): PYTHONPATH=backend python backend/scripts/social_media_examples.py [out_dir]
"""
from __future__ import annotations

import io
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

from app.social_media_render import (CardPicture, RenderSpec, _font, render_feed_image,
                                     render_vertical_video)

PLACEHOLDER_COLOURS = [((54, 120, 190), (230, 240, 250)), ((190, 70, 60), (250, 236, 230)),
                       ((60, 150, 100), (232, 246, 238)), ((130, 80, 170), (240, 233, 248))]


def placeholder_card(index: int, label: str, *, size=(734, 1024)) -> bytes:
    """A plain, clearly labelled placeholder in card proportions (63x88 mm)."""
    edge, fill = PLACEHOLDER_COLOURS[index % len(PLACEHOLDER_COLOURS)]
    image = Image.new('RGB', size, edge)
    draw = ImageDraw.Draw(image)
    w, h = size
    draw.rectangle((28, 28, w - 28, h - 28), fill=fill)
    draw.rectangle((60, 150, w - 60, h * 0.55), fill=edge)
    for y, text, size_px in ((70, label, 52), (h * 0.62, 'EXAMPLE', 96), (h * 0.62 + 120, 'not a real card', 44)):
        font = _font('black', size_px)
        draw.text(((w - font.getlength(text)) / 2, y), text, font=font, fill=(20, 30, 50))
    out = io.BytesIO()
    image.save(out, format='PNG')
    return out.getvalue()


def examples() -> dict[str, RenderSpec]:
    one = CardPicture(image=placeholder_card(0, 'Sample Dragon ex'), name='Sample Dragon ex',
                      number='006/165', set_name='Example Set', language='English', price_text='£42.00')
    jp = CardPicture(image=placeholder_card(1, 'サンプル'), name='サンプルドラゴン ex', number='201/165',
                     set_name='サンプルセット', language='Japanese', price_text='£118.00')
    row = [CardPicture(image=placeholder_card(i, f'Card {i + 1}'), name=f'Example Card {i + 1}',
                       number=f'0{i + 1}2/100', set_name='Example Set', language='English',
                       price_text=f'£{(i + 1) * 7}.50') for i in range(4)]
    return {
        'new-in-stock-one-card': RenderSpec(
            post_type='new_in_stock', headline='Fresh in the case today',
            lines=('Near Mint, checked by hand', 'Exact printing shown', 'Ships tracked from the UK'),
            closing='Example only · not a stock listing', cards=(one,)),
        'chase-card-japanese': RenderSpec(
            post_type='chase_card_spotlight', headline='This week\u2019s chase: サンプルドラゴン ex',
            lines=('Special art rare from the Japanese set', '日本語版のみ'),
            closing='Example only · not a stock listing', cards=(jp,)),
        'weekly-movers-four-cards': RenderSpec(
            post_type='weekly_movers', headline='Four cards that moved this week',
            lines=('Prices are Drop Rate\u2019s own sold data', 'Up to 25 Dec 2026'),
            closing='Example only · not real prices', cards=tuple(row)),
        'collector-know-how-no-card': RenderSpec(
            post_type='collector_know_how', headline='Three checks before you buy a graded card',
            lines=('Look up the certificate number on the grader\u2019s own site',
                   'Compare the label font and hologram with a known slab',
                   'Check the card matches the label: set, number and language'),
            closing='Save this for your next pickup'),
        'community-question-headline-only': RenderSpec(
            post_type='community_question', headline='Which set from 2026 will you still be opening in ten years?',
            closing='Tell us in the comments'),
    }


def main(out_dir: str = 'docs/social-examples') -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for name, spec in examples().items():
        started = time.monotonic()
        (out / f'{name}.jpg').write_bytes(render_feed_image(spec))
        image_s = time.monotonic() - started
        started = time.monotonic()
        video = render_vertical_video(spec)
        (out / f'{name}.mp4').write_bytes(video)
        print(f'{name}: image {image_s:.2f}s, video {time.monotonic() - started:.2f}s, {len(video)} bytes')


if __name__ == '__main__':
    main(*sys.argv[1:])
