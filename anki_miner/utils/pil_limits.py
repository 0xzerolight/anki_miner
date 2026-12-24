"""Project-wide PIL decompression-bomb limit, pinned explicitly.

Both image-decoding consumers (``services/reading/images.py`` and
``gui/widgets/page_image_view.py``) previously inherited Pillow's default
``Image.MAX_IMAGE_PIXELS``. The value here IS that default
(``1 GiB / 4 / 3 == 89_478_485`` pixels, Pillow 12.x) — pinning changes no
behavior today; it makes the ceiling an explicit, tested project choice that a
Pillow default drift or anything nulling the global cannot silently move.
"""

from __future__ import annotations

import contextlib
import struct

from PIL import Image, ImageOps

# Pillow's own default: int(1024 * 1024 * 1024 // 4 // 3). A decode above this
# raises DecompressionBombError (Pillow warns at 1x and raises at 2x).
MAX_IMAGE_PIXELS: int = 89_478_485


def apply_pil_image_limits() -> None:
    """Pin ``Image.MAX_IMAGE_PIXELS`` to the project value. Idempotent.

    Called at import time by every image-decoding consumer, so the pin holds
    regardless of import order and each consumer documents its reliance.
    """
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def validate_image_pixel_budget(image: Image.Image) -> None:
    pixels = image.width * image.height
    if pixels > MAX_IMAGE_PIXELS:
        raise ValueError(f"decoded image is {pixels:,} pixels (cap {MAX_IMAGE_PIXELS:,}); refusing to decode")


def upright_rgb(image: Image.Image) -> Image.Image:
    """*image* as RGB, turned the way its EXIF tag says.

    Pillow reads a PNG's or WebP's EXIF only when asked, and raises on a damaged
    block. That costs the turn, not the picture: the pixels are fine.
    """
    with contextlib.suppress(SyntaxError, struct.error):
        image = ImageOps.exif_transpose(image)
    return image.convert("RGB")
