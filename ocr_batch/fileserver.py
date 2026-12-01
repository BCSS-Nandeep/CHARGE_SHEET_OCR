"""Direct MinIO (S3) access for the batch layer: originals are read into MEMORY, photographs are written under ``uploads/``.

* ``ObjectStore.get_bytes`` is GetObject into ``bytes`` (capped by ``BATCH_MAX_FILE_MB``, SHA-256 on the way). It never writes a
  file: the OCR code reads the document from the buffer (see ``ocr_batch.memdoc``).
* ``ObjectStore.put_bytes`` is PutObject followed by a HEAD that confirms it (the ETL's ``upload_and_confirm`` semantics). It
  refuses any key outside ``uploads/`` and never overwrites an object that holds different content.
* ``head_object`` answers "is it there, how big" and never raises.
* ``media_unified.resolved_relative_path`` is missing its file extension for IR and plain charge-sheet uploads (confirmed live:
  the DB has ``chargesheets/<uuid>``, the real object is ``chargesheets/<uuid>.pdf``; court paths already carry theirs, so they
  are not affected) and no other column records it. ``get_bytes`` / ``head`` fall back to listing that exact prefix and use the
  object it finds -- but only when there is exactly one; two or more (or none) leaves the original "not found" standing rather
  than guess.

boto3 is the primary client (SigV4, path-style addressing, like the ETL and the backend). When boto3 is not installed (or
``FILE_SERVER_CLIENT=urllib``) a standard-library SigV4 client does the READ side (GET / HEAD); writing needs boto3.
boto3 is imported lazily, so this module stays importable from every interpreter. Secrets are never logged and never part of an
error message.
"""

from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import hmac
import io
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

EMPTY_BODY_HASH = hashlib.sha256(b"").hexdigest()
CHUNK = 1024 * 1024
UPLOADS_PREFIX = "uploads/"  # the only part of the bucket this layer may write to

T = TypeVar("T")


class FileServerError(RuntimeError):
    """An object-store call failed. ``retryable`` is False for 400/401/403/404 and configuration problems (retrying cannot help)."""

    def __init__(self, message: str, retryable: bool, code: Optional[str] = None):
        super().__init__(message)
        self.retryable = retryable
        self.code = code


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    etag: str = ""


# ---------------------------------------------------------------------------------------------------------------------
# keys
# ---------------------------------------------------------------------------------------------------------------------
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def normalize_key(path: Optional[str]) -> Optional[str]:
    """The MinIO object key for ``media_unified.resolved_relative_path`` (it IS the key), or None when the value cannot be
    one: empty, a Windows / UNC disk path, or containing ``..``. A leading slash is dropped."""
    if path is None:
        return None
    key = str(path).strip()
    if not key or _WINDOWS_PATH.match(key) or "\\" in key or any(ord(c) < 32 for c in key):
        return None
    key = key.lstrip("/")
    if not key or any(seg in (".", "..") for seg in key.split("/")):
        return None
    return key


def object_url(base: str, relative_path: str) -> str:
    return base.rstrip("/") + "/" + relative_path.lstrip("/")


def _quote_key(key: str) -> str:
    return "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in key.split("/"))


# ---------------------------------------------------------------------------------------------------------------------
# error translation (works with botocore, or with anything that carries a boto-style ``response`` dict)
# ---------------------------------------------------------------------------------------------------------------------
_NOT_FOUND = {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}
_FINAL_CODES = _NOT_FOUND | {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidRequest",
                             "InvalidArgument", "EntityTooLarge", "403", "400", "401", "AllAccessDisabled"}
_CONFIG_ERRORS = {"ValueError", "ParamValidationError", "NoCredentialsError", "PartialCredentialsError", "InvalidRegionError",
                  "InvalidEndpointURL", "UnknownEndpointError", "EndpointResolutionError", "InvalidS3AddressingStyleError"}


def _status_and_code(exc: BaseException) -> Tuple[Optional[int], Optional[str]]:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        code = (resp.get("Error") or {}).get("Code")
        return (int(status) if status is not None else None), (str(code) if code is not None else None)
    return None, None


