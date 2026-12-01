"""MinIO access: settings mapping, key rules, GetObject into memory, PutObject + HEAD confirm, error handling.

Unit tests use a fake backend (no network, no boto3). The ``moto`` tests talk real HTTP (SigV4, path-style) to a local S3
emulator and are skipped where boto3 / moto are not installed."""

import hashlib
import io
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from ocr_batch import fileserver
from ocr_batch.config import load_settings, parse_file_server_base
from ocr_batch.fileserver import FileServerError, ObjectInfo, ObjectStore, normalize_key


def _settings(tmp_path, **env):
    base = {"BATCH_DATA_DIR": str(tmp_path / "data"), "BATCH_OUTPUT_DIR": str(tmp_path / "out"),
            "FILE_SERVER_BASE_URL": "http://minio.test:9000/files/", "FILE_SERVER_ACCESS_KEY": "read-ak",
            "FILE_SERVER_SECRET_KEY": "read-sk", "MINIO_UPLOAD_ACCESS_KEY": "up-ak", "MINIO_UPLOAD_SECRET_KEY": "up-sk"}
    base.update(env)
    return load_settings({k: v for k, v in base.items()})


# ---------------------------------------------------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------------------------------------------------
def test_endpoint_bucket_and_prefix_come_from_the_file_server_url():
    assert parse_file_server_base("http://192.168.103.106:9000/files/") == ("http://192.168.103.106:9000", "files", "")
    assert parse_file_server_base("https://m.example/files/sub/dir") == ("https://m.example", "files", "sub/dir/")
    assert parse_file_server_base("http://h:9000") == ("http://h:9000", "", "")


def test_minio_settings_override_and_default(tmp_path):
    s = _settings(tmp_path)
    assert (s.minio_endpoint, s.minio_bucket, s.minio_key_prefix, s.file_server_region) == ("http://minio.test:9000", "files", "", "us-east-1")
    s = _settings(tmp_path, MINIO_ENDPOINT_URL="http://other:9100/", MINIO_BUCKET="b2", MINIO_REGION="eu-1")
    assert (s.minio_endpoint, s.minio_bucket, s.file_server_region) == ("http://other:9100", "b2", "eu-1")
    assert _settings(tmp_path, FILE_SERVER_REGION="ap-1", MINIO_REGION="eu-1").file_server_region == "ap-1"


def test_read_and_write_keys_are_separate_and_the_etl_key_is_not_used_for_reading_by_default(tmp_path):
    s = _settings(tmp_path, FILE_SERVER_ACCESS_KEY="", FILE_SERVER_SECRET_KEY="", MINIO_ACCESS_KEY="etl-ak", MINIO_SECRET_KEY="etl-sk")
    assert not s.configured_for_files                           # the ETL's full-bucket key is never picked up silently
    s = _settings(tmp_path, FILE_SERVER_ACCESS_KEY="", FILE_SERVER_SECRET_KEY="", MINIO_ACCESS_KEY="etl-ak", MINIO_SECRET_KEY="etl-sk",
                  MINIO_KEY_IS_READ_ONLY="yes")
    assert s.configured_for_files and s.file_server_access_key == "etl-ak"   # only when the operator says it is read-only
    s = _settings(tmp_path)
    assert (s.file_server_access_key, s.minio_upload_access_key) == ("read-ak", "up-ak") and s.configured_for_uploads
    assert s.image_upload_target == "minio"
    assert _settings(tmp_path, MINIO_UPLOAD_ACCESS_KEY="", TOMCAT_FILE_UPLOAD_URL="http://t/u").image_upload_target == "tomcat"
    assert _settings(tmp_path, MINIO_UPLOAD_ACCESS_KEY="").image_upload_target == ""


def test_automatic_loading_needs_both_switches(tmp_path):
    assert not _settings(tmp_path).auto_persist_enabled
    assert not _settings(tmp_path, BATCH_AUTO_PERSIST="yes").auto_persist_enabled          # the kill switch is still off
    assert not _settings(tmp_path, BATCH_ALLOW_DB_WRITES="yes").auto_persist_enabled
    assert _settings(tmp_path, BATCH_AUTO_PERSIST="yes", BATCH_ALLOW_DB_WRITES="yes").auto_persist_enabled
    assert not _settings(tmp_path, BATCH_AUTO_PERSIST="yes", BATCH_ALLOW_DB_WRITES="true").auto_persist_enabled  # kill switch is exactly 'yes'


