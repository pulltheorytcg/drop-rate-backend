"""social_media_render: the finished feed picture and vertical video (docs/SOCIAL_MEDIA_MAKER.md).

Real renders with the pinned encoder. Kept to three short video encodes so the suite stays
inside Railway's pre-deploy time limit; layouts are otherwise checked frame by frame.
"""
from __future__ import annotations

import io
import os
import stat
import struct
import subprocess

import pytest
from PIL import Image
from pydantic import ValidationError

from app import social_media_render as render
from app.social_media_render import (CardPicture, RenderError, RenderSpec, fit_text, load_card_picture,
                                     probe_mp4, render_feed_image, render_vertical_video)
from app.social_media_specs import FORMATS


def card_png(size=(734, 1024), colour=(40, 90, 160), *, fmt='PNG', **save) -> bytes:
    image = Image.new('RGB', size, colour)
    for x in range(0, size[0], 37):           # a little structure so scaling is exercised
        image.paste((250, 250, 250), (x, 0, x + 3, size[1]))
    out = io.BytesIO()
    image.save(out, format=fmt, **save)
    return out.getvalue()


def card(name='Sample Dragon ex', **kw) -> CardPicture:
    values = dict(image=card_png(), name=name, number='006/165', set_name='Example Set', language='English',
                  price_text='£42.00')
    values.update(kw)
    return CardPicture(**values)


def spec(post_type='new_in_stock', cards=(), lines=(), headline='Fresh in the case today',
         closing='Example only') -> RenderSpec:
    return RenderSpec(post_type=post_type, headline=headline, lines=tuple(lines), closing=closing, cards=tuple(cards))


ALL_TYPES = ['new_in_stock', 'weekly_movers', 'chase_card_spotlight', 'release_radar', 'collector_know_how',
             'community_question', 'behind_the_scenes']
LONG_LINES = tuple(('Collectors keep asking about this one, so here is everything we know about it in a line '
                    'that is long')[:110] for _ in range(6))
JAPANESE = card(name='リザードン ex', set_name='シャイニートレジャー ex', number='201/190', language='Japanese',
                price_text='¥12,800')


def feed_size(data: bytes) -> tuple[int, int, str, bytes | None]:
    with Image.open(io.BytesIO(data)) as image:
        return image.width, image.height, image.format, image.info.get('icc_profile')


# --- the feed picture ---------------------------------------------------------------------

@pytest.mark.parametrize('post_type', ALL_TYPES)
@pytest.mark.parametrize('count', [0, 1, 2, 3, 4])
def test_feed_exact_size_for_every_type_and_card_count(post_type, count):
    lines = ('Near Mint, checked by hand', 'Exact printing shown') if count != 2 else ()
    data = render_feed_image(spec(post_type, cards=[card(f'Card {i}') for i in range(count)], lines=lines))
    width, height, fmt, icc = feed_size(data)
    assert (width, height) == (FORMATS['instagram_feed_image'].width, FORMATS['instagram_feed_image'].height)
    assert fmt == 'JPEG' and icc == render.srgb_icc_profile()
    assert len(data) <= render.MAX_JPEG_BYTES


def test_feed_headline_only_and_long_text_and_japanese():
    for item in (spec('community_question', headline='Which set from 2026 will you still be opening in ten years?'),
                 spec('collector_know_how', lines=LONG_LINES[:4], headline='x' * 90),
                 spec('chase_card_spotlight', cards=[JAPANESE], lines=('日本語版のみ', 'Special art rare'),
                      headline='今週のチェイスカード: リザードン ex')):
        assert feed_size(render_feed_image(item))[:2] == (1080, 1350)


def test_feed_is_byte_identical_for_the_same_spec():
    item = spec('weekly_movers', cards=[card(f'Card {i}') for i in range(4)], lines=('Up 12% this week',))
    assert render_feed_image(item) == render_feed_image(item)
    other = spec('weekly_movers', cards=[card(f'Card {i}') for i in range(4)], lines=('Up 13% this week',))
    assert render_feed_image(other) != render_feed_image(item)


def test_feed_shows_the_card_whole_and_unaltered():
    """The card's own pixels appear, scaled only: a solid picture keeps its exact colour."""
    colour = (201, 37, 112)
    item = spec(cards=[card(image=card_png(colour=colour, size=(600, 838)))])
    image = Image.open(io.BytesIO(render_feed_image(item))).convert('RGB')
    # Somewhere in the card area the exact colour (within JPEG rounding) is present in bulk.
    pixels = [image.getpixel((x, y)) for x in range(100, 600, 10) for y in range(450, 1100, 10)]
    near = [p for p in pixels if all(abs(a - b) <= 6 for a, b in zip(p, colour))]
    assert len(near) > len(pixels) // 3


