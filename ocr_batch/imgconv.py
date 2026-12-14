"""A standalone scanned-page image (JPEG / PNG / TIFF / GIF -- whatever ``fileserver.detect_kind_bytes`` calls
``'image'``) -> a one-page PDF, entirely in memory. Some IR uploads are a single photographed/scanned page saved
as a plain image rather than wrapped in a PDF; converting it up front lets the rest of the pipeline (the PDF
renderer, the page-based OCR step) read it unchanged, the same way ``docconv`` turns a legacy ``.doc`` into a
``.docx`` before the reader ever sees it.
"""

from __future__ import annotations

import io

from ocr_batch.fileserver import FileServerError


def convert_image_to_pdf(data: bytes) -> bytes:
    """``data`` (an image file) -> single-page (or, for a multi-frame TIFF/GIF, multi-page) PDF bytes."""
    try:
        from PIL import Image, ImageSequence
    except ImportError:
        raise FileServerError("image upload cannot be read: Pillow is not installed", retryable=False, code="no_pillow") from None
    try:
        with Image.open(io.BytesIO(data)) as img:
            pages = [frame.convert("RGB") for frame in ImageSequence.Iterator(img)]
            if not pages:
                raise FileServerError("image file has no readable frames", retryable=False, code="convert_failed")
            out = io.BytesIO()
            pages[0].save(out, format="PDF", save_all=True, append_images=pages[1:])
            return out.getvalue()
    except FileServerError:
        raise
    except Exception as exc:  # noqa: BLE001 -- any PIL/image decode failure: not retryable, the file itself is the problem
        raise FileServerError(f"could not convert image to PDF: {type(exc).__name__}", retryable=False, code="convert_failed") from None