# ---------------------------------------------------------------------------------------------------------------------
# keys
# ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("interrogations/interrogationreport/ab12.pdf", "interrogations/interrogationreport/ab12.pdf"),
    ("  /chargesheets/x.pdf ", "chargesheets/x.pdf"),
    ("uploads/IR_54_Documents/A B-1/photograph-A B.jpeg", "uploads/IR_54_Documents/A B-1/photograph-A B.jpeg"),
    (None, None), ("", None), ("   ", None), ("/", None),
    ("C:\\files\\a.pdf", None), ("D:/media/a.pdf", None), ("\\\\nas\\share\\a.pdf", None), ("a\\b.pdf", None),   # disk paths are never keys
    ("a/../b.pdf", None), ("../a.pdf", None), ("a/./b.pdf", None), ("a/b\n.pdf", None),
])
def test_only_a_real_object_key_is_accepted(raw, expected):
    assert normalize_key(raw) == expected


# ---------------------------------------------------------------------------------------------------------------------
# the store, with a fake backend
# ---------------------------------------------------------------------------------------------------------------------
class FakeBackend:
    name = "fake"

    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.calls = []
        self.fail_next = []          # exceptions raised by the next calls, in order
        self.truncate = 0            # the next N GETs deliver fewer bytes than announced

    def _maybe_fail(self):
        if self.fail_next:
            raise self.fail_next.pop(0)

    def head(self, key):
        self.calls.append(("head", key))
        self._maybe_fail()
        data = self.objects.get(key)
        return None if data is None else ObjectInfo(len(data), hashlib.md5(data).hexdigest())

    def open_get(self, key):
        self.calls.append(("get", key))
        self._maybe_fail()
        if key not in self.objects:
            raise FileServerError("HTTP 404", retryable=False, code="NoSuchKey")
        data = self.objects[key]
        if self.truncate:
            self.truncate -= 1
            return len(data), io.BytesIO(data[: len(data) // 2])
        return len(data), io.BytesIO(data)

    def put(self, key, data, content_type):
        self.calls.append(("put", key, content_type))
        self._maybe_fail()
        self.objects[key] = data
        return hashlib.md5(data).hexdigest()

    def list_prefix(self, prefix, max_keys=5):
        self.calls.append(("list", prefix))
        self._maybe_fail()
        return sorted(k for k in self.objects if k.startswith(prefix))[:max_keys]

    def head_bucket(self):
        self.calls.append(("head_bucket",))
        self._maybe_fail()


def _store(tmp_path, backend=None, write=False, retries=3, **env):
    sleeps = []
    store = ObjectStore(_settings(tmp_path, **env), write=write, retries=retries, backend=backend or FakeBackend(), sleep=sleeps.append)
    store.sleeps = sleeps
    return store


def test_get_bytes_returns_the_content_and_its_sha256_and_writes_nothing(tmp_path, monkeypatch):
    data = b"%PDF-1.7 " + b"x" * 3_000_000          # larger than one read chunk
    store = _store(tmp_path, FakeBackend({"chargesheets/a.pdf": data}))
    monkeypatch.chdir(tmp_path)
    real_open = open

    def no_files(file, mode="r", *a, **k):          # any attempt to create or write a file fails the test
        assert not set(mode) & set("wax+"), f"tried to write {file}"
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", no_files)
    got, sha = store.get_bytes("chargesheets/a.pdf", 60 * 1024 * 1024)
    assert got == data and sha == hashlib.sha256(data).hexdigest()
    assert store.backend.calls == [("get", "chargesheets/a.pdf")]
    assert sorted(p.name for p in tmp_path.iterdir()) == []   # (tmp_path is empty: no data / out folder was created either)


def test_the_key_prefix_of_the_base_url_is_applied(tmp_path):
    store = _store(tmp_path, FakeBackend({"sub/dir/x.pdf": b"%PDF"}), FILE_SERVER_BASE_URL="http://minio.test:9000/files/sub/dir/")
    assert store.get_bytes("x.pdf", 1024)[0] == b"%PDF"
    # the URL the backend builds is base + key, so a prefix in the base URL is part of every object's address
    assert store.object_url("uploads/A B/p.jpg") == "http://minio.test:9000/files/sub/dir/uploads/A%20B/p.jpg"
    writer = _store(tmp_path, FakeBackend(), write=True, FILE_SERVER_BASE_URL="http://minio.test:9000/files/sub/dir/")
    writer.put_bytes("uploads/a.jpg", b"x")
    assert [c[1] for c in writer.backend.calls if c[0] == "put"] == ["sub/dir/uploads/a.jpg"]


def test_a_file_over_the_limit_is_refused_without_reading_it(tmp_path):
    class Spy(io.BytesIO):
        reads = 0

        def read(self, n=-1):
            Spy.reads += 1
            return super().read(n)

    backend = FakeBackend({"k": b"x" * 5000})
    backend.open_get = lambda key: (5000, Spy(b"x" * 5000))
    with pytest.raises(FileServerError, match="larger than 0 MB") as exc:
        _store(tmp_path, backend).get_bytes("k", 1000)
    assert exc.value.retryable is False and Spy.reads == 0
    # an announced length can be missing or wrong: the limit is enforced while reading, too
    backend.open_get = lambda key: (None, io.BytesIO(b"x" * 5000))
    with pytest.raises(FileServerError, match="larger than") as exc:
        _store(tmp_path, backend).get_bytes("k", 1000)
    assert exc.value.retryable is False


def test_empty_missing_and_forbidden_files_are_not_retried(tmp_path):
    backend = FakeBackend({"empty": b""})
    store = _store(tmp_path, backend)
    backend.calls.clear()
    with pytest.raises(FileServerError, match="empty file") as exc:
        store.get_bytes("empty", 1024)
    assert exc.value.retryable is False and len(backend.calls) == 1 and store.sleeps == []
    backend.calls.clear()
    # a true 404 also tries to resolve a missing extension (see below); nothing matches, so the original error stands
    with pytest.raises(FileServerError, match="404") as exc:
        store.get_bytes("nothere", 1024)
    assert exc.value.retryable is False and backend.calls == [("get", "nothere"), ("list", "nothere")] and store.sleeps == []


def test_a_key_missing_its_extension_is_resolved_by_listing_the_exact_prefix(tmp_path):
    # media_unified.resolved_relative_path lacks the extension for IR / plain charge-sheet uploads; the real object has it
    backend = FakeBackend({"chargesheets/28046315-abcd.pdf": b"%PDF charge sheet"})
    store = _store(tmp_path, backend)
    data, sha = store.get_bytes("chargesheets/28046315-abcd", 1024)
    assert data == b"%PDF charge sheet" and sha == hashlib.sha256(data).hexdigest()
    assert backend.calls == [("get", "chargesheets/28046315-abcd"), ("list", "chargesheets/28046315-abcd"),
                             ("get", "chargesheets/28046315-abcd.pdf")]


def test_head_and_head_object_resolve_a_missing_extension_too(tmp_path):
    backend = FakeBackend({"interrogations/interrogationreport/r1.pdf": b"%PDF ir"})
    store = _store(tmp_path, backend)
    info = store.head("interrogations/interrogationreport/r1")
    assert info == ObjectInfo(len(b"%PDF ir"), hashlib.md5(b"%PDF ir").hexdigest())
    assert store.head_object("interrogations/interrogationreport/r1") == (True, len(b"%PDF ir"))


def test_extension_resolution_never_guesses_when_ambiguous_or_truly_missing(tmp_path):
    backend = FakeBackend({"chargesheets/x.pdf": b"a", "chargesheets/x.docx": b"b"})
    store = _store(tmp_path, backend)
    with pytest.raises(FileServerError, match="404"):           # two candidates: refuse to pick one
        store.get_bytes("chargesheets/x", 1024)
    assert store.head("chargesheets/y") is None                 # no candidate at all: stays "not found"
    # a sibling file sharing the same prefix text (not this file plus an extension) is never mistaken for a match
    backend2 = FakeBackend({"chargesheets/x-2.pdf": b"a"})
    assert _store(tmp_path, backend2).head("chargesheets/x") is None


def test_extension_resolution_is_not_tried_for_errors_that_are_not_not_found(tmp_path):
    backend = FakeBackend({"chargesheets/x.pdf": b"%PDF"})
    store = _store(tmp_path, backend)
    backend.fail_next = [FileServerError("forbidden", retryable=False, code="403")]
    with pytest.raises(FileServerError, match="forbidden") as exc:
        store.get_bytes("chargesheets/x", 1024)
    assert exc.value.retryable is False and [c[0] for c in backend.calls] == ["get"]   # no "list" attempted


def test_transient_failures_are_retried_with_backoff_then_reported_as_retryable(tmp_path):
    store = _store(tmp_path, FakeBackend({"k": b"%PDF data"}))
    store.backend.fail_next = [FileServerError("HTTP 503", retryable=True), FileServerError("network", retryable=True)]
    assert store.get_bytes("k", 1024)[0] == b"%PDF data"             # third attempt works
    assert store.sleeps == [2, 4]
    store.backend.fail_next = [FileServerError("HTTP 500", retryable=True)] * 5
    with pytest.raises(FileServerError, match="failed after 3 attempts") as exc:
        store.get_bytes("k", 1024)
    assert exc.value.retryable is True


def test_a_truncated_download_is_detected_and_fetched_again(tmp_path):
    backend = FakeBackend({"k": b"0123456789" * 100})
    backend.truncate = 1
    got, sha = _store(tmp_path, backend).get_bytes("k", 1 << 20)
    assert got == b"0123456789" * 100 and sha == hashlib.sha256(got).hexdigest()
    assert [c[0] for c in backend.calls] == ["get", "get"]


def test_a_disk_path_or_traversal_is_not_sent_to_the_server(tmp_path):
    backend = FakeBackend()
    store = _store(tmp_path, backend)
    for bad in ("C:\\x\\a.pdf", "../a.pdf", ""):
        with pytest.raises(FileServerError, match="not an object key") as exc:
            store.get_bytes(bad, 1024)
        assert exc.value.retryable is False
    assert backend.calls == [] and store.head_object("C:\\x\\a.pdf") == (False, None)


def test_head_object_never_raises(tmp_path):
    backend = FakeBackend({"k": b"abc"})
    store = _store(tmp_path, backend)
    assert store.head_object("k") == (True, 3) and store.head_object("nope") == (False, None)
    backend.fail_next = [RuntimeError("boom")] * 3
    assert store.head_object("k") == (False, None)


def test_put_stores_under_uploads_and_confirms_with_head(tmp_path):
    backend = FakeBackend()
    store = _store(tmp_path, backend, write=True)
    done = store.put_bytes("uploads/IR_54_Documents/Case 1/photograph-Case 1.jpeg", b"\xff\xd8 jpeg", "image/jpeg")
    assert done["confirmed"] and done["already_present"] is False and done["size"] == 7
    assert [c[0] for c in backend.calls] == ["head", "put", "head"]       # exists? -> put -> confirm
    assert backend.calls[1][2] == "image/jpeg"


def test_put_never_leaves_uploads_and_never_overwrites(tmp_path):
    backend = FakeBackend({"chargesheets/x.pdf": b"%PDF original"})
    store = _store(tmp_path, backend, write=True)
    for key in ("chargesheets/x.pdf", "x.jpg", "uploads/../chargesheets/x.pdf", "uploadsX/a.jpg", "/other/uploads/a"):
        with pytest.raises(FileServerError, match="outside 'uploads/'") as exc:
            store.put_bytes(key, b"data")
        assert exc.value.retryable is False
    assert backend.calls == [] and backend.objects["chargesheets/x.pdf"] == b"%PDF original"
    with pytest.raises(FileServerError, match="empty"):
        store.put_bytes("uploads/a.jpg", b"")


def test_an_identical_object_already_there_counts_as_stored_a_different_one_is_never_replaced(tmp_path):
    backend = FakeBackend({"uploads/a/p.jpg": b"same bytes"})
    store = _store(tmp_path, backend, write=True)
    done = store.put_bytes("uploads/a/p.jpg", b"same bytes")
    assert done["already_present"] is True and [c[0] for c in backend.calls] == ["head"]   # nothing was sent
    with pytest.raises(FileServerError, match="different content") as exc:
        store.put_bytes("uploads/a/p.jpg", b"other bytes")
    assert exc.value.retryable is False and exc.value.code == "exists_different"
    assert backend.objects["uploads/a/p.jpg"] == b"same bytes"


def test_an_upload_that_cannot_be_confirmed_is_an_error(tmp_path):
    class Lossy(FakeBackend):
        def put(self, key, data, content_type):
            self.calls.append(("put", key))
            self.objects[key] = data[:-1]                  # the server kept one byte less
            return "etag"

    with pytest.raises(FileServerError, match="failed verification") as exc:
        _store(tmp_path, Lossy(), write=True).put_bytes("uploads/a.jpg", b"1234567890")
    assert exc.value.retryable is False

    class Vanishing(FakeBackend):
        def put(self, key, data, content_type):
            self.calls.append(("put", key))
            return "etag"                                  # accepted, but not there afterwards

    with pytest.raises(FileServerError, match="could not be confirmed") as exc:
        _store(tmp_path, Vanishing(), write=True, retries=1).put_bytes("uploads/a.jpg", b"1234567890")
    assert exc.value.retryable is True


def test_writing_needs_its_own_key_and_boto3(tmp_path):
    s = _settings(tmp_path, MINIO_UPLOAD_ACCESS_KEY="", MINIO_UPLOAD_SECRET_KEY="")
    with pytest.raises(FileServerError, match="MINIO_UPLOAD_ACCESS_KEY") as exc:
        ObjectStore(s, write=True).put_bytes("uploads/a.jpg", b"x")
    assert exc.value.retryable is False
    # the read-only fallback client cannot write
    ro = ObjectStore(_settings(tmp_path, FILE_SERVER_CLIENT="urllib"), write=True)
    # (it is built from the UPLOAD key; the urllib backend refuses PutObject)
    with pytest.raises(FileServerError, match="needs boto3"):
        ro.backend.put("uploads/a.jpg", b"x", None)
    with pytest.raises(FileServerError, match="no MinIO endpoint"):
        ObjectStore(_settings(tmp_path, FILE_SERVER_BASE_URL="not a url"), write=False).backend


# ---------------------------------------------------------------------------------------------------------------------
# error translation
# ---------------------------------------------------------------------------------------------------------------------
class ClientErr(Exception):
    def __init__(self, status, code):
        super().__init__("message that must never be shown: secret-key-123")
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}, "Error": {"Code": code}}