def test_overflowing_text_raises_instead_of_truncating():
    crowded = spec('weekly_movers', cards=[card('A very long card name that goes on and on ' + str(i)) for i in range(4)],
                   lines=LONG_LINES, headline='A headline that is long enough to use all three of its lines ' * 1)
    with pytest.raises(RenderError) as caught:
        render_feed_image(crowded)
    assert caught.value.code == 'TEXT_DOES_NOT_FIT'
    with pytest.raises(RenderError, match='TEXT_DOES_NOT_FIT:headline'):
        fit_text('headline', 'word ' * 40, width=300, height=100, weight='black', max_size=60, min_size=40)


def test_wrapping_never_drops_a_character():
    font = render._font('bold', 40)
    for text in ('Supercalifragilisticexpialidocious' * 3, 'リザードンexシャイニートレジャーex 201/190 · 日本語',
                 'one two  three\tfour', 'A · B · C · D · E · F'):
        clean = ' '.join(text.split())
        lines = render._wrap(clean, font, 260)
        assert ''.join(lines).replace(' ', '') == clean.replace(' ', '')
        assert all(font.getlength(line) <= 260 for line in lines)
        assert not any(line.startswith('·') for line in lines)


def test_characters_missing_from_the_font_are_refused():
    with pytest.raises(RenderError, match='TEXT_UNSUPPORTED_CHARACTER:headline:U\\+1F525'):
        render_feed_image(spec(headline='Hot pull \U0001F525'))
    assert ord('リ') in render.font_coverage() and ord('£') in render.font_coverage()


@pytest.mark.parametrize('bad', ['', '   ', 'bad\x00text', 'line\x1bbreak'])
def test_spec_refuses_blank_and_control_text(bad):
    with pytest.raises(ValidationError):
        spec(headline=bad)


def test_spec_is_strict():
    with pytest.raises(ValidationError):
        RenderSpec(post_type='unknown', headline='x', closing='y')
    with pytest.raises(ValidationError):
        spec(cards=[card()] * 5)
    with pytest.raises(ValidationError):
        spec(lines=['x'] * 7)
    with pytest.raises(ValidationError):
        spec(lines=['x' * 111])
    with pytest.raises(ValidationError):
        RenderSpec(post_type='new_in_stock', headline='x', closing='y', extra=1)
    with pytest.raises(ValidationError):
        CardPicture(image='not-bytes', name='x', language='English')


# --- card pictures ------------------------------------------------------------------------

def test_broken_or_oversized_pictures_are_refused():
    with pytest.raises(RenderError, match='PICTURE_UNREADABLE'):
        load_card_picture(b'not a picture')
    with pytest.raises(RenderError, match='PICTURE_UNREADABLE'):
        load_card_picture(card_png()[:300])
    with pytest.raises(RenderError, match='PICTURE_TOO_LARGE'):
        load_card_picture(b'x' * (render.MAX_PICTURE_BYTES + 1))
    with pytest.raises(ValidationError):
        card(image=b'x' * (render.MAX_PICTURE_BYTES + 1))
    huge = Image.new('1', (6000, 5000))
    out = io.BytesIO()
    huge.save(out, format='PNG')
    with pytest.raises(RenderError, match='PICTURE_TOO_LARGE'):
        load_card_picture(out.getvalue())
    with pytest.raises(RenderError, match='PICTURE_TOO_SMALL'):
        load_card_picture(card_png(size=(150, 210)))
    with pytest.raises(RenderError, match='PICTURE_SHAPE_UNSUPPORTED'):
        load_card_picture(card_png(size=(1200, 300)))
    gif = io.BytesIO()
    Image.new('RGB', (300, 420)).save(gif, format='GIF')
    with pytest.raises(RenderError, match='PICTURE_UNREADABLE'):
        load_card_picture(gif.getvalue())
    frames = [Image.new('RGB', (300, 420), c) for c in ((255, 0, 0), (0, 255, 0))]
    animated = io.BytesIO()
    frames[0].save(animated, format='WEBP', save_all=True, append_images=frames[1:])
    with pytest.raises(RenderError, match='PICTURE_ANIMATED'):
        load_card_picture(animated.getvalue())


def test_a_broken_picture_stops_the_render_with_its_field():
    with pytest.raises(RenderError, match='PICTURE_UNREADABLE:cards\\[1\\]'):
        render_feed_image(spec(cards=[card(), card(image=b'garbage')]))


def test_webp_jpeg_and_transparent_pictures_are_accepted():
    webp = card_png(fmt='WEBP', lossless=True)
    jpeg = card_png(fmt='JPEG', quality=90)
    rgba = Image.new('RGBA', (400, 560), (10, 20, 30, 0))
    rgba.paste((200, 30, 30, 255), (20, 20, 380, 540))
    out = io.BytesIO()
    rgba.save(out, format='PNG')
    for data in (webp, jpeg, out.getvalue()):
        picture = load_card_picture(data)
        assert picture.mode == 'RGB'
    assert load_card_picture(out.getvalue()).getpixel((2, 2)) == (255, 255, 255)


