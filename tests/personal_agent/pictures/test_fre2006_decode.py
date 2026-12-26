"""FRE-2006: untrusted picture bytes become a clean WebP, or they are refused. Invented data only.

The seeded negatives are the cases from the ticket (not a picture, too large, SVG) and the ones that
the web sends: SVG with a PNG content type, a decompression bomb with a small header, an animation, a
picture with EXIF, XMP and an ICC profile, an EPS file (Pillow would start Ghostscript for it).
"""

# ruff: noqa: D103, D101, D102, D107

from __future__ import annotations

import io

import pytest
from PIL import Image

from personal_agent.pictures.decode import (
    MAX_DOWNLOAD_BYTES,
    MAX_EDGE,
    MAX_SOURCE_PIXELS,
    PictureRefused,
    normalise_picture,
)


def _png(size: tuple[int, int] = (64, 48), mode: str = "RGB", **save: object) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, (200, 30, 30) if mode == "RGB" else (200, 30, 30, 90)).save(
        out, format="PNG", **save
    )
    return out.getvalue()


def _reopen(webp: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(webp))
    image.load()
    return image


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
def test_each_allowed_format_becomes_a_webp(fmt: str) -> None:
    out = io.BytesIO()
    Image.new("RGB", (80, 60), (10, 120, 200)).save(out, format=fmt)
    picture = normalise_picture(out.getvalue())
    image = _reopen(picture.webp)
    assert image.format == "WEBP"
    assert (picture.width, picture.height) == image.size == (80, 60)


def test_a_large_picture_is_scaled_to_1280_on_its_long_side() -> None:
    picture = normalise_picture(_png((3000, 1500)))
    assert max(picture.width, picture.height) == MAX_EDGE == 1280
    assert (picture.width, picture.height) == (1280, 640)


def test_a_small_picture_is_not_enlarged() -> None:
    assert normalise_picture(_png((100, 50))).width == 100


def test_transparency_is_kept() -> None:
    image = _reopen(normalise_picture(_png((20, 20), mode="RGBA")).webp)
    assert image.mode == "RGBA"
    assert image.getpixel((1, 1))[3] == 90


def test_an_animation_gives_its_first_frame_only() -> None:
    frames = [Image.new("RGB", (30, 30), c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
    out = io.BytesIO()
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=50, loop=0)
    image = _reopen(normalise_picture(out.getvalue()).webp)
    assert getattr(image, "n_frames", 1) == 1
    r, g, b = image.convert("RGB").getpixel((5, 5))
    assert r > 200 and g < 60 and b < 60


def test_no_exif_xmp_icc_or_comment_survives() -> None:
    exif = Image.Exif()
    exif[0x010F] = "InventedCameraMaker"
    exif[0x8825] = {1: "N", 2: (48.0, 51.0, 30.0)}  # a GPS block
    out = io.BytesIO()
    Image.new("RGB", (40, 40), (1, 2, 3)).save(
        out,
        format="JPEG",
        exif=exif,
        icc_profile=b"\x00" * 128,
        comment=b"hidden comment",
    )
    source = out.getvalue()
    assert b"InventedCameraMaker" in source  # the seed is really in the source
    webp = normalise_picture(source).webp
    assert b"InventedCameraMaker" not in webp
    assert b"hidden comment" not in webp
    image = _reopen(webp)
    assert not image.getexif()
    assert "icc_profile" not in image.info
    assert "xmp" not in image.info and "exif" not in image.info
    for chunk in (b"EXIF", b"XMP ", b"ICCP"):
        assert chunk not in webp


def test_svg_is_refused() -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    with pytest.raises(PictureRefused) as err:
        normalise_picture(svg)
    assert err.value.reason == "svg"


@pytest.mark.parametrize(
    "head",
    [
        b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>',
        b'\xef\xbb\xbf  \n<svg width="1" height="1"/>',
        b"<!DOCTYPE svg PUBLIC>",
        b'<html><body><svg onload="x"/></body></html>',
        b"<!-- hello --><svg/>",
    ],
)
def test_svg_and_markup_in_any_dress_are_refused(head: bytes) -> None:
    with pytest.raises(PictureRefused):
        normalise_picture(head)


def test_a_file_that_is_no_picture_is_refused() -> None:
    for blob in (b"hello, this is text", b"%PDF-1.7 not a picture", b"\x00" * 100, b""):
        with pytest.raises(PictureRefused) as err:
            normalise_picture(blob)
        assert err.value.reason in {"not_a_picture", "unreadable"}


def test_a_body_over_10_mb_is_refused_before_it_is_opened() -> None:
    with pytest.raises(PictureRefused) as err:
        normalise_picture(b"\x89PNG" + b"0" * MAX_DOWNLOAD_BYTES)
    assert err.value.reason == "too_large"


def test_a_decompression_bomb_with_a_small_header_is_refused_before_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 1-bit PNG of 8,000 x 8,000 pixels (64 million) is a few KB. It must be refused, not decoded."""
    out = io.BytesIO()
    Image.new("1", (8000, 8000)).save(out, format="PNG", optimize=True)
    bomb = out.getvalue()
    assert len(bomb) < 100_000 and 8000 * 8000 > MAX_SOURCE_PIXELS

    def fail(self: Image.Image, *args: object, **kwargs: object) -> None:
        raise AssertionError("the bomb was decoded")

    monkeypatch.setattr(Image.Image, "load", fail)
    with pytest.raises(PictureRefused) as err:
        normalise_picture(bomb)
    assert err.value.reason == "too_many_pixels"


def test_a_truncated_picture_is_refused() -> None:
    with pytest.raises(PictureRefused):
        normalise_picture(_png((200, 200))[:60])


def test_eps_is_refused_because_its_plugin_is_never_reached() -> None:
    eps = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\n0 0 moveto showpage\n"
    with pytest.raises(PictureRefused):
        normalise_picture(eps)


def test_the_content_type_is_never_read() -> None:
    """The function takes bytes only: SVG that a site calls image/png is still SVG."""
    with pytest.raises(PictureRefused) as err:
        normalise_picture(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    assert err.value.reason == "svg"


@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "ICO", "PPM"])
def test_a_format_outside_the_list_is_refused_though_pillow_reads_it(fmt: str) -> None:
    """The format list is what keeps plugins out; a format that Pillow reads natively proves it."""
    out = io.BytesIO()
    Image.new("RGB", (16, 16), (1, 2, 3)).save(out, format=fmt)
    with pytest.raises(PictureRefused) as err:
        normalise_picture(out.getvalue())
    assert err.value.reason == "not_a_picture"