@pytest.mark.parametrize("status,code,retryable", [(404, "NoSuchKey", False), (403, "AccessDenied", False), (403, "SignatureDoesNotMatch", False),
                                                   (400, "KeyTooLongError", False), (500, "InternalError", True), (503, "SlowDown", True),
                                                   (429, "TooManyRequests", True)])
def test_server_answers_are_classified_without_leaking_their_text(status, code, retryable):
    err = fileserver.translate(ClientErr(status, code), "GET")
    assert err.retryable is retryable and str(status) in str(err) and "secret" not in str(err)


def test_connection_and_configuration_problems_are_classified():
    class EndpointConnectionError(Exception):
        pass

    class NoCredentialsError(Exception):
        pass

    assert fileserver.translate(EndpointConnectionError("x"), "GET").retryable is True
    assert fileserver.translate(ConnectionResetError("x"), "GET").retryable is True
    assert fileserver.translate(NoCredentialsError("x"), "GET").retryable is False
    assert fileserver.translate(ValueError("bad endpoint"), "GET").retryable is False


def test_the_boto3_backend_maps_head_get_put_onto_the_client_calls(tmp_path):
    class Body(io.BytesIO):
        pass

    class FakeS3:
        def __init__(self):
            self.objects, self.calls = {}, []

        def head_object(self, Bucket, Key):
            self.calls.append(("head", Bucket, Key))
            if Key not in self.objects:
                raise ClientErr(404, "404")
            return {"ContentLength": len(self.objects[Key]), "ETag": '"abc"'}

        def get_object(self, Bucket, Key):
            self.calls.append(("get", Bucket, Key))
            if Key not in self.objects:
                raise ClientErr(404, "NoSuchKey")
            return {"ContentLength": len(self.objects[Key]), "Body": Body(self.objects[Key])}

        def put_object(self, Bucket, Key, Body, ContentType=None):
            self.calls.append(("put", Bucket, Key, ContentType))
            self.objects[Key] = Body
            return {"ETag": '"def"'}

        def list_objects_v2(self, Bucket, Prefix, MaxKeys=5):
            self.calls.append(("list", Bucket, Prefix))
            keys = sorted(k for k in self.objects if k.startswith(Prefix))[:MaxKeys]
            return {"Contents": [{"Key": k} for k in keys]}

        def head_bucket(self, Bucket):
            self.calls.append(("head_bucket", Bucket))
            raise ClientErr(403, "403")

    client = FakeS3()
    be = fileserver._Boto3Backend("http://x", "files", "a", "s", "us-east-1", 5.0, client=client)
    assert be.head("nope") is None                                         # 404 is "not there", not an error
    assert be.put("uploads/a.jpg", b"123", "image/jpeg") == "def"
    assert be.head("uploads/a.jpg") == ObjectInfo(3, "abc")
    length, body = be.open_get("uploads/a.jpg")
    assert length == 3 and body.read() == b"123"
    with pytest.raises(FileServerError) as exc:
        be.open_get("missing")
    assert exc.value.retryable is False and exc.value.code == "NoSuchKey"
    assert be.list_prefix("uploads/a") == ["uploads/a.jpg"] and be.list_prefix("nope/") == []
    with pytest.raises(FileServerError) as exc:
        be.head_bucket()
    assert exc.value.code == "403"                                          # doctor treats this as "key has no ListBucket"
    assert all(c[1] == "files" for c in client.calls if c[0] != "head_bucket")


