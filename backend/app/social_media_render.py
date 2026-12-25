"""Daily social posts: the finished picture and video for one post (docs/SOCIAL_MEDIA_MAKER.md).

Pure functions. No network, no database. They turn written text plus real card pictures
into the two publishable files:

* ``render_feed_image(spec)``     1080x1350 JPEG (sRGB) for the Instagram feed;
* ``render_vertical_video(spec)`` 1080x1920 H.264 MP4 (yuv420p, 30 fps, faststart, closed
  GOP, no edit list, silent 48 kHz AAC track) for Reels, Shorts and TikTok drafts.

Each layout is composed for its own canvas from the same ``RenderSpec``; one finished
composition is never resized or padded into the other (``social_media_specs``).

Rules kept here (CLAUDE.md §9, §10):

* a card picture is shown whole: only scaled (aspect kept, never cropped, recoloured,
  retouched or framed as a slab). An embedded colour profile is converted to sRGB so the
  colours shown are the picture's own;
* no generated imagery of any kind and no music: every pixel is the supplied card picture,
  Drop Rate's own logo, flat brand colours and text in the bundled font;
* text never overflows and is never cut short: if it cannot fit at the minimum size, or a
  character is not in the bundled font, ``RenderError`` says which field;
* the same spec gives byte-identical output (fixed font, fixed layout engine, fixed encoder
  arguments; see ``docs/SOCIAL_MEDIA_MAKER.md`` for exactly what is reproducible).

Every output is checked against ``social_media_specs`` before it is returned, and the MP4 is
probed (container layout, codec, pixel format, size, frame rate, duration, audio).
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import signal
import struct
import subprocess
import tempfile
import threading
import time
import warnings
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .social_media_specs import get_format, validate_exact_dimensions

PostType = Literal[
    'new_in_stock', 'weekly_movers', 'chase_card_spotlight', 'release_radar',
    'collector_know_how', 'community_question', 'behind_the_scenes',
]

FEED_FORMAT = 'instagram_feed_image'
VIDEO_FORMATS = ('instagram_reel', 'youtube_short', 'tiktok_video')
FPS = 30
MIN_VIDEO_SECONDS, MAX_VIDEO_SECONDS = 6.0, 12.0

MAX_PICTURE_BYTES = 8_000_000
MAX_PICTURE_PIXELS = 25_000_000
MIN_PICTURE_SIDE = 200          # shorter side; smaller pictures would be blown up into a blur
MAX_UPSCALE = 3.0               # a picture is never shown more than 3x its own size
MAX_JPEG_BYTES = 8_000_000      # Instagram's image limit
MAX_VIDEO_BYTES = 60_000_000    # far above a 12 s render (~3-6 MB); a runaway encode is refused
ENCODER_TIMEOUT_SECONDS = 45.0
ENCODER_THREADS = 2             # fixed: the thread count is part of what makes x264 output repeatable

# Safe area for Reels / TikTok / Shorts overlays on 1080x1920 (union of the platforms'
# published templates, checked 25 Dec 2026; docs/SOCIAL_MEDIA_MAKER.md): every word and
# every card picture is drawn inside it. Only flat background colour and the decorative
# logo repeat sit outside.
SAFE_LEFT, SAFE_TOP, SAFE_RIGHT, SAFE_BOTTOM = 120, 288, 192, 672
SAFE_BOX = (SAFE_LEFT, SAFE_TOP, 1080 - SAFE_RIGHT, 1920 - SAFE_BOTTOM)   # x0, y0, x1, y1

_APP = Path(__file__).resolve().parent
FONT_FILES = {'bold': _APP / 'fonts' / 'NotoSansJP-Bold.ttf', 'black': _APP / 'fonts' / 'NotoSansJP-Black.ttf'}
LOGO_FILE = _APP / 'static' / 'brand-assets' / 'storefront-logo.png'

# Drop Rate palette (backend/app/static/styles.css --dr-*).
NAVY, NAVY_2, INK = (7, 27, 63), (11, 40, 86), (16, 33, 63)
CREAM, PAPER, LINE = (248, 244, 232), (255, 253, 248), (231, 225, 212)
GOLD, ORANGE, CYAN, MUTED = (255, 200, 61), (255, 138, 43), (34, 223, 242), (96, 104, 120)

POST_LABELS = {
    'new_in_stock': ('NEW IN STOCK', GOLD), 'weekly_movers': ('WEEKLY MOVERS', CYAN),
    'chase_card_spotlight': ('CHASE CARD', ORANGE), 'release_radar': ('RELEASE RADAR', CYAN),
    'collector_know_how': ('COLLECTOR KNOW-HOW', GOLD), 'community_question': ('YOUR CALL', ORANGE),
    'behind_the_scenes': ('BEHIND THE SCENES', CYAN),
}


class RenderError(ValueError):
    """A post that cannot be rendered exactly as written. ``code`` is stable; nothing is returned."""

    def __init__(self, code: str, detail: str = ''):
        self.code, self.detail = code, detail
        super().__init__(f'{code}:{detail}' if detail else code)


def _clean(value: str) -> str:
    text = ' '.join(value.split())
    if any(ord(ch) < 32 or 0x7f <= ord(ch) < 0xa0 for ch in text):
        raise ValueError('control characters are not allowed')
    return text


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


class CardPicture(_Strict):
    """One real card picture (Drop Rate's own verified copy) and what identifies it."""
    image: bytes = Field(min_length=1, max_length=MAX_PICTURE_BYTES, repr=False)
    name: str = Field(min_length=1, max_length=80)
    number: str = Field(default='', max_length=24)
    set_name: str = Field(default='', max_length=80)
    language: str = Field(min_length=1, max_length=24)
    price_text: str | None = Field(default=None, min_length=1, max_length=24)

    @field_validator('name', 'number', 'set_name', 'language', 'price_text')
    @classmethod
    def _text(cls, value):
        if value is None:
            return None
        text = _clean(value)
        if value.strip() and not text:
            raise ValueError('blank')
        return text


class RenderSpec(_Strict):
    post_type: PostType
    headline: str = Field(min_length=1, max_length=90)
    lines: tuple[str, ...] = Field(default=(), max_length=6)
    closing: str = Field(min_length=1, max_length=90)
    cards: tuple[CardPicture, ...] = Field(default=(), max_length=4)

    @field_validator('headline', 'closing')
    @classmethod
    def _one(cls, value: str) -> str:
        text = _clean(value)
        if not text:
            raise ValueError('blank')
        return text

    @field_validator('lines')
    @classmethod
    def _many(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        out = []
        for item in value:
            text = _clean(item)
            if not text or len(text) > 110:
                raise ValueError('each line must be 1-110 characters')
            out.append(text)
        return tuple(out)


# --- fonts and text ---------------------------------------------------------------------

def _cmap_codepoints(data: bytes) -> frozenset[int]:
    """Characters the font really has (cmap format 12, else format 4). No tofu boxes."""
    num_tables = struct.unpack_from('>H', data, 4)[0]
    cmap = None
    for index in range(num_tables):
        tag, _check, offset, _length = struct.unpack_from('>4sIII', data, 12 + 16 * index)
        if tag == b'cmap':
            cmap = offset
    if cmap is None:
        raise RenderError('FONT_INVALID')
    count = struct.unpack_from('>H', data, cmap + 2)[0]
    subtables = {}
    for index in range(count):
        platform, encoding, offset = struct.unpack_from('>HHI', data, cmap + 4 + 8 * index)
        subtables[(platform, encoding)] = cmap + offset
    points: set[int] = set()
    if (3, 10) in subtables:
        base = subtables[(3, 10)]
        if struct.unpack_from('>H', data, base)[0] != 12:
            raise RenderError('FONT_INVALID')
        groups = struct.unpack_from('>I', data, base + 12)[0]
        for index in range(groups):
            start, end, _glyph = struct.unpack_from('>III', data, base + 16 + 12 * index)
            points.update(range(start, end + 1))
        return frozenset(points)
    if (3, 1) not in subtables:
        raise RenderError('FONT_INVALID')
    base = subtables[(3, 1)]
    if struct.unpack_from('>H', data, base)[0] != 4:
        raise RenderError('FONT_INVALID')
    segs = struct.unpack_from('>H', data, base + 6)[0] // 2
    ends = struct.unpack_from(f'>{segs}H', data, base + 14)
    starts = struct.unpack_from(f'>{segs}H', data, base + 16 + 2 * segs)
    deltas = struct.unpack_from(f'>{segs}h', data, base + 16 + 4 * segs)
    range_base = base + 16 + 6 * segs
    offsets = struct.unpack_from(f'>{segs}H', data, range_base)
    for seg in range(segs):
        for point in range(starts[seg], ends[seg] + 1):
            if point == 0xFFFF:
                continue
            if offsets[seg] == 0:
                glyph = (point + deltas[seg]) & 0xFFFF
            else:
                at = range_base + 2 * seg + offsets[seg] + 2 * (point - starts[seg])
                glyph = struct.unpack_from('>H', data, at)[0]
                glyph = (glyph + deltas[seg]) & 0xFFFF if glyph else 0
            if glyph:
                points.add(point)
    return frozenset(points)


@lru_cache(maxsize=1)
def font_coverage() -> frozenset[int]:
    covered = None
    for path in FONT_FILES.values():
        try:
            points = _cmap_codepoints(path.read_bytes())
        except OSError as exc:
            raise RenderError('FONT_MISSING', path.name) from exc
        covered = points if covered is None else covered & points
    return covered


@lru_cache(maxsize=256)
def _font(weight: str, size: int):
    from PIL import ImageFont
    try:
        # BASIC layout on purpose: the result must not depend on whether the host has raqm.
        return ImageFont.truetype(str(FONT_FILES[weight]), size, layout_engine=ImageFont.Layout.BASIC)
    except OSError as exc:
        raise RenderError('FONT_MISSING', FONT_FILES[weight].name) from exc


def _check_characters(field: str, text: str) -> None:
    covered = font_coverage()
    for ch in text:
        if ch != ' ' and ord(ch) not in covered:
            raise RenderError('TEXT_UNSUPPORTED_CHARACTER', f'{field}:U+{ord(ch):04X}')


def _is_cjk(ch: str) -> bool:
    point = ord(ch)
    return (0x3000 <= point <= 0x30FF or 0x3400 <= point <= 0x4DBF or 0x4E00 <= point <= 0x9FFF
            or 0xF900 <= point <= 0xFAFF or 0xFF00 <= point <= 0xFFEF or 0xAC00 <= point <= 0xD7AF)


# Japanese line-break rule (kinsoku): never start a line with these.
_NO_LINE_START = set('、。，．・：；？！ー）」』】〕｝〉》ァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎ)]},.!?:;%')


def _tokens(text: str) -> list[tuple[str, bool]]:
    """(token, space before it). A Latin word is one token; each CJK character is its own."""
    out: list[tuple[str, bool]] = []
    word, space = '', False
    for ch in text:
        if ch == ' ':
            if word:
                out.append((word, space))
                word = ''
            space = True
            continue
        if _is_cjk(ch):
            if word:
                out.append((word, space))
                word, space = '', False
            if ch in _NO_LINE_START and out:
                prev, prev_space = out.pop()
                out.append((prev + ch, prev_space))
            else:
                out.append((ch, space))
            space = False
            continue
        word += ch
    if word:
        out.append((word, space))
    # A separator dot stays at the end of the line before it, never at the start of the next.
    merged: list[tuple[str, bool]] = []
    for token, space in out:
        if token in _SEPARATORS and merged:
            prev, prev_space = merged.pop()
            merged.append((prev + (' ' if space else '') + token, prev_space))
        else:
            merged.append((token, space))
    return merged


_SEPARATORS = {'·', '•', '|', '/', '—', '–'}


def _wrap(text: str, font, width: float) -> list[str]:
    lines: list[str] = []
    line = ''
    for token, space in _tokens(text):
        candidate = (line + (' ' if space and line else '') + token) if line else token
        if font.getlength(candidate) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
        if font.getlength(token) <= width:
            line = token
            continue
        # One word wider than the whole line: break it between characters (never dropped).
        line = ''
        for ch in token:
            if line and font.getlength(line + ch) > width:
                lines.append(line)
                line = ch
            else:
                line += ch
    if line:
        lines.append(line)
    return lines


@dataclass(frozen=True)
class TextBlock:
    lines: tuple[str, ...]
    weight: str
    size: int
    line_height: int

    @property
    def height(self) -> int:
        return self.line_height * len(self.lines)

    @property
    def font(self):
        return _font(self.weight, self.size)

    def width(self) -> int:
        return max((math.ceil(self.font.getlength(line)) for line in self.lines), default=0)


def fit_text(field: str, text: str, *, width: int, height: int, weight: str, max_size: int,
             min_size: int, max_lines: int = 99, spacing: float = 1.22) -> TextBlock:
    """The largest size at which the whole text fits the box; raises when even min_size does not."""
    _check_characters(field, text)
    for size in range(max_size, min_size - 1, -2):
        font = _font(weight, size)
        lines = _wrap(text, font, width)
        line_height = round(size * spacing)
        if len(lines) <= max_lines and line_height * len(lines) <= height and all(
                font.getlength(line) <= width for line in lines):
            return TextBlock(tuple(lines), weight, size, line_height)
    raise RenderError('TEXT_DOES_NOT_FIT', field)


def fit_text_group(field: str, texts: list[str], *, width: int, height: int, gap: int, weight: str,
                   max_size: int, min_size: int, spacing: float = 1.22, pad_y: int = 0) -> list[TextBlock]:
    """Several texts at one shared size (a list of points), all fitting the box together."""
    for text in texts:
        _check_characters(field, text)
    for size in range(max_size, min_size - 1, -2):
        font = _font(weight, size)
        line_height = round(size * spacing)
        blocks = [TextBlock(tuple(_wrap(text, font, width)), weight, size, line_height) for text in texts]
        total = sum(b.height + 2 * pad_y for b in blocks) + gap * max(0, len(blocks) - 1)
        if total <= height:
            return blocks
    raise RenderError('TEXT_DOES_NOT_FIT', field)


def _draw_block(draw, block: TextBlock, x: int, y: int, fill, *, align: str = 'left', width: int = 0) -> None:
    font = block.font
    ascent = font.getmetrics()[0]
    top_pad = round((block.line_height - block.size * 1.0) / 2)
    for index, line in enumerate(block.lines):
        lx = x
        if align == 'center':
            lx = x + round((width - font.getlength(line)) / 2)
        baseline = y + index * block.line_height + top_pad + round(ascent * block.size / (ascent + font.getmetrics()[1]))
        draw.text((lx, baseline), line, font=font, fill=fill, anchor='ls')


# --- pictures ---------------------------------------------------------------------------

def load_card_picture(data: bytes, *, field: str = 'card'):
    """Decode one card picture safely; sRGB, opaque, never cropped. Refuses anything doubtful."""
    from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError

    if not isinstance(data, (bytes, bytearray)) or not data:
        raise RenderError('PICTURE_UNREADABLE', field)
    if len(data) > MAX_PICTURE_BYTES:
        raise RenderError('PICTURE_TOO_LARGE', field)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(bytes(data)), formats=['JPEG', 'PNG', 'WEBP'])
            if image.width * image.height > MAX_PICTURE_PIXELS:
                raise RenderError('PICTURE_TOO_LARGE', field)
            if getattr(image, 'n_frames', 1) != 1:
                raise RenderError('PICTURE_ANIMATED', field)
            image.load()
            image = ImageOps.exif_transpose(image)
            profile = image.info.get('icc_profile')
            if image.mode not in {'RGB', 'RGBA'}:
                image = image.convert('RGBA' if 'transparency' in image.info or image.mode in {'LA', 'PA'} else 'RGB')
            if profile:
                if len(profile) > 1_000_000:
                    raise RenderError('PICTURE_COLOUR_PROFILE_INVALID', field)
                try:
                    source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
                    image = ImageCms.profileToProfile(image, source, ImageCms.createProfile('sRGB'),
                                                      renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
                                                      outputMode=image.mode)
                except (ImageCms.PyCMSError, OSError, ValueError, TypeError) as exc:
                    raise RenderError('PICTURE_COLOUR_PROFILE_INVALID', field) from exc
    except RenderError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, TypeError, SyntaxError, EOFError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise RenderError('PICTURE_UNREADABLE', field) from exc
    if min(image.size) < MIN_PICTURE_SIDE:
        raise RenderError('PICTURE_TOO_SMALL', field)
    ratio = image.width / image.height
    if not 0.4 <= ratio <= 2.5:
        raise RenderError('PICTURE_SHAPE_UNSUPPORTED', field)
    if image.mode == 'RGBA':
        # Rounded card corners are transparent in some stock pictures: show them on white.
        backing = Image.new('RGB', image.size, (255, 255, 255))
        backing.paste(image, mask=image.getchannel('A'))
        image = backing
    return image.convert('RGB')


def _fit_size(size: tuple[int, int], box_w: int, box_h: int) -> tuple[int, int]:
    width, height = size
    scale = min(box_w / width, box_h / height, MAX_UPSCALE)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _card_layer(picture, box_w: int, box_h: int, *, outline: int = 4, shadow: int = 18):
    """The card scaled to fit (never cropped), a navy keyline and a soft shadow, as RGBA."""
    from PIL import Image, ImageDraw, ImageFilter

    width, height = _fit_size(picture.size, box_w - 2 * (outline + shadow), box_h - 2 * (outline + shadow))
    card = picture.resize((width, height), Image.Resampling.LANCZOS)
    pad = outline + shadow
    layer = Image.new('RGBA', (width + 2 * pad, height + 2 * pad), (0, 0, 0, 0))
    shade = Image.new('L', layer.size, 0)
    ImageDraw.Draw(shade).rectangle((pad - outline + 6, pad - outline + 10, pad + width + outline + 6,
                                     pad + height + outline + 10), fill=120)
    shade = shade.filter(ImageFilter.GaussianBlur(shadow / 2))
    layer.paste((7, 27, 63, 255), mask=shade)
    ImageDraw.Draw(layer).rectangle((pad - outline, pad - outline, pad + width + outline - 1,
                                     pad + height + outline - 1), fill=NAVY + (255,))
    layer.paste(card, (pad, pad))
    return layer


@lru_cache(maxsize=8)
def _logo(height: int):
    from PIL import Image
    with Image.open(LOGO_FILE) as image:
        logo = image.convert('RGBA')
    width = round(logo.width * height / logo.height)
    return logo.resize((width, height), Image.Resampling.LANCZOS)


def _pill(text: str, colour, *, size: int, text_colour=NAVY, pad_x: int = 26, pad_y: int = 12):
    from PIL import Image, ImageDraw
    _check_characters('label', text)
    font = _font('black', size)
    width = math.ceil(font.getlength(text)) + 2 * pad_x
    height = round(size * 1.25) + 2 * pad_y
    layer = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=height // 2, fill=colour + (255,))
    block = TextBlock((text,), 'black', size, round(size * 1.25))
    _draw_block(draw, block, pad_x, pad_y, text_colour)
    return layer


def _card_details(card: CardPicture) -> str:
    parts = [card.set_name, f'#{card.number}' if card.number else '', card.language]
    return ' · '.join(part for part in parts if part)


# --- the feed picture -------------------------------------------------------------------

FEED_W, FEED_H, FEED_M = 1080, 1350, 64
FEED_HEADER, FEED_FOOTER = 196, 132


def _feed_frame(spec: RenderSpec):
    from PIL import Image, ImageDraw

    label, accent = POST_LABELS[spec.post_type]
    canvas = Image.new('RGB', (FEED_W, FEED_H), CREAM)
    draw = ImageDraw.Draw(canvas)
    # Header: navy band, logo, post-type pill, a bold accent slash.
    draw.rectangle((0, 0, FEED_W, FEED_HEADER), fill=NAVY)
    draw.polygon([(FEED_W - 250, 0), (FEED_W, 0), (FEED_W, FEED_HEADER), (FEED_W - 360, FEED_HEADER)], fill=NAVY_2)
    draw.rectangle((0, FEED_HEADER, FEED_W, FEED_HEADER + 10), fill=accent)
    logo = _logo(160)
    canvas.paste(logo, (FEED_M - 10, 18), logo)
    pill = _pill(label, accent, size=34)
    canvas.paste(pill, (FEED_W - FEED_M - pill.width, (FEED_HEADER - pill.height) // 2), pill)
    # Footer: the closing line.
    top_footer = FEED_H - FEED_FOOTER
    draw.rectangle((0, top_footer, FEED_W, FEED_H), fill=NAVY)
    draw.rectangle((0, top_footer - 10, FEED_W, top_footer), fill=accent)
    closing = fit_text('closing', spec.closing, width=FEED_W - 2 * FEED_M - 40, height=FEED_FOOTER - 28,
                       weight='black', max_size=46, min_size=26, max_lines=2)
    draw.rectangle((FEED_M, top_footer + 30, FEED_M + 10, FEED_H - 30), fill=accent)
    _draw_block(draw, closing, FEED_M + 34, top_footer + (FEED_FOOTER - closing.height) // 2, CREAM)

    area_top, area_bottom = FEED_HEADER + 10 + 36, top_footer - 10 - 34
    width = FEED_W - 2 * FEED_M
    cards = [load_card_picture(card.image, field=f'cards[{i}]') for i, card in enumerate(spec.cards)]

    if not cards and not spec.lines:
        block = fit_text('headline', spec.headline, width=width, height=area_bottom - area_top,
                         weight='black', max_size=120, min_size=56, max_lines=6, spacing=1.15)
        y = area_top + (area_bottom - area_top - block.height - 46) // 2
        _draw_block(draw, block, FEED_M, y, NAVY)
        draw.rectangle((FEED_M, y + block.height + 32, FEED_M + 180, y + block.height + 46), fill=accent)
        return canvas

    head = fit_text('headline', spec.headline, width=width, height=230 if not cards else 196,
                    weight='black', max_size=84 if not cards else 76, min_size=44, max_lines=3, spacing=1.14)
    _draw_block(draw, head, FEED_M, area_top, NAVY)
    body_top = area_top + head.height + 30
    body_h = area_bottom - body_top

    if not cards:
        _feed_numbered(canvas, spec.lines, accent, FEED_M, body_top, width, body_h)
    elif len(cards) == 1:
        _feed_one_card(canvas, spec, cards[0], accent, body_top, body_h)
    else:
        _feed_card_row(canvas, spec, cards, accent, body_top, body_h)
    return canvas


def _feed_numbered(canvas, lines, accent, x, y, width, height, *, max_size=44, min_size=26):
    """Each point on its own paper panel with a big accent number: deliberate without a picture."""
    from PIL import ImageDraw
    draw = ImageDraw.Draw(canvas)
    badge, gap, pad = 76, 20, 22
    blocks = fit_text_group('lines', list(lines), width=width - badge - 3 * pad, height=height, gap=gap,
                            weight='bold', max_size=max_size, min_size=min_size, pad_y=pad)
    heights = [max(b.height + 2 * pad, badge + 2 * pad - 12) for b in blocks]
    total = sum(heights) + gap * (len(blocks) - 1)
    if total > height:
        raise RenderError('TEXT_DOES_NOT_FIT', 'lines')
    cy = y + (height - total) // 2
    for index, (block, panel_h) in enumerate(zip(blocks, heights)):
        draw.rounded_rectangle((x, cy, x + width, cy + panel_h), radius=22, fill=PAPER, outline=LINE, width=2)
        bx, by = x + pad, cy + (panel_h - badge) // 2
        draw.rounded_rectangle((bx, by, bx + badge, by + badge), radius=18, fill=accent)
        number = TextBlock((str(index + 1),), 'black', 48, 60)
        _draw_block(draw, number, bx, by + (badge - 60) // 2, NAVY, align='center', width=badge)
        _draw_block(draw, block, bx + badge + pad, cy + (panel_h - block.height) // 2, INK)
        cy += panel_h + gap


def _bullets(canvas, blocks, accent, x, y, gap):
    from PIL import ImageDraw
    draw = ImageDraw.Draw(canvas)
    for block in blocks:
        square = max(10, block.size // 2)
        top = y + (block.line_height - square) // 2
        draw.rectangle((x, top, x + square, top + square), fill=accent)
        _draw_block(draw, block, x + square + 18, y, INK)
        y += block.height + gap
    return y


def _feed_one_card(canvas, spec, picture, accent, top, height):
    from PIL import ImageDraw
    card = spec.cards[0]
    left_w = 580
    layer = _card_layer(picture, left_w, height)
    canvas.paste(layer, (FEED_M - 22, top - 22 + max(0, (height - layer.height) // 2) // 3), layer)
    draw = ImageDraw.Draw(canvas)
    x = FEED_M + left_w - 4
    width = FEED_W - FEED_M - x
    y = top - 6
    name = fit_text('cards[0].name', card.name, width=width, height=190, weight='black', max_size=50,
                    min_size=28, max_lines=4, spacing=1.12)
    _draw_block(draw, name, x, y, NAVY)
    y += name.height + 10
    details = _card_details(card)
    if details:
        info = fit_text('cards[0].details', details, width=width, height=120, weight='bold', max_size=30,
                        min_size=20, max_lines=3)
        _draw_block(draw, info, x, y, MUTED)
        y += info.height + 18
    if card.price_text:
        pill = _pill(card.price_text, accent, size=40)
        if pill.width > width:
            raise RenderError('TEXT_DOES_NOT_FIT', 'cards[0].price_text')
        canvas.paste(pill, (x, y), pill)
        y += pill.height + 26
    if spec.lines:
        draw.rectangle((x, y, x + width, y + 3), fill=LINE)
        y += 24
        blocks = fit_text_group('lines', list(spec.lines), width=width - 36, height=top + height - y, gap=14,
                                weight='bold', max_size=30, min_size=20)
        _bullets(canvas, blocks, accent, x, y, 14)


def _feed_card_row(canvas, spec, pictures, accent, top, height):
    from PIL import ImageDraw
    draw = ImageDraw.Draw(canvas)
    count = len(pictures)
    gap = 22
    col_w = (FEED_W - 2 * FEED_M - gap * (count - 1)) // count
    name_max, info_max = (32, 24) if count == 2 else (26, 20)
    names = [fit_text(f'cards[{i}].name', c.name, width=col_w, height=140, weight='black', max_size=name_max,
                      min_size=18, max_lines=3, spacing=1.12) for i, c in enumerate(spec.cards)]
    infos = [fit_text(f'cards[{i}].details', _card_details(c), width=col_w, height=110, weight='bold',
                      max_size=info_max, min_size=16, max_lines=3) if _card_details(c) else None
             for i, c in enumerate(spec.cards)]
    prices = [_pill(c.price_text, accent, size=30 if count == 2 else 24, pad_x=18, pad_y=8) if c.price_text else None
              for c in spec.cards]
    for index, pill in enumerate(prices):
        if pill is not None and pill.width > col_w:
            raise RenderError('TEXT_DOES_NOT_FIT', f'cards[{index}].price_text')
    caption_h = max(n.height + (i.height + 6 if i else 0) + (p.height + 12 if p else 0)
                    for n, i, p in zip(names, infos, prices)) + 16
    lines_h_needed = 0
    blocks = []
    if spec.lines:
        # Give the cards as much height as the points leave at a comfortable size.
        for size_floor in (26, 20):
            for card_h in range(min(round(col_w * 1.45), height - caption_h), 199, -10):
                room = height - caption_h - card_h - 24
                try:
                    blocks = fit_text_group('lines', list(spec.lines), width=FEED_W - 2 * FEED_M - 34, height=room,
                                            gap=10, weight='bold', max_size=30, min_size=size_floor)
                    lines_h_needed = room
                    break
                except RenderError:
                    continue
            if blocks:
                break
        if not blocks:
            raise RenderError('TEXT_DOES_NOT_FIT', 'lines')
        card_h = height - caption_h - lines_h_needed - 24
    else:
        card_h = min(round(col_w * 1.45), height - caption_h)
    if card_h < 200:
        raise RenderError('TEXT_DOES_NOT_FIT', 'cards')
    used = card_h + caption_h + ((24 + sum(b.height for b in blocks) + 10 * (len(blocks) - 1)) if blocks else 0)
    top += max(0, (height - used) // 2)
    for index, picture in enumerate(pictures):
        x = FEED_M + index * (col_w + gap)
        layer = _card_layer(picture, col_w + 24, card_h, outline=3, shadow=12)
        canvas.paste(layer, (x - 12 + (col_w + 24 - layer.width) // 2, top + card_h - layer.height), layer)
        y = top + card_h + 12
        _draw_block(draw, names[index], x, y, NAVY)
        y += names[index].height
        if infos[index]:
            y += 6
            _draw_block(draw, infos[index], x, y, MUTED)
            y += infos[index].height
        if prices[index] is not None:
            y += 12
            canvas.paste(prices[index], (x, y), prices[index])
    if blocks:
        y = top + card_h + caption_h + 24
        _bullets(canvas, blocks, accent, FEED_M, y, 10)


_SRGB_ICC: bytes | None = None


def srgb_icc_profile() -> bytes:
    """A standard sRGB profile with a fixed date, so embedding it keeps output byte-identical."""
    global _SRGB_ICC
    if _SRGB_ICC is None:
        from PIL import ImageCms
        data = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes())
        data[24:36] = struct.pack('>6H', 2026, 1, 1, 0, 0, 0)
        data[84:100] = bytes(16)      # profile ID: none (allowed by ICC v4 when zero)
        _SRGB_ICC = bytes(data)
    return _SRGB_ICC


def render_feed_image(spec: RenderSpec) -> bytes:
    """The 1080x1350 Instagram feed JPEG for this post (baseline, 4:4:4, sRGB tagged)."""
    from PIL import Image

    if not isinstance(spec, RenderSpec):
        raise RenderError('SPEC_INVALID')
    frame = _feed_frame(spec)
    out = io.BytesIO()
    frame.save(out, format='JPEG', quality=92, subsampling=0, optimize=True, progressive=False,
               icc_profile=srgb_icc_profile(), dpi=(72, 72))
    data = out.getvalue()
    if len(data) > MAX_JPEG_BYTES:
        raise RenderError('OUTPUT_TOO_LARGE', FEED_FORMAT)
    with Image.open(io.BytesIO(data), formats=['JPEG']) as check:
        validate_exact_dimensions(FEED_FORMAT, width=check.width, height=check.height)
        if check.mode != 'RGB':
            raise RenderError('OUTPUT_INVALID', 'mode')
    return data


# --- the vertical video -----------------------------------------------------------------

VID_W, VID_H = 1080, 1920
FADE_FRAMES = 6


def _ease(t: float) -> float:
    t = min(1.0, max(0.0, t))
    return 1 - (1 - t) ** 3


@dataclass
class _Layer:
    image: object          # RGBA
    x: int
    y: int
    start: float           # seconds into the scene
    fade: float = 0.35
    rise: int = 28         # slides up this many px while fading in


class _Scene:
    def __init__(self, background, frames: int):
        self.background = background
        self.frames = frames
        self.layers: list[_Layer] = []
        self.card = None            # (RGBA layer, centre x, centre y, scale from, scale to)
        self._alpha_cache: dict = {}
        self._still = None

    def add(self, image, x, y, start, **kw):
        self.layers.append(_Layer(image, x, y, start, **kw))

    def _faded(self, layer: _Layer, amount: float):
        step = min(16, max(0, round(amount * 16)))
        key = (id(layer), step)
        mask = self._alpha_cache.get(key)
        if mask is None:
            alpha = layer.image.getchannel('A')
            mask = alpha if step == 16 else alpha.point([v * step // 16 for v in range(256)])
            self._alpha_cache[key] = mask
        return mask

    def settled(self, t: float) -> bool:
        return self.card is None and all(t >= layer.start + layer.fade for layer in self.layers)

    def frame(self, index: int):
        from PIL import Image
        t = index / FPS
        if self.settled(t):
            # Nothing moves any more: every remaining frame of this scene is the same picture.
            if self._still is None:
                self._still = self._draw(t)
            return self._still
        return self._draw(t)

    def _draw(self, t: float):
        from PIL import Image
        index = round(t * FPS)
        image = self.background.copy()
        if self.card is not None:
            layer, cx, cy, s0, s1, start = self.card
            progress = min(1.0, max(0.0, index / max(1, self.frames - 1)))
            scale = s0 + (s1 - s0) * progress     # linear: a slow, steady push-in
            factor = s1 / scale
            w, h = layer.size
            matrix = (factor, 0, w / 2 - factor * w / 2, 0, factor, h / 2 - factor * h / 2)
            moved = layer.transform((w, h), Image.Transform.AFFINE, matrix, resample=Image.Resampling.BICUBIC)
            amount = _ease((t - start) / 0.3)
            if amount > 0:
                alpha = moved.getchannel('A')
                if amount < 1:
                    step = round(amount * 16)
                    alpha = alpha.point([v * step // 16 for v in range(256)])
                image.paste(moved, (cx - w // 2, cy - h // 2), alpha)
        for layer in self.layers:
            amount = _ease((t - layer.start) / layer.fade) if layer.fade else (1.0 if t >= layer.start else 0.0)
            if amount <= 0:
                continue
            offset = round(layer.rise * (1 - amount))
            image.paste(layer.image, (layer.x, layer.y + offset), self._faded(layer, amount))
        return image


def _text_layer(block: TextBlock, colour, *, width: int | None = None, align: str = 'left'):
    from PIL import Image, ImageDraw
    w = width or block.width() + 4
    layer = Image.new('RGBA', (w, block.height + 8), (0, 0, 0, 0))
    _draw_block(ImageDraw.Draw(layer), block, 0, 0, colour + (255,), align=align, width=w)
    return layer


def _video_background(colour, accent, *, dark: bool):
    """Flat brand colour, accent bands and the logo repeat below the safe area (decoration only)."""
    from PIL import Image, ImageDraw
    image = Image.new('RGB', (VID_W, VID_H), colour)
    draw = ImageDraw.Draw(image)
    second = NAVY_2 if dark else PAPER
    draw.polygon([(0, 0), (VID_W, 0), (VID_W, 150), (0, 250)], fill=second)
    draw.polygon([(0, 250), (VID_W, 150), (VID_W, 166), (0, 266)], fill=accent)
    draw.polygon([(0, VID_H - 260), (VID_W, VID_H - 380), (VID_W, VID_H), (0, VID_H)], fill=second)
    draw.polygon([(0, VID_H - 276), (VID_W, VID_H - 396), (VID_W, VID_H - 380), (0, VID_H - 260)], fill=accent)
    return image


def _durations(spec: RenderSpec) -> dict[str, int]:
    """Frames per scene: 6-12 s in total, card scenes shortened first, never below 1.3 s each."""
    intro, outro = 1.8, 1.7
    count, n_lines = len(spec.cards), len(spec.lines)
    interval, hold = 0.45, 1.4
    lines = (0.4 + n_lines * interval + hold) if n_lines else 0.0
    per_card = 2.6
    if count:
        room = MAX_VIDEO_SECONDS - intro - outro - lines
        if room / count < 1.3:
            intro, outro, interval, hold = 1.6, 1.5, 0.3, 1.0
            lines = (0.4 + n_lines * interval + hold) if n_lines else 0.0
            room = MAX_VIDEO_SECONDS - intro - outro - lines
        per_card = min(2.6, room / count)
        if per_card < 1.3:
            raise RenderError('VIDEO_TOO_LONG')
    total = intro + outro + lines + per_card * count
    if total < MIN_VIDEO_SECONDS:
        extra = MIN_VIDEO_SECONDS - total
        if lines:
            hold += extra / 2
            lines += extra / 2
            intro += extra / 4
            outro += extra / 4
        else:
            intro += extra / 2
            outro += extra / 2
    frames = {'intro': round(intro * FPS), 'outro': round(outro * FPS),
              'lines': round(lines * FPS), 'card': math.floor(per_card * FPS) if count else 0,
              'interval': round(interval * FPS)}
    return frames


def _build_scenes(spec: RenderSpec) -> list[_Scene]:
    label, accent = POST_LABELS[spec.post_type]
    x0, y0, x1, y1 = SAFE_BOX
    safe_w, safe_h = x1 - x0, y1 - y0
    frames = _durations(spec)
    pictures = [load_card_picture(card.image, field=f'cards[{i}]') for i, card in enumerate(spec.cards)]
    scenes: list[_Scene] = []

    # 1. Intro: logo, post type, headline lines in turn.
    intro = _Scene(_video_background(NAVY, accent, dark=True), frames['intro'])
    logo = _logo(230)
    intro.add(logo, (VID_W - logo.width) // 2, y0, 0.0, fade=0.4, rise=0)
    pill = _pill(label, accent, size=40)
    intro.add(pill, (VID_W - pill.width) // 2, y0 + 250, 0.2)
    head = fit_text('headline', spec.headline, width=safe_w, height=safe_h - 250 - pill.height - 40,
                    weight='black', max_size=100, min_size=52, max_lines=6, spacing=1.12)
    top = y0 + 250 + pill.height + 40 + (safe_h - 250 - pill.height - 40 - head.height) // 2
    for index, line in enumerate(head.lines):
        one = TextBlock((line,), head.weight, head.size, head.line_height)
        intro.add(_text_layer(one, CREAM, width=safe_w, align='center'), x0, top + index * head.line_height,
                  0.45 + 0.18 * index)
    scenes.append(intro)

    # 2. One scene per card: slow push-in, identifying details underneath.
    for index, (card, picture) in enumerate(zip(spec.cards, pictures)):
        scene = _Scene(_video_background(CREAM, accent, dark=False), frames['card'])
        name = fit_text(f'cards[{index}].name', card.name, width=safe_w, height=150, weight='black',
                        max_size=58, min_size=32, max_lines=2, spacing=1.1)
        details = _card_details(card)
        info = fit_text(f'cards[{index}].details', details, width=safe_w, height=100, weight='bold',
                        max_size=36, min_size=24, max_lines=2) if details else None
        price = _pill(card.price_text, accent, size=46) if card.price_text else None
        if price is not None and price.width > safe_w:
            raise RenderError('TEXT_DOES_NOT_FIT', f'cards[{index}].price_text')
        caption_h = name.height + (info.height + 8 if info else 0) + (price.height + 18 if price else 0)
        box_h = safe_h - caption_h - 30
        if box_h < 360:
            raise RenderError('TEXT_DOES_NOT_FIT', f'cards[{index}]')
        grow = 1.07
        layer = _card_layer(picture, round(safe_w * grow), round(box_h * grow), outline=5, shadow=20)
        # Scale 1/grow .. 1: the card starts inside the safe box and ends exactly filling it.
        scene.card = (layer, VID_W // 2 - (SAFE_RIGHT - SAFE_LEFT) // 2, y0 + box_h // 2, 1 / grow, 1.0, 0.0)
        y = y0 + box_h + 30
        scene.add(_text_layer(name, NAVY, width=safe_w, align='center'), x0, y, 0.25)
        y += name.height
        if info:
            y += 8
            scene.add(_text_layer(info, MUTED, width=safe_w, align='center'), x0, y, 0.4)
            y += info.height
        if price is not None:
            y += 18
            scene.add(price, x0 + (safe_w - price.width) // 2, y, 0.55)
        scenes.append(scene)

    # 3. The points, one after another.
    if spec.lines:
        scene = _Scene(_video_background(CREAM, accent, dark=False), frames['lines'])
        small = _pill(label, accent, size=32)
        scene.add(small, x0, y0, 0.0, rise=0, fade=0.2)
        from PIL import Image, ImageDraw
        badge, gap, pad = 70, 18, 20
        area_top = y0 + small.height + 30
        blocks = fit_text_group('lines', list(spec.lines), width=safe_w - badge - 3 * pad, height=y1 - area_top,
                                gap=gap, weight='bold', max_size=48, min_size=28, pad_y=pad)
        heights = [max(b.height + 2 * pad, badge + 2 * pad - 10) for b in blocks]
        total = sum(heights) + gap * (len(blocks) - 1)
        if total > y1 - area_top:
            raise RenderError('TEXT_DOES_NOT_FIT', 'lines')
        y = area_top + (y1 - area_top - total) // 2
        for index, (block, panel_h) in enumerate(zip(blocks, heights)):
            panel = Image.new('RGBA', (safe_w, panel_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(panel)
            draw.rounded_rectangle((0, 0, safe_w - 1, panel_h - 1), radius=22, fill=PAPER + (255,),
                                   outline=LINE + (255,), width=2)
            by = (panel_h - badge) // 2
            draw.rounded_rectangle((pad, by, pad + badge, by + badge), radius=18, fill=accent + (255,))
            _draw_block(draw, TextBlock((str(index + 1),), 'black', 44, 56), pad, by + (badge - 56) // 2,
                        NAVY + (255,), align='center', width=badge)
            _draw_block(draw, block, pad + badge + pad, (panel_h - block.height) // 2, INK + (255,))
            scene.add(panel, x0, y, 0.4 + index * frames['interval'] / FPS, fade=0.3, rise=36)
            y += panel_h + gap
        scenes.append(scene)

    # 4. Outro: the closing line and the logo.
    outro = _Scene(_video_background(NAVY, accent, dark=True), frames['outro'])
    closing = fit_text('closing', spec.closing, width=safe_w, height=safe_h - 300, weight='black',
                       max_size=84, min_size=44, max_lines=5, spacing=1.12)
    logo = _logo(200)
    block_h = closing.height + 60 + logo.height
    top = y0 + (safe_h - block_h) // 2
    outro.add(_text_layer(closing, CREAM, width=safe_w, align='center'), x0, top, 0.1)
    outro.add(logo, (VID_W - logo.width) // 2, top + closing.height + 60, 0.4, rise=0)
    scenes.append(outro)
    return scenes


def iter_video_frames(spec: RenderSpec, scenes: list[_Scene] | None = None):
    """Every frame (RGB 1080x1920) in order; a short cross-fade joins the scenes."""
    from PIL import Image
    previous = None
    for scene in scenes if scenes is not None else _build_scenes(spec):
        for index in range(scene.frames):
            frame = scene.frame(index)
            if previous is not None and index < FADE_FRAMES:
                frame = Image.blend(previous, frame, (index + 1) / (FADE_FRAMES + 1))
            yield frame
        previous = scene.frame(scene.frames - 1)


def video_frame_count(spec: RenderSpec) -> int:
    frames = _durations(spec)
    return (frames['intro'] + frames['outro'] + frames['lines'] + frames['card'] * len(spec.cards))


# --- the encoder ------------------------------------------------------------------------

def find_encoder() -> str:
    """The pinned ffmpeg binary shipped by the ``imageio-ffmpeg`` package (never a PATH lookup)."""
    try:
        import imageio_ffmpeg
    except ImportError as exc:
        raise RenderError('ENCODER_MISSING', 'imageio-ffmpeg not installed') from exc
    folder = Path(imageio_ffmpeg.__file__).resolve().parent / 'binaries'
    found = sorted(p for p in folder.glob('ffmpeg-*') if p.is_file() and not p.name.endswith('.md'))
    if len(found) != 1 or not os.access(found[0], os.X_OK):
        raise RenderError('ENCODER_MISSING', 'no single executable ffmpeg in imageio-ffmpeg')
    return str(found[0])


def encoder_arguments(binary: str, output: str, *, frames: int) -> list[str]:
    """The one fixed argument list. Nothing from a post ever reaches it except the frame count."""
    seconds = f'{frames / FPS:.6f}'
    return [
        binary, '-hide_banner', '-nostdin', '-nostats', '-loglevel', 'error', '-y',
        '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-video_size', f'{VID_W}x{VID_H}', '-framerate', str(FPS),
        '-i', 'pipe:0',
        '-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000',
        '-map', '0:v:0', '-map', '1:a:0', '-t', seconds,
        '-vf', 'scale=in_range=full:out_range=tv:out_color_matrix=bt709,format=yuv420p',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '19', '-profile:v', 'high', '-level:v', '4.0',
        '-pix_fmt', 'yuv420p', '-r', str(FPS), '-g', str(FPS), '-keyint_min', str(FPS), '-sc_threshold', '0',
        '-x264-params', f'open-gop=0:threads={ENCODER_THREADS}:lookahead-threads=1',
        '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv',
        '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2',
        '-map_metadata', '-1', '-map_chapters', '-1', '-fflags', '+bitexact', '-flags:v', '+bitexact',
        '-flags:a', '+bitexact', '-threads', str(ENCODER_THREADS), '-filter_threads', '1',
        # Interleave strictly by timestamp, never by when packets happen to arrive (the silent
        # audio is ready long before the piped frames): keeps the file layout repeatable.
        '-max_interleave_delta', '0',
        '-movflags', '+faststart', '-use_editlist', '0', '-brand', 'mp42',
        '-f', 'mp4', output,
    ]


def run_encoder(frames, frame_count: int, *, binary: str | None = None,
                timeout_seconds: float = ENCODER_TIMEOUT_SECONDS) -> bytes:
    """Pipe RGB frames to ffmpeg (no shell, fixed arguments, hard deadline, output size cap)."""
    binary = binary or find_encoder()
    if not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        raise RenderError('ENCODER_MISSING', 'binary not executable')
    deadline = time.monotonic() + timeout_seconds
    with tempfile.TemporaryDirectory(prefix='dr-social-') as work:
        output = os.path.join(work, 'out.mp4')
        log_path = os.path.join(work, 'encoder.log')
        with open(log_path, 'wb') as log:
            try:
                process = subprocess.Popen(encoder_arguments(binary, output, frames=frame_count),
                                           stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log,
                                           shell=False, close_fds=True, cwd=work, start_new_session=True,
                                           env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
            except OSError as exc:
                raise RenderError('ENCODER_MISSING', type(exc).__name__) from exc
            timed_out = threading.Event()

            def _stop():
                # The whole process group: nothing it started may keep the pipe open.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

            def _kill():
                timed_out.set()
                _stop()

            watchdog = threading.Timer(max(0.01, deadline - time.monotonic()), _kill)
            watchdog.daemon = True
            watchdog.start()
            try:
                written = 0
                try:
                    for frame in frames:
                        if timed_out.is_set() or time.monotonic() > deadline:
                            raise RenderError('ENCODER_TIMEOUT')
                        if frame.size != (VID_W, VID_H) or frame.mode != 'RGB':
                            raise RenderError('FRAME_INVALID')
                        process.stdin.write(frame.tobytes())
                        written += 1
                    process.stdin.close()
                except (BrokenPipeError, ValueError, OSError) as exc:
                    if timed_out.is_set():
                        raise RenderError('ENCODER_TIMEOUT') from exc
                    _stop()
                    process.wait()
                    raise RenderError('ENCODER_FAILED', 'encoder stopped reading') from exc
                if written != frame_count:
                    _stop()
                    raise RenderError('FRAME_COUNT_MISMATCH', f'{written}/{frame_count}')
                try:
                    code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as exc:
                    _stop()
                    process.wait()
                    raise RenderError('ENCODER_TIMEOUT') from exc
            except BaseException:
                _stop()
                process.wait()
                raise
            finally:
                watchdog.cancel()
        if timed_out.is_set():
            raise RenderError('ENCODER_TIMEOUT')
        if code != 0:
            raise RenderError('ENCODER_FAILED', f'exit {code}')
        try:
            size = os.path.getsize(output)
        except OSError as exc:
            raise RenderError('ENCODER_FAILED', 'no output') from exc
        if size <= 0:
            raise RenderError('ENCODER_FAILED', 'empty output')
        if size > MAX_VIDEO_BYTES:
            raise RenderError('OUTPUT_TOO_LARGE', 'video')
        with open(output, 'rb') as handle:
            return handle.read(MAX_VIDEO_BYTES + 1)


def render_vertical_video(spec: RenderSpec, *, encoder: str | None = None,
                          timeout_seconds: float = ENCODER_TIMEOUT_SECONDS) -> bytes:
    """The 1080x1920 MP4 for Reels, Shorts and TikTok drafts; probed before it is returned."""
    if not isinstance(spec, RenderSpec):
        raise RenderError('SPEC_INVALID')
    count = video_frame_count(spec)
    # Lay out every scene first: a text or picture problem is raised before ffmpeg starts.
    scenes = _build_scenes(spec)
    data = run_encoder(iter_video_frames(spec, scenes), count, binary=encoder, timeout_seconds=timeout_seconds)
    probe = probe_mp4(data)
    for key in VIDEO_FORMATS:
        validate_exact_dimensions(key, width=probe.width, height=probe.height)
    expected_ms = round(count * 1000 / FPS)
    if abs(probe.duration_ms - expected_ms) > 100:
        raise RenderError('VIDEO_PROBE_FAILED', f'duration {probe.duration_ms}ms, expected {expected_ms}ms')
    return data


# --- MP4 probe --------------------------------------------------------------------------

@dataclass(frozen=True)
class VideoProbe:
    width: int
    height: int
    duration_ms: int
    fps: float
    frames: int
    video_codec: str          # 'avc1'
    profile: str              # 'high'
    chroma: str               # '4:2:0'
    bit_depth: int
    audio_codec: str | None   # 'mp4a'
    audio_rate: int | None
    audio_channels: int | None
    faststart: bool
    edit_lists: bool
    file_duration_ms: int = 0         # the longest track (the silent AAC track ends up to ~0.1 s later)
    audio_duration_ms: int | None = None


def _boxes(data: bytes, start: int, end: int):
    offset = start
    while offset + 8 <= end:
        size, kind = struct.unpack_from('>I4s', data, offset)
        header = 8
        if size == 1:
            if offset + 16 > end:
                raise RenderError('VIDEO_PROBE_FAILED', 'truncated box')
            size = struct.unpack_from('>Q', data, offset + 8)[0]
            header = 16
        elif size == 0:
            size = end - offset
        if size < header or offset + size > end:
            raise RenderError('VIDEO_PROBE_FAILED', 'bad box size')
        yield kind.decode('latin-1'), offset + header, offset + size
        offset += size


def _child(data, start, end, kind):
    for name, body, stop in _boxes(data, start, end):
        if name == kind:
            return body, stop
    return None


class _Bits:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def bit(self) -> int:
        if self.pos >= len(self.data) * 8:
            raise RenderError('VIDEO_PROBE_FAILED', 'sps truncated')
        value = (self.data[self.pos // 8] >> (7 - self.pos % 8)) & 1
        self.pos += 1
        return value

    def bits(self, n: int) -> int:
        value = 0
        for _ in range(n):
            value = value << 1 | self.bit()
        return value

    def ue(self) -> int:
        zeros = 0
        while self.bit() == 0:
            zeros += 1
            if zeros > 31:
                raise RenderError('VIDEO_PROBE_FAILED', 'sps invalid')
        return (1 << zeros) - 1 + self.bits(zeros)


def _sps_chroma(sps: bytes) -> tuple[int, int, int]:
    """(profile_idc, chroma_format_idc, luma bit depth) from an H.264 SPS NAL unit."""
    raw = bytearray()
    zeros = 0
    for byte in sps[1:]:
        if zeros >= 2 and byte == 3:
            zeros = 0
            continue
        raw.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    bits = _Bits(bytes(raw))
    profile = bits.bits(8)
    bits.bits(16)              # constraint flags, level
    bits.ue()                  # seq_parameter_set_id
    chroma, depth = 1, 8
    if profile in {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}:
        chroma = bits.ue()
        if chroma == 3:
            bits.bit()
        depth = bits.ue() + 8
        bits.ue()
    return profile, chroma, depth


def probe_mp4(data: bytes) -> VideoProbe:
    """Read the finished MP4's own boxes: refuse anything that is not what Instagram expects."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 64:
        raise RenderError('VIDEO_PROBE_FAILED', 'too small')
    data = bytes(data)
    top = [(name, body, stop) for name, body, stop in _boxes(data, 0, len(data))]
    names = [name for name, _, _ in top]
    if not names or names[0] != 'ftyp' or 'moov' not in names or 'mdat' not in names:
        raise RenderError('VIDEO_PROBE_FAILED', 'not an mp4')
    faststart = names.index('moov') < names.index('mdat')
    moov = next((body, stop) for name, body, stop in top if name == 'moov')
    mvhd = _child(data, *moov, 'mvhd')
    if mvhd is None:
        raise RenderError('VIDEO_PROBE_FAILED', 'no mvhd')
    version = data[mvhd[0]]
    if version == 1:
        timescale, duration = struct.unpack_from('>IQ', data, mvhd[0] + 20)
    else:
        timescale, duration = struct.unpack_from('>II', data, mvhd[0] + 12)
    if not timescale:
        raise RenderError('VIDEO_PROBE_FAILED', 'no timescale')
    video = audio = None
    edit_lists = False
    for name, body, stop in _boxes(data, *moov):
        if name != 'trak':
            continue
        if _child(data, body, stop, 'edts') is not None:
            edit_lists = True
        mdia = _child(data, body, stop, 'mdia')
        tkhd = _child(data, body, stop, 'tkhd')
        if mdia is None or tkhd is None:
            raise RenderError('VIDEO_PROBE_FAILED', 'incomplete track')
        hdlr = _child(data, *mdia, 'hdlr')
        mdhd = _child(data, *mdia, 'mdhd')
        minf = _child(data, *mdia, 'minf')
        stbl = _child(data, *minf, 'stbl') if minf else None
        stsd = _child(data, *stbl, 'stsd') if stbl else None
        if not (hdlr and mdhd and stbl and stsd):
            raise RenderError('VIDEO_PROBE_FAILED', 'incomplete track')
        handler = data[hdlr[0] + 8:hdlr[0] + 12].decode('latin-1')
        mdhd_version = data[mdhd[0]]
        if mdhd_version == 1:
            track_scale, track_duration = struct.unpack_from('>IQ', data, mdhd[0] + 20)
        else:
            track_scale, track_duration = struct.unpack_from('>II', data, mdhd[0] + 12)
        track_ms = round(track_duration * 1000 / track_scale) if track_scale else 0
        entry_body = stsd[0] + 8
        entry_size, entry_kind = struct.unpack_from('>I4s', data, entry_body)
        entry_kind = entry_kind.decode('latin-1')
        if handler == 'vide':
            tkhd_version = data[tkhd[0]]
            wh_at = tkhd[0] + (88 if tkhd_version == 1 else 76)
            width, height = (v >> 16 for v in struct.unpack_from('>II', data, wh_at))
            stts = _child(data, *stbl, 'stts')
            if stts is None:
                raise RenderError('VIDEO_PROBE_FAILED', 'no stts')
            count = struct.unpack_from('>I', data, stts[0] + 4)[0]
            runs = [struct.unpack_from('>II', data, stts[0] + 8 + 8 * i) for i in range(count)]
            samples = sum(r[0] for r in runs)
            deltas = {r[1] for r in runs}
            if len(deltas) != 1 or not track_scale:
                raise RenderError('VIDEO_PROBE_FAILED', 'variable frame rate')
            fps = track_scale / deltas.pop()
            profile, chroma, depth = 0, 0, 0
            if entry_kind == 'avc1':
                sample_end = entry_body + entry_size
                avcc = _child(data, entry_body + 8 + 78, sample_end, 'avcC')
                if avcc is None:
                    raise RenderError('VIDEO_PROBE_FAILED', 'no avcC')
                sps_count = data[avcc[0] + 5] & 0x1F
                if sps_count < 1:
                    raise RenderError('VIDEO_PROBE_FAILED', 'no sps')
                sps_len = struct.unpack_from('>H', data, avcc[0] + 6)[0]
                profile, chroma, depth = _sps_chroma(data[avcc[0] + 8:avcc[0] + 8 + sps_len])
            video = (entry_kind, width, height, fps, samples, profile, chroma, depth, track_ms)
        elif handler == 'soun':
            channels = struct.unpack_from('>H', data, entry_body + 8 + 16)[0]
            rate = struct.unpack_from('>I', data, entry_body + 8 + 24)[0] >> 16
            audio = (entry_kind, rate, channels, track_ms)
    if video is None:
        raise RenderError('VIDEO_PROBE_FAILED', 'no video track')
    kind, width, height, fps, samples, profile, chroma, depth, video_ms = video
    result = VideoProbe(
        width=width, height=height, duration_ms=video_ms, fps=fps, frames=samples,
        video_codec=kind, profile={100: 'high', 77: 'main', 66: 'baseline'}.get(profile, str(profile)),
        chroma={1: '4:2:0', 2: '4:2:2', 3: '4:4:4', 0: '4:0:0'}.get(chroma, str(chroma)), bit_depth=depth,
        audio_codec=audio[0] if audio else None, audio_rate=audio[1] if audio else None,
        audio_channels=audio[2] if audio else None, faststart=faststart, edit_lists=edit_lists,
        file_duration_ms=round(duration * 1000 / timescale), audio_duration_ms=audio[3] if audio else None)
    problems = []
    if result.video_codec != 'avc1' or result.profile != 'high':
        problems.append(f'codec {result.video_codec}/{result.profile}')
    if result.chroma != '4:2:0' or result.bit_depth != 8:
        problems.append(f'pixel format {result.chroma} {result.bit_depth}-bit')
    if abs(result.fps - FPS) > 0.01:
        problems.append(f'fps {result.fps}')
    if not result.faststart:
        problems.append('moov after mdat')
    if result.edit_lists:
        problems.append('edit list present')
    if result.audio_codec != 'mp4a' or not result.audio_rate or result.audio_rate > 48000 \
            or result.audio_channels not in (1, 2):
        problems.append('audio track')
    if result.audio_duration_ms is not None and abs(result.audio_duration_ms - result.duration_ms) > 150:
        problems.append(f'audio length {result.audio_duration_ms}ms')
    if not MIN_VIDEO_SECONDS * 1000 - 50 <= result.duration_ms <= MAX_VIDEO_SECONDS * 1000 + 50:
        problems.append(f'duration {result.duration_ms}ms')
    if problems:
        raise RenderError('VIDEO_PROBE_FAILED', '; '.join(problems))
    return result


def probe_jpeg(data: bytes) -> tuple[int, int]:
    """(width, height) of a JPEG we made; refuses anything else."""
    from PIL import Image, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(data), formats=['JPEG']) as image:
            if image.mode != 'RGB':
                raise RenderError('IMAGE_PROBE_FAILED', 'mode')
            return image.width, image.height
    except RenderError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, TypeError) as exc:
        raise RenderError('IMAGE_PROBE_FAILED') from exc


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