def translate(exc: BaseException, what: str) -> FileServerError:
    """A short, secret-free FileServerError for any failure of the client library."""
    if isinstance(exc, FileServerError):
        return exc
    status, code = _status_and_code(exc)
    if status is not None or code:
        final = status in (400, 401, 403, 404) or (code or "") in _FINAL_CODES
        shown = f"HTTP {status}" if status is not None else "error"
        return FileServerError(f"{shown}{' ' + code if code and code != str(status) else ''}", retryable=not final, code=code)
    if type(exc).__name__ in _CONFIG_ERRORS:
        return FileServerError(f"{what}: configuration problem ({type(exc).__name__})", retryable=False, code="config")
    return FileServerError(f"{what} failed: {type(exc).__name__}", retryable=True, code="network")


# ---------------------------------------------------------------------------------------------------------------------
# backends: boto3 (primary) and the standard-library SigV4 reader (fallback)
# ---------------------------------------------------------------------------------------------------------------------
class _Boto3Backend:
    name = "boto3"

    def __init__(self, endpoint: str, bucket: str, access_key: str, secret_key: str, region: str, timeout: float,
                 client: Any = None):
        self.bucket = bucket
        if client is None:
            import boto3  # lazy: only the interpreter that actually talks to MinIO needs it
            from botocore.config import Config

            client = boto3.client(
                "s3", endpoint_url=endpoint, aws_access_key_id=access_key, aws_secret_access_key=secret_key, region_name=region,
                # retries are done by ObjectStore (one policy for both backends), so botocore makes a single attempt
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 0},
                              connect_timeout=min(timeout, 15.0), read_timeout=timeout))
        self.client = client

    def head(self, key: str) -> Optional[ObjectInfo]:
        try:
            r = self.client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            status, code = _status_and_code(exc)
            if status == 404 or (code or "") in _NOT_FOUND:
                return None
            raise translate(exc, "HEAD") from None
        return ObjectInfo(int(r.get("ContentLength") or 0), str(r.get("ETag") or "").strip('"'))

    def open_get(self, key: str) -> Tuple[Optional[int], Any]:
        try:
            r = self.client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc, "GET") from None
        length = r.get("ContentLength")
        return (int(length) if length is not None else None), r["Body"]

    def put(self, key: str, data: bytes, content_type: Optional[str]) -> str:
        args: Dict[str, Any] = {"Bucket": self.bucket, "Key": key, "Body": data}
        if content_type:
            args["ContentType"] = content_type
        try:
            r = self.client.put_object(**args)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc, "PUT") from None
        return str(r.get("ETag") or "").strip('"')

    def list_prefix(self, prefix: str, max_keys: int = 5) -> List[str]:
        try:
            r = self.client.list_objects_v2(Bucket=self.bucket, Prefix=prefix, MaxKeys=max_keys)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc, "LIST") from None
        return [o["Key"] for o in r.get("Contents", [])]

    def head_bucket(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc, "HEAD bucket") from None


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _encode_segment(segment: str) -> str:
    # RFC 3986 (unreserved characters stay), same as the BE's encodeSegment
    return urllib.parse.quote(urllib.parse.unquote(segment), safe="-_.~")


def sign_request(method: str, url: str, access_key: str, secret_key: str, region: str, now: Optional[_dt.datetime] = None
                 ) -> Tuple[str, Dict[str, str]]:
    """AWS Signature V4 for a request without a body (GET / HEAD). Mirrors ``DOPAMS-BE/src/utils/object-store.ts``."""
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
    canonical_request = "\n".join([method, path, query, canonical_headers, signed_headers, EMPTY_BODY_HASH])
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


def sign_get(url: str, access_key: str, secret_key: str, region: str, now: Optional[_dt.datetime] = None
             ) -> Tuple[str, Dict[str, str]]:
    return sign_request("GET", url, access_key, secret_key, region, now)