# ---------------------------------------------------------------------------------------------------------------------
# real HTTP: boto3 (SigV4, path-style) against an S3 emulator
# ---------------------------------------------------------------------------------------------------------------------
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def s3_server():
    boto3 = pytest.importorskip("boto3")
    server_mod = pytest.importorskip("moto.server")
    port = _free_port()
    server = server_mod.ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    client = boto3.client("s3", endpoint_url=f"http://127.0.0.1:{port}", aws_access_key_id="x", aws_secret_access_key="y", region_name="us-east-1")
    client.create_bucket(Bucket="files")
    client.put_object(Bucket="files", Key="interrogations/interrogationreport/r1.pdf", Body=b"%PDF-1.7 report" + b"." * 2_500_000)
    client.put_object(Bucket="files", Key="chargesheets/c 1.pdf", Body=b"%PDF-1.4 charge sheet")
    client.put_object(Bucket="files", Key="chargesheets/empty.pdf", Body=b"")
    yield port
    server.stop()


def _live(tmp_path, port, **env):
    return _settings(tmp_path, FILE_SERVER_BASE_URL=f"http://127.0.0.1:{port}/files/", **env)


def test_boto3_reads_into_memory_over_http(tmp_path, s3_server):
    store = ObjectStore(_live(tmp_path, s3_server), retries=1)
    assert store.backend_name == "boto3"
    store.head_bucket()
    data, sha = store.get_bytes("interrogations/interrogationreport/r1.pdf", 60 * 1024 * 1024)
    assert data.startswith(b"%PDF-1.7 report") and len(data) == len(b"%PDF-1.7 report") + 2_500_000   # more than one read chunk
    assert sha == hashlib.sha256(data).hexdigest()
    assert store.get_bytes("chargesheets/c 1.pdf", 1024)[0] == b"%PDF-1.4 charge sheet"      # a space in the key
    assert store.head_object("chargesheets/c 1.pdf") == (True, 21) and store.head_object("chargesheets/zzz.pdf") == (False, None)
    with pytest.raises(FileServerError) as exc:
        store.get_bytes("chargesheets/zzz.pdf", 1024)
    assert exc.value.retryable is False and "404" in str(exc.value)
    # resolved_relative_path without its extension (the live bug): a real ListObjectsV2 finds the one match
    assert store.get_bytes("chargesheets/c 1", 1024)[0] == b"%PDF-1.4 charge sheet"
    assert store.head_object("chargesheets/c 1") == (True, 21)
    with pytest.raises(FileServerError, match="empty file"):
        store.get_bytes("chargesheets/empty.pdf", 1024)
    with pytest.raises(FileServerError, match="larger than"):
        store.get_bytes("interrogations/interrogationreport/r1.pdf", 1 << 20)
    assert not list(tmp_path.glob("*.pdf"))                                                    # nothing was written