# --- the vertical video -------------------------------------------------------------------

@pytest.fixture(scope='module')
def one_card_video() -> tuple[RenderSpec, bytes]:
    item = spec('chase_card_spotlight', cards=[JAPANESE], lines=('Special art rare', '日本語版のみ'))
    return item, render_vertical_video(item)


def test_video_meets_the_platform_contract(one_card_video):
    item, data = one_card_video
    probe = probe_mp4(data)
    assert (probe.width, probe.height) == (1080, 1920)
    assert probe.video_codec == 'avc1' and probe.profile == 'high'
    assert probe.chroma == '4:2:0' and probe.bit_depth == 8
    assert probe.fps == 30 and probe.faststart and not probe.edit_lists
    assert probe.audio_codec == 'mp4a' and probe.audio_rate == 48000 and probe.audio_channels == 2
    assert 6000 <= probe.duration_ms <= 12000
    assert probe.duration_ms == round(probe.frames * 1000 / 30)
    assert 0 <= probe.audio_duration_ms - probe.duration_ms <= 150
    assert probe.frames == render.video_frame_count(item)
    for key in ('instagram_reel', 'youtube_short', 'tiktok_video'):
        assert (FORMATS[key].width, FORMATS[key].height) == (probe.width, probe.height)


def test_video_is_byte_identical_for_the_same_spec():
    item = spec('community_question', headline='Which set will you still be opening in ten years?',
                closing='Tell us in the comments')
    first = render_vertical_video(item)
    assert render_vertical_video(item) == first
    assert 6000 <= probe_mp4(first).duration_ms <= 12000


@pytest.mark.parametrize('cards,lines', [(0, 0), (0, 6), (1, 0), (1, 6), (2, 3), (3, 6), (4, 0), (4, 6)])
def test_video_length_stays_between_6_and_12_seconds(cards, lines):
    item = spec(cards=[card(f'Card {i}') for i in range(cards)], lines=[f'Point {i}' for i in range(lines)])
    seconds = render.video_frame_count(item) / render.FPS
    assert render.MIN_VIDEO_SECONDS - 0.05 <= seconds <= render.MAX_VIDEO_SECONDS + 0.01


