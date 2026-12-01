"""Legacy ``.doc`` (OLE binary, pre-2007 Word) -> ``.docx``, via LibreOffice headless.

Nothing else in this pipeline can read the old binary Word format: ``python-docx`` only opens the zip-based ``.docx``, and
there is no OLE/``.doc`` parser anywhere in this codebase. LibreOffice is a command-line *file* converter -- it needs real
paths -- so this is the one place in the batch pipeline where bytes from an original are written to disk. They go into a
private, per-call temporary directory that is always removed (even on a crash, via ``TemporaryDirectory``) before this
function returns; nothing here is ever left behind.

``-env:UserInstallation=file://<private profile>`` gives every call its own LibreOffice profile, so concurrent workers
converting at the same time do not collide over a shared profile lock (a well-known LibreOffice headless gotcha).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from ocr_batch.fileserver import FileServerError

_SOFFICE_CANDIDATES = (
    "soffice", "soffice.bin",
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    "/usr/bin/soffice", "/usr/lib/libreoffice/program/soffice", "/opt/libreoffice/program/soffice",
)


def find_soffice(explicit: Optional[str] = None) -> Optional[str]:
    """The LibreOffice binary to use: ``explicit`` (e.g. ``BATCH_SOFFICE_PATH``) if it names a real file, else the first
    of the usual install locations / PATH entries that exists. None when LibreOffice is not findable at all."""
    if explicit:
        return explicit if Path(explicit).is_file() else None
    for cand in _SOFFICE_CANDIDATES:
        found = shutil.which(cand) or (cand if os.path.isfile(cand) else None)
        if found:
            return found
    return None


def convert_doc_to_docx(data: bytes, soffice_path: Optional[str] = None, timeout: float = 90.0) -> bytes:
    """``data`` (a legacy ``.doc``) -> ``.docx`` bytes. Raises ``FileServerError``: not retryable when LibreOffice is not
    installed/configured or this particular file cannot be converted; retryable only for a timeout (the machine may just be
    busy with other conversions)."""
    soffice = find_soffice(soffice_path)
    if not soffice:
        raise FileServerError(
            "legacy .doc cannot be read: LibreOffice (soffice) is not installed or configured "
            "(set BATCH_SOFFICE_PATH, or install LibreOffice)", retryable=False, code="no_soffice")
    with tempfile.TemporaryDirectory(prefix="ocr_batch_doc_") as tmp:
        src = Path(tmp) / "input.doc"
        src.write_bytes(data)
        profile = Path(tmp) / "lo_profile"
        try:
            proc = subprocess.run(
                [soffice, "--headless", "--norestore", "--nolockcheck", "--nodefault", "--nofirststartwizard",
                 f"-env:UserInstallation=file:///{profile.as_posix()}",
                 "--convert-to", "docx", "--outdir", tmp, str(src)],
                capture_output=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            raise FileServerError(f"LibreOffice conversion timed out after {timeout:.0f}s", retryable=True,
                                  code="convert_timeout") from None
        except OSError as exc:
            raise FileServerError(f"could not run LibreOffice: {type(exc).__name__}", retryable=False,
                                  code="convert_failed") from None
        out = src.with_suffix(".docx")
        if proc.returncode != 0 or not out.is_file():
            tail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()
            detail = f": {tail[-1][:120]}" if tail else ""
            raise FileServerError(f"LibreOffice could not convert this .doc{detail}", retryable=False, code="convert_failed")
        return out.read_bytes()