def test_boto3_puts_a_photograph_and_confirms_it_over_http(tmp_path, s3_server):
    settings = _live(tmp_path, s3_server)
    writer = ObjectStore(settings, write=True, retries=1)
    key = "uploads/IR_54_Documents/Medchal-Alwal PS-742-2025-Ravi Kumar/photograph-Medchal-Alwal PS-742-2025-Ravi Kumar.jpeg"
    first = writer.put_bytes(key, b"\xff\xd8\xff photo", "image/jpeg")
    assert first["already_present"] is False and first["size"] == len(b"\xff\xd8\xff photo")
    again = writer.put_bytes(key, b"\xff\xd8\xff photo", "image/jpeg")
    assert again["already_present"] is True                                                      # idempotent: not sent twice
    with pytest.raises(FileServerError, match="different content"):
        writer.put_bytes(key, b"another photo")
    assert ObjectStore(settings, retries=1).get_bytes(key, 1024)[0] == b"\xff\xd8\xff photo"     # readable with the read side
    with pytest.raises(FileServerError, match="outside 'uploads/'"):
        writer.put_bytes("chargesheets/c 1.pdf", b"overwrite attempt")
    assert ObjectStore(settings, retries=1).get_bytes("chargesheets/c 1.pdf", 1024)[0] == b"%PDF-1.4 charge sheet"
    assert writer.object_url(key) == f"http://127.0.0.1:{s3_server}/files/uploads/IR_54_Documents/" \
        "Medchal-Alwal%20PS-742-2025-Ravi%20Kumar/photograph-Medchal-Alwal%20PS-742-2025-Ravi%20Kumar.jpeg"