def test_every_video_scene_fits_and_text_stays_in_the_safe_area():
    lines = [f'Point {i}: graded copies sell for more than raw ones this month' for i in range(6)]
    item = spec('weekly_movers', cards=[card(f'Card {i}') for i in range(4)], lines=lines)
    scenes = render._build_scenes(item)
    assert sum(s.frames for s in scenes) == render.video_frame_count(item)
    x0, y0, x1, y1 = render.SAFE_BOX
    for scene in scenes:
        for layer in scene.layers:
            assert x0 <= layer.x and layer.x + layer.image.width <= x1, 'layer outside safe area (x)'
            assert y0 <= layer.y and layer.y + layer.image.height <= y1 + 8, 'layer outside safe area (y)'
        if scene.card is not None:
            picture, cx, cy, _s0, s1, _start = scene.card
            assert s1 == 1.0
            # The card's largest (final) size stays inside the safe box, shadow padding aside.
            assert cx - picture.width // 2 >= x0 - 25 and cx + picture.width // 2 <= x1 + 25
            assert cy - picture.height // 2 >= y0 - 25 and cy + picture.height // 2 <= y1 + 25
    for scene in scenes:
        for index in (0, scene.frames // 2, scene.frames - 1):
            assert scene.frame(index).size == (1080, 1920)


def test_six_long_lines_do_not_fit_the_video_and_say_so():
    with pytest.raises(RenderError, match='TEXT_DOES_NOT_FIT:lines'):
        render._build_scenes(spec(lines=LONG_LINES))


def test_video_text_overflow_is_refused_before_the_encoder_starts(tmp_path):
    marker = tmp_path / 'started'
    encoder = fake_encoder(tmp_path, f'touch {marker}; cat > /dev/null')
    with pytest.raises(RenderError, match='TEXT_DOES_NOT_FIT'):
        render_vertical_video(spec(cards=[card('A very long card name ' * 3)], lines=LONG_LINES),
                              encoder=encoder)
    assert not marker.exists()


# --- the encoder fails closed ---------------------------------------------------------------

def fake_encoder(tmp_path, body: str) -> str:
    path = tmp_path / 'ffmpeg'
    path.write_text('#!/bin/sh\n' + body + '\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def few_frames(n=3):
    frame = Image.new('RGB', (1080, 1920), render.CREAM)
    return (frame for _ in range(n))


def test_encoder_missing(tmp_path, monkeypatch):
    with pytest.raises(RenderError, match='ENCODER_MISSING'):
        render.run_encoder(few_frames(), 3, binary=str(tmp_path / 'nope'))
    import imageio_ffmpeg
    monkeypatch.setattr(imageio_ffmpeg, '__file__', str(tmp_path / 'imageio_ffmpeg' / '__init__.py'))
    with pytest.raises(RenderError, match='ENCODER_MISSING'):
        render.find_encoder()


def test_encoder_not_installed(monkeypatch):
    import builtins
    real = builtins.__import__

    def refuse(name, *args, **kw):
        if name == 'imageio_ffmpeg':
            raise ImportError(name)
        return real(name, *args, **kw)
    monkeypatch.setattr(builtins, '__import__', refuse)
    with pytest.raises(RenderError, match='ENCODER_MISSING'):
        render.find_encoder()


def test_encoder_timeout(tmp_path):
    encoder = fake_encoder(tmp_path, 'sleep 30')
    with pytest.raises(RenderError, match='ENCODER_TIMEOUT'):
        render.run_encoder(few_frames(40), 40, binary=encoder, timeout_seconds=1.0)


def test_encoder_timeout_after_reading(tmp_path):
    encoder = fake_encoder(tmp_path, 'cat > /dev/null; sleep 30')
    with pytest.raises(RenderError, match='ENCODER_TIMEOUT'):
        render.run_encoder(few_frames(2), 2, binary=encoder, timeout_seconds=1.0)


@pytest.mark.parametrize('body,detail', [('exit 3', 'ENCODER_FAILED'),
                                         ('cat > /dev/null; exit 1', 'ENCODER_FAILED:exit 1'),
                                         ('cat > /dev/null', 'ENCODER_FAILED:no output')])
def test_encoder_failure(tmp_path, body, detail):
    with pytest.raises(RenderError, match=detail):
        render.run_encoder(few_frames(30), 30, binary=fake_encoder(tmp_path, body))


def test_encoder_output_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(render, 'MAX_VIDEO_BYTES', 1000)
    body = 'cat > /dev/null; for last; do :; done; head -c 5000 /dev/zero > "$last"'
    with pytest.raises(RenderError, match='OUTPUT_TOO_LARGE'):
        render.run_encoder(few_frames(2), 2, binary=fake_encoder(tmp_path, body))


def test_frame_count_must_match(tmp_path):
    with pytest.raises(RenderError, match='FRAME_COUNT_MISMATCH'):
        render.run_encoder(few_frames(2), 3, binary=fake_encoder(tmp_path, 'cat > /dev/null'))


def test_encoder_arguments_are_fixed_and_have_no_shell():
    args = render.encoder_arguments('/x/ffmpeg', '/tmp/out.mp4', frames=240)
    assert args[0] == '/x/ffmpeg' and args[-1] == '/tmp/out.mp4'
    for flag in ('+faststart', 'libx264', 'yuv420p', '+bitexact', 'open-gop=0:threads=2:lookahead-threads=1'):
        assert flag in args
    assert args[args.index('-use_editlist') + 1] == '0'
    assert args[args.index('-t') + 1] == '8.000000'


# --- the MP4 probe ----------------------------------------------------------------------------

def _top_boxes(data: bytes):
    offset, out = 0, []
    while offset < len(data):
        size = struct.unpack_from('>I', data, offset)[0]
        out.append(data[offset:offset + size])
        offset += size
    return out


def test_probe_refuses_moov_after_mdat_and_garbage(one_card_video):
    _item, data = one_card_video
    boxes = _top_boxes(data)
    kinds = [b[4:8] for b in boxes]
    moov, mdat = kinds.index(b'moov'), kinds.index(b'mdat')
    assert moov < mdat
    swapped = list(boxes)
    swapped[moov], swapped[mdat] = swapped[mdat], swapped[moov]
    with pytest.raises(RenderError, match='moov after mdat'):
        probe_mp4(b''.join(swapped))
    with pytest.raises(RenderError, match='VIDEO_PROBE_FAILED'):
        probe_mp4(data[:2000])
    with pytest.raises(RenderError, match='VIDEO_PROBE_FAILED'):
        probe_mp4(b'\x00' * 100)


def test_probe_refuses_wrong_pixel_format_frame_rate_and_length(tmp_path):
    out = tmp_path / 'bad.mp4'
    subprocess.run([render.find_encoder(), '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'testsrc=size=64x64:rate=25:duration=2', '-c:v', 'libx264', '-pix_fmt', 'yuv444p',
                    '-movflags', '+faststart', str(out)], check=True, timeout=60)
    with pytest.raises(RenderError) as caught:
        probe_mp4(out.read_bytes())
    for part in ('4:4:4', 'fps 25', 'audio track', 'duration'):
        assert part in caught.value.detail
