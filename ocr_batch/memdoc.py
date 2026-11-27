"""Let the unchanged OCR code read a document that only exists in memory.

The OCR services take a ``Path``. The originals now come from MinIO as ``bytes`` and must not be written to disk, and the OCR
source (``app/``, ``vendor/charge_sheet_ocr/``) must stay byte-for-byte what it is (``scripts/verify_integrity.py`` and the
project's integrity test enforce that). So the bridge lives here, as an addition:

* ``MemoryDoc`` is the document: an ``io.BytesIO`` that also has a ``.suffix`` (``.pdf`` / ``.docx``), which is all the OCR code
  asks of a path besides opening it. ``zipfile.ZipFile`` and python-docx accept it as it is (Word files).
* PyMuPDF's ``fitz.open(path)`` does not accept file-likes, so ``install_memory_support()`` swaps the module-level name ``fitz``
  inside the one OCR module that opens PDFs (``app.services.pdf_service``: ``extract``, ``render_page_image``, ``page_count``) for
  a thin proxy: given a ``MemoryDoc`` it calls ``fitz.open(stream=bytes, filetype="pdf")``; given anything else (a real path,
  no argument) it forwards untouched. Nothing is patched globally and no OCR file is edited. The call is idempotent and is made
  once per worker process, after the OCR service is imported.

A ``MemoryDoc`` that reaches code the proxy does not cover fails loudly (``TypeError: bad filename``); it can never be turned
into a silent disk write. (The optional Docling assist, which would save a one-page temp PDF, is switched off in the workers.)
``verify_memory_support()`` runs the real PDF service on a generated document and is what ``doctor`` runs in both worker
interpreters, so a later change to the OCR code that breaks the bridge is caught before a run, not during it.
"""

from __future__ import annotations

import importlib
import io
import sys
from typing import Any, List

# the OCR modules whose module-level ``fitz.open(path)`` calls must accept a MemoryDoc (the same name exists in IR_OCR and in the vendored snapshot)
PATCH_TARGETS = ("app.services.pdf_service",)


class MemoryDoc(io.BytesIO):
    """An original document held in memory. ``suffix`` is what ``Path.suffix`` would be (``.pdf`` / ``.docx``)."""

    def __init__(self, data: bytes, suffix: str = ".pdf"):
        super().__init__(data)
        self.suffix = suffix if suffix.startswith(".") else "." + suffix

    @property
    def data(self) -> bytes:
        return self.getvalue()

    def __repr__(self) -> str:  # never show content
        return f"<MemoryDoc {self.suffix} {len(self.getbuffer())} bytes>"


class _FitzMemoryProxy:
    """Stands in for the ``fitz`` module name inside an OCR module; everything but ``open(MemoryDoc)`` is forwarded."""

    def __init__(self, real: Any):
        object.__setattr__(self, "_real", real)

    def open(self, filename: Any = None, *args: Any, **kwargs: Any):
        if isinstance(filename, MemoryDoc):
            if args or kwargs:
                raise TypeError("a MemoryDoc is opened as fitz.open(doc) only")
            return self._real.open(stream=filename.getvalue(), filetype="pdf")
        return self._real.open(filename, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def __repr__(self) -> str:
        return f"<memory-aware proxy of {self._real!r}>"


def install_memory_support() -> List[str]:
    """Make the loaded OCR modules accept a ``MemoryDoc``. Returns the modules that were patched (idempotent)."""
    patched: List[str] = []
    for name in PATCH_TARGETS:
        mod = sys.modules.get(name)
        if mod is None:
            try:
                mod = importlib.import_module(name)
            except Exception:  # noqa: BLE001 - a module this OCR build does not have
                continue
        current = getattr(mod, "fitz", None)
        if current is None or isinstance(current, _FitzMemoryProxy):
            continue
        setattr(mod, "fitz", _FitzMemoryProxy(current))
        patched.append(name)
    return patched


def verify_memory_support() -> str:
    """Run the real ``PdfService`` of whichever OCR build is importable on a generated in-memory PDF. Raises when it cannot.
    Returns a one-line description (used by ``doctor``)."""
    import fitz  # noqa: F401  (the OCR build's own import)

    install_memory_support()
    from app.services.pdf_service import PdfService

    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "memory document check " * 6)
    data = pdf.tobytes()
    pdf.close()
    doc = MemoryDoc(data, ".pdf")
    svc = PdfService()
    result = svc.extract(doc)
    png = svc.render_page_image(doc, 1)
    if result.page_count != 1 or not png.startswith(b"\x89PNG"):
        raise RuntimeError("PdfService did not read the in-memory document")
    return f"PdfService read {result.page_count} page from memory, rendered {len(png) // 1024} KB PNG"