def test_the_builtin_client_reads_the_same_objects_over_http(tmp_path, s3_server):
    store = ObjectStore(_live(tmp_path, s3_server, FILE_SERVER_CLIENT="urllib"), retries=1)
    assert store.backend_name == "urllib"
    store.head_bucket()
    assert store.get_bytes("chargesheets/c 1.pdf", 1024)[0] == b"%PDF-1.4 charge sheet"
    assert store.head_object("chargesheets/c 1.pdf") == (True, 21) and store.head_object("chargesheets/zzz.pdf") == (False, None)
    with pytest.raises(FileServerError) as exc:
        store.get_bytes("chargesheets/zzz.pdf", 1024)
    assert exc.value.retryable is False
    # the urllib fallback's own ListObjectsV2 (signed GET + XML) resolves a missing extension too
    assert store.get_bytes("chargesheets/c 1", 1024)[0] == b"%PDF-1.4 charge sheet"
    assert store.head_object("chargesheets/c 1") == (True, 21)


# ---------------------------------------------------------------------------------------------------------------------
# the built-in client signs requests (stub server, no S3 emulator needed)
# ---------------------------------------------------------------------------------------------------------------------
def test_the_builtin_client_signs_every_request_and_maps_http_errors(tmp_path):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _answer(self):
            seen.append((self.command, self.path, self.headers.get("Authorization", ""), self.headers.get("x-amz-date", "")))
            if "forbidden" in self.path:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif "missing" in self.path:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = b"%PDF-1.7 ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"e1"')
                self.end_headers()
                if self.command == "GET":
                    self.wfile.write(body)

        do_GET = do_HEAD = _answer

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        store = ObjectStore(_settings(tmp_path, FILE_SERVER_BASE_URL=f"http://127.0.0.1:{srv.server_port}/files/", FILE_SERVER_CLIENT="urllib"), retries=1)
        assert store.get_bytes("a b/c.pdf", 1024)[0] == b"%PDF-1.7 ok"
        assert store.head("a b/c.pdf") == ObjectInfo(11, "e1") and store.head("missing/x.pdf") is None
        with pytest.raises(FileServerError) as exc:
            store.get_bytes("forbidden/x.pdf", 1024)
        assert exc.value.retryable is False and "403" in str(exc.value)
    finally:
        srv.shutdown()
    assert seen[0][1] == "/files/a%20b/c.pdf"                                                       # path-style, segments encoded
    assert all(a.startswith("AWS4-HMAC-SHA256 Credential=read-ak/") and d for _m, _p, a, d in seen)  # every request is signed
    assert "read-sk" not in "".join(a for _m, _p, a, _d in seen)                                    # and the secret is not in it
    assert {m for m, *_ in seen} == {"GET", "HEAD"}
