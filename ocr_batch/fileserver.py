"""Download originals from the S3-compatible file server with the read-only signed key (AWS Signature V4).

Mirrors ``DOPAMS-BE/src/utils/object-store.ts`` so the same key works. Standard library only.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Optional, Tuple

EMPTY_BODY_HASH = hashlib.sha256(b"").hexdigest()


class FileServerError(RuntimeError):
    """Download failed. ``retryable`` is False for 403/404 (retrying cannot help)."""

    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _encode_segment(segment: str) -> str:
    # RFC 3986 (unreserved characters stay), same as the BE's encodeSegment
    return urllib.parse.quote(urllib.parse.unquote(segment), safe="-_.~")


def sign_get(url: str, access_key: str, secret_key: str, region: str, now: Optional[_dt.datetime] = None
             ) -> Tuple[str, Dict[str, str]]:
    parts = urllib.parse.urlsplit(url)
    path = "/".join(_encode_segment(s) if s else s for s in parts.path.split("/"))
    now = now or _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    to_sign = {"host": parts.netloc, "x-amz-content-sha256": EMPTY_BODY_HASH, "x-amz-date": amz_date}
    names = sorted(to_sign)
    canonical_headers = "".join(f"{n}:{to_sign[n]}\n" for n in names)
    signed_headers = ";".join(names)
    query = "&".join(
        f"{_encode_segment(k)}={_encode_segment(v)}"
        for k, v in sorted(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    )
    canonical_request = "\n".join(["GET", path, query, canonical_headers, signed_headers, EMPTY_BODY_HASH])
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()]
    )
    k = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp), region), "s3"), "aws4_request")
    signature = hmac.new(k, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": EMPTY_BODY_HASH,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    signed_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))
    return signed_url, headers


def object_url(base: str, relative_path: str) -> str:
    return base.rstrip("/") + "/" + relative_path.lstrip("/")


def download(
    base: str,
    relative_path: str,
    dest: Path,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    max_bytes: int = 60 * 1024 * 1024,
    retries: int = 3,
    timeout: float = 60.0,
) -> Tuple[int, str]:
    """Stream one object to ``dest``. Returns (size_bytes, sha256). Raises FileServerError."""
    url = object_url(base, relative_path)
    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            signed_url, headers = sign_get(url, access_key, secret_key, region)
            req = urllib.request.Request(signed_url, headers=headers, method="GET")
            h = hashlib.sha256()
            size = 0
            dest.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise FileServerError(f"file larger than {max_bytes // (1024 * 1024)} MB", retryable=False)
                    h.update(chunk)
                    out.write(chunk)
            if size == 0:
                raise FileServerError("empty file", retryable=False)
            return size, h.hexdigest()
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403, 404):
                raise FileServerError(f"HTTP {exc.code}", retryable=False) from None
            last = exc
        except FileServerError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last = exc
        time.sleep(min(2 ** attempt, 15))
    raise FileServerError(f"download failed after {retries} attempts: {type(last).__name__}", retryable=True)


def detect_kind(path: Path) -> str:
    """'pdf' | 'docx' | 'image' | 'doc' | 'other', from the file's own bytes (stored names have no extension)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except OSError:
        return "other"
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK"):
        try:
            import zipfile

            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
            if "word/document.xml" in names:
                return "docx"
            return "other"
        except Exception:  # noqa: BLE001
            return "other"
    if head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG") or head[:3] in (b"II*", b"MM\x00") or head.startswith(b"GIF8"):
        return "image"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "doc"
    return "other"