class _UrllibBackend:
    """Read-only fallback (standard library): GET and HEAD with the same signer the backend uses."""

    name = "urllib"

    def __init__(self, endpoint: str, bucket: str, access_key: str, secret_key: str, region: str, timeout: float):
        self.root = f"{endpoint.rstrip('/')}/{bucket}"
        self.access_key, self.secret_key, self.region, self.timeout = access_key, secret_key, region, timeout

    def _request(self, method: str, key: str):
        url = f"{self.root}/{key}" if key else self.root + "/"
        signed_url, headers = sign_request(method, url, self.access_key, self.secret_key, self.region)
        return urllib.request.urlopen(urllib.request.Request(signed_url, headers=headers, method=method), timeout=self.timeout)

    @staticmethod
    def _error(exc: BaseException, what: str) -> FileServerError:
        if isinstance(exc, urllib.error.HTTPError):
            return FileServerError(f"HTTP {exc.code}", retryable=exc.code not in (400, 401, 403, 404), code=str(exc.code))
        return FileServerError(f"{what} failed: {type(exc).__name__}", retryable=True, code="network")

    def head(self, key: str) -> Optional[ObjectInfo]:
        try:
            with self._request("HEAD", key) as resp:
                return ObjectInfo(int(resp.headers.get("Content-Length") or 0), (resp.headers.get("ETag") or "").strip('"'))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise self._error(exc, "HEAD") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise self._error(exc, "HEAD") from None

    def open_get(self, key: str) -> Tuple[Optional[int], Any]:
        try:
            resp = self._request("GET", key)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise self._error(exc, "GET") from None
        length = resp.headers.get("Content-Length")
        return (int(length) if length and length.isdigit() else None), resp

    def put(self, key: str, data: bytes, content_type: Optional[str]) -> str:
        raise FileServerError("writing to MinIO needs boto3 (pip install -r ocr_batch/requirements.txt)", retryable=False,
                              code="no_boto3")

    def list_prefix(self, prefix: str, max_keys: int = 5) -> List[str]:
        import xml.etree.ElementTree as ET

        query = urllib.parse.urlencode({"list-type": "2", "prefix": prefix, "max-keys": str(max_keys)})
        url = f"{self.root}/?{query}"
        signed_url, headers = sign_request("GET", url, self.access_key, self.secret_key, self.region)
        try:
            with urllib.request.urlopen(urllib.request.Request(signed_url, headers=headers, method="GET"),
                                        timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            raise self._error(exc, "LIST") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise self._error(exc, "LIST") from None
        ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
        root = ET.fromstring(body)  # noqa: S314 - our own signed request to the configured MinIO endpoint, not third-party input
        return [el.text for el in root.findall("s3:Contents/s3:Key", ns) if el.text]

    def head_bucket(self) -> None:
        try:
            with self._request("HEAD", ""):
                return
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise self._error(exc, "HEAD bucket") from None


# ---------------------------------------------------------------------------------------------------------------------
# the store
# ---------------------------------------------------------------------------------------------------------------------
class ObjectStore:
    """One MinIO bucket, read side (``write=False``, the read key) or write side (``write=True``, the ``uploads/`` key)."""

    def __init__(self, settings, *, write: bool = False, retries: Optional[int] = None, backend: Any = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.settings = settings
        self.write = write
        self.retries = max(1, retries if retries is not None else settings.file_server_retries)
        self._backend_obj = backend
        self._sleep = sleep

    # -- plumbing ---------------------------------------------------------------------------------------------------
    @property
    def backend(self):
        if self._backend_obj is None:
            self._backend_obj = self._make_backend()
        return self._backend_obj

    @property
    def backend_name(self) -> str:
        return self.backend.name

    def _make_backend(self):
        s = self.settings
        access, secret = ((s.minio_upload_access_key, s.minio_upload_secret_key) if self.write
                          else (s.file_server_access_key, s.file_server_secret_key))
        if not (access and secret):
            names = "MINIO_UPLOAD_ACCESS_KEY / MINIO_UPLOAD_SECRET_KEY" if self.write else "FILE_SERVER_ACCESS_KEY / FILE_SERVER_SECRET_KEY"
            raise FileServerError(f"{names} are not set", retryable=False, code="no_key")
        if not s.minio_endpoint:
            raise FileServerError("no MinIO endpoint: set FILE_SERVER_BASE_URL or MINIO_ENDPOINT_URL", retryable=False, code="config")
        choice = s.file_client
        if choice in ("auto", "boto3"):
            try:
                import boto3  # noqa: F401
            except ImportError:
                if choice == "boto3" or self.write:
                    raise FileServerError("boto3 is not installed (pip install -r ocr_batch/requirements.txt)", retryable=False,
                                          code="no_boto3") from None
                choice = "urllib"
            else:
                choice = "boto3"
        if choice == "boto3":
            return _Boto3Backend(s.minio_endpoint, s.minio_bucket, access, secret, s.file_server_region, s.file_server_timeout)
        return _UrllibBackend(s.minio_endpoint, s.minio_bucket, access, secret, s.file_server_region, s.file_server_timeout)

    def _retrying(self, fn: Callable[[], T]) -> T:
        last: Optional[FileServerError] = None
        for attempt in range(1, self.retries + 1):
            try:
                return fn()
            except FileServerError as exc:
                if not exc.retryable:
                    raise
                last = exc
            if attempt < self.retries:
                self._sleep(min(2 ** attempt, 15))
        raise FileServerError(f"failed after {self.retries} attempts: {last}", retryable=True, code=last.code if last else None)

    def _full_key(self, key: str) -> str:
        clean = normalize_key(key)
        if clean is None:
            raise FileServerError("not an object key (empty, a disk path, or contains '..')", retryable=False, code="bad_key")
        return self.settings.minio_key_prefix + clean

    def object_url(self, key: str) -> str:
        """The URL the backend builds for this key (``FILE_SERVER_BASE_URL`` + key), segments percent-encoded."""
        return self.settings.file_server_base.rstrip("/") + "/" + _quote_key(normalize_key(key) or key)

    def _resolve_missing_extension(self, full_key: str) -> Optional[str]:
        """``full_key`` does not exist as given; the real object may be the same key plus a file extension that
        ``media_unified.resolved_relative_path`` does not record (see the module docstring). Lists that exact prefix and
        returns the one object directly under it (``full_key`` + an extension, no further ``/``) -- or None when there is not
        exactly one, so a missing or genuinely ambiguous file is never guessed at."""
        try:
            keys = self.backend.list_prefix(full_key, max_keys=5)
        except Exception:  # noqa: BLE001 - best-effort only: a backend/key without ListBucket just leaves the original error standing
            return None
        candidates = [k for k in keys if k != full_key and k.startswith(full_key + ".") and "/" not in k[len(full_key) + 1:]]
        return candidates[0] if len(candidates) == 1 else None

    # -- calls ------------------------------------------------------------------------------------------------------
    def head(self, key: str) -> Optional[ObjectInfo]:
        """HEAD. None = the object does not exist. Raises FileServerError for any other failure (unlike head_object)."""
        full = self._full_key(key)
        info = self._retrying(lambda: self.backend.head(full))
        if info is None:
            resolved = self._resolve_missing_extension(full)
            if resolved is not None:
                info = self._retrying(lambda: self.backend.head(resolved))
        return info

    def head_object(self, key: str) -> Tuple[bool, Optional[int]]:
        """``(exists, size)``; never raises (any failure reads as 'not there')."""
        try:
            info = self.head(key)
        except Exception:  # noqa: BLE001
            return False, None
        return (info is not None), (info.size if info else None)

    def head_bucket(self) -> None:
        self._retrying(lambda: self.backend.head_bucket())

    def get_bytes(self, key: str, max_bytes: int) -> Tuple[bytes, str]:
        """GetObject into memory. Returns ``(data, sha256)``; nothing is written to disk."""
        full = self._full_key(key)
        try:
            return self._retrying(lambda: self._get_once(full, max_bytes))
        except FileServerError as exc:
            if exc.code not in _NOT_FOUND:
                raise
            resolved = self._resolve_missing_extension(full)
            if resolved is None:
                raise
            return self._retrying(lambda: self._get_once(resolved, max_bytes))

    def _get_once(self, full_key: str, max_bytes: int) -> Tuple[bytes, str]:
        mb = max_bytes // (1024 * 1024)
        length, body = self.backend.open_get(full_key)
        try:
            if length is not None and length > max_bytes:
                raise FileServerError(f"file larger than {mb} MB", retryable=False, code="too_large")
            digest, chunks, size = hashlib.sha256(), [], 0
            try:
                while True:
                    chunk = body.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise FileServerError(f"file larger than {mb} MB", retryable=False, code="too_large")
                    digest.update(chunk)
                    chunks.append(chunk)
            except FileServerError:
                raise
            except Exception as exc:  # noqa: BLE001 - a connection dropped half way
                raise FileServerError(f"download interrupted: {type(exc).__name__}", retryable=True, code="network") from None
            if length is not None and size != length:
                raise FileServerError(f"download truncated ({size} of {length} bytes)", retryable=True, code="truncated")
            if size == 0:
                raise FileServerError("empty file", retryable=False, code="empty")
            return b"".join(chunks), digest.hexdigest()
        finally:
            try:
                body.close()
            except Exception:  # noqa: BLE001
                pass

    def put_bytes(self, key: str, data: bytes, content_type: Optional[str] = None) -> Dict[str, Any]:
        """PutObject under ``uploads/`` and confirm it with HEAD. An object that is already there with the SAME content counts as
        done (nothing is sent); one with DIFFERENT content is never overwritten (FileServerError, not retryable)."""
        logical = normalize_key(key)
        if logical is None or not logical.startswith(UPLOADS_PREFIX):
            raise FileServerError(f"refusing to write outside '{UPLOADS_PREFIX}'", retryable=False, code="forbidden_prefix")
        if not data:
            raise FileServerError("nothing to upload (empty file)", retryable=False, code="empty")
        full = self.settings.minio_key_prefix + logical
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        existing = self._retrying(lambda: self.backend.head(full))
        if existing is not None:
            md5_etag = len(existing.etag) == 32 and "-" not in existing.etag  # a plain (single part, unencrypted) upload
            if existing.size == len(data) and (not md5_etag or existing.etag.lower() == md5):
                return {"key": logical, "size": existing.size, "etag": existing.etag, "already_present": True, "confirmed": True}
            raise FileServerError("an object with this name already exists with different content; it was not overwritten",
                                  retryable=False, code="exists_different")
        etag = self._retrying(lambda: self.backend.put(full, data, content_type))
        done = self._retrying(lambda: self.backend.head(full))
        if done is None:
            raise FileServerError("upload could not be confirmed: HEAD does not find the object", retryable=True, code="unconfirmed")
        if done.size != len(data):
            raise FileServerError(f"upload failed verification (stored {done.size} bytes, sent {len(data)})", retryable=False,
                                  code="size_mismatch")
        return {"key": logical, "size": done.size, "etag": done.etag or etag, "already_present": False, "confirmed": True}


# ---------------------------------------------------------------------------------------------------------------------
# module-level API (one cached store per settings + side)
# ---------------------------------------------------------------------------------------------------------------------
@functools.lru_cache(maxsize=8)
def open_store(settings, write: bool = False) -> ObjectStore:
    return ObjectStore(settings, write=write)


def get_client(settings, write: bool = False):
    """The boto3 S3 client (SigV4, path-style) of the read or the write side."""
    backend = open_store(settings, write).backend
    if backend.name != "boto3":
        raise FileServerError("no boto3 client: boto3 is not in use", retryable=False, code="no_boto3")
    return backend.client


def head_object(settings, key: str) -> Tuple[bool, Optional[int]]:
    return open_store(settings).head_object(key)


def get_object_bytes(settings, key: str, max_bytes: int) -> Tuple[bytes, str]:
    return open_store(settings).get_bytes(key, max_bytes)


def put_object_bytes(settings, key: str, data: bytes, content_type: Optional[str] = None) -> Dict[str, Any]:
    return open_store(settings, True).put_bytes(key, data, content_type)


# ---------------------------------------------------------------------------------------------------------------------
# file type from the bytes (stored names have no extension)
# ---------------------------------------------------------------------------------------------------------------------
def _kind_of(head: bytes, open_zip: Callable[[], "zipfile.ZipFile"]) -> str:
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK"):
        try:
            with open_zip() as z:
                return "docx" if "word/document.xml" in set(z.namelist()) else "other"
        except Exception:  # noqa: BLE001
            return "other"
    if head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG") or head[:3] in (b"II*", b"MM\x00") or head.startswith(b"GIF8"):
        return "image"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "doc"
    return "other"


def detect_kind_bytes(data: bytes) -> str:
    """'pdf' | 'docx' | 'image' | 'doc' | 'other', from the document's own bytes."""
    return _kind_of(bytes(data[:8]), lambda: zipfile.ZipFile(io.BytesIO(data)))


def detect_kind(path: Path) -> str:
    """Same for a file on disk (local test files only; originals from MinIO never are)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except OSError:
        return "other"
    return _kind_of(head, lambda: zipfile.ZipFile(path))
