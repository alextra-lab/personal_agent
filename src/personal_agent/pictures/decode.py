"""Turn the bytes of an untrusted web picture into a clean WebP (FRE-2006).

The bytes come from any site on the web. Nothing about them is believed: not the file name, not the
content type, not the length that the server announced. The function:

* refuses SVG and other text (a script can sit in an SVG, and a page can serve one as ``image/png``);
* opens the bytes with a short list of formats (JPEG, PNG, GIF, WebP), so that Pillow never reaches a
  plugin that starts another program (EPS runs Ghostscript);
* reads the size from the header and refuses a picture with too many pixels before it decodes one
  (a decompression bomb has a small file and a huge canvas);
* uses the first frame of an animation only;
* writes a new picture from the pixels alone, so no EXIF, XMP, ICC profile or comment survives.

It is a pure function and does blocking work: call it with ``asyncio.to_thread``.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Literal

from PIL import Image, UnidentifiedImageError

#: The only formats that are opened. SVG and every other format are refused.
ALLOWED_FORMATS: tuple[str, ...] = ("JPEG", "PNG", "GIF", "WEBP")
#: The most bytes of one downloaded picture (ticket: 10 MB).
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
#: The most pixels of a source picture. 36 million is a 6000 x 6000 photograph.
MAX_SOURCE_PIXELS = 36_000_000
#: The longest side of the stored picture (ticket: 1280 px).
MAX_EDGE = 1280
#: How much of the start of the file is read for the text check.
_SNIFF_BYTES = 2048
#: WebP quality of the stored picture.
_WEBP_QUALITY = 82

RefusalReason = Literal[
    "not_a_picture",
    "svg",
    "too_large",
    "too_many_pixels",
    "unreadable",
]


class PictureRefused(Exception):  # noqa: N818 — a refusal, not an error of the program
    """The bytes are no usable picture.

    Attributes:
        reason: A short code for the log and the tests. It never holds the bytes or the address.
    """

    def __init__(self, reason: RefusalReason) -> None:
        """Keep the reason code."""
        super().__init__(reason)
        self.reason: RefusalReason = reason


@dataclass(frozen=True)
class CleanPicture:
    """A picture as stored: WebP, at most ``MAX_EDGE`` px, with no metadata.

    Attributes:
        webp: The file bytes.
        width: Width in pixels.
        height: Height in pixels.
    """

    webp: bytes
    width: int
    height: int


def _looks_like_text_markup(head: bytes) -> bool:
    """Whether the start of the file is SVG or another XML or HTML text."""
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n\x0c").lower()
    return (
        text.startswith((b"<svg", b"<?xml", b"<!doctype", b"<html", b"<script")) or b"<svg" in text
    )


def normalise_picture(data: bytes) -> CleanPicture:
    """Decode untrusted picture bytes and write them new as a small WebP without metadata.

    Args:
        data: The downloaded bytes.

    Returns:
        The clean picture.

    Raises:
        PictureRefused: The bytes are too large, are SVG or text, are in no allowed format, have too
            many pixels, or cannot be decoded.
    """
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise PictureRefused("too_large")
    if _looks_like_text_markup(data[:_SNIFF_BYTES]):
        raise PictureRefused("svg")
    try:
        with Image.open(io.BytesIO(data), formats=list(ALLOWED_FORMATS)) as source:
            width, height = source.size
            if width < 1 or height < 1:
                raise PictureRefused("unreadable")
            if width * height > MAX_SOURCE_PIXELS:
                raise PictureRefused("too_many_pixels")
            if source.format == "JPEG":
                # Let the decoder scale down while it reads: a 6000 px photograph never exists in full.
                source.draft("RGB", (MAX_EDGE, MAX_EDGE))
            source.seek(0)
            source.load()
            has_alpha = source.mode in ("RGBA", "LA", "PA") or "transparency" in source.info
            mode = "RGBA" if has_alpha else "RGB"
            converted = source.convert(mode)
    except PictureRefused:
        raise
    except UnidentifiedImageError as exc:
        raise PictureRefused("not_a_picture") from exc
    except Image.DecompressionBombError as exc:
        raise PictureRefused("too_many_pixels") from exc
    except (OSError, ValueError, SyntaxError, EOFError, MemoryError, OverflowError) as exc:
        raise PictureRefused("unreadable") from exc
    # A new image from the pixels alone: nothing of the source's info dict (EXIF, XMP, ICC) is carried.
    clean = Image.frombytes(converted.mode, converted.size, converted.tobytes())
    clean.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    try:
        clean.save(out, format="WEBP", quality=_WEBP_QUALITY, method=4)
    except (OSError, ValueError) as exc:
        raise PictureRefused("unreadable") from exc
    return CleanPicture(webp=out.getvalue(), width=clean.width, height=clean.height)
