"""UploadPart, as the server sends it for the media import.

The browser sends its parts to a presigned URL; the importer reads a file from the mounted
media root and sends the parts itself. Each part has to carry its MD5 so the store can refuse
a damaged one, and it must not carry the CRC32 trailer that botocore adds by default, which
S3-compatible stores older than flexible checksums reject.
"""
import base64
import hashlib
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from apps.api.services import s3_service


def md5_header(body):
    return base64.b64encode(hashlib.md5(body).digest()).decode()


def test_a_part_is_sent_with_its_md5_on_the_client_made_for_it(monkeypatch):
    calls = []

    class _Client:
        def upload_part(self, **kwargs):
            calls.append(kwargs)
            return {"ETag": '"etag-1"'}

    monkeypatch.setattr(s3_service, "_get_upload_part_client", lambda: _Client())
    monkeypatch.setattr(
        s3_service, "get_s3_client",
        lambda: (_ for _ in ()).throw(AssertionError("the shared client must not send parts")),
    )
    body = b"one part of a video"

    etag = s3_service.upload_part("raw/p/a/v/original.mp4", "upload-1", 3, body)

    assert etag == '"etag-1"'
    assert calls == [{
        "Bucket": s3_service.settings.s3_bucket,
        "Key": "raw/p/a/v/original.mp4",
        "UploadId": "upload-1",
        "PartNumber": 3,
        "Body": body,
        "ContentMD5": md5_header(body),
    }]


def test_the_part_client_waits_for_a_slow_store_and_does_not_ask_for_checksums():
    config = s3_service._build_s3_client(s3_service._UPLOAD_PART_S3_CONFIG).meta.config

    assert (config.connect_timeout, config.read_timeout) == (10, 300)
    assert config.retries["total_max_attempts"] == 2
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"


@pytest.fixture
def storage(monkeypatch):
    """A store that answers UploadPart and keeps what it was sent."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_PUT(self):
            size = int(self.headers.get("Content-Length", 0))
            received.append({
                "path": self.path,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": self.rfile.read(size),
            })
            self.send_response(200)
            self.send_header("ETag", '"stored"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(s3_service.settings, "s3_storage", "minio")
    monkeypatch.setattr(s3_service.settings, "s3_endpoint", f"http://127.0.0.1:{server.server_port}")
    s3_service._get_upload_part_client.cache_clear()
    yield received
    s3_service._get_upload_part_client.cache_clear()
    server.shutdown()
    server.server_close()


def test_what_goes_over_the_wire_has_content_md5_and_no_checksum_trailer(storage):
    body = os.urandom(5000)

    etag = s3_service.upload_part("raw/p/a/v/original.mp4", "upload-1", 2, body)

    [request] = storage
    headers = request["headers"]
    assert etag == '"stored"'
    assert request["body"] == body
    assert "partnumber=2" in request["path"].lower()
    assert "uploadid=upload-1" in request["path"].lower()
    assert headers["content-md5"] == md5_header(body)
    assert [name for name in headers if name.startswith("x-amz-checksum")] == []
    assert "x-amz-sdk-checksum-algorithm" not in headers
    assert "x-amz-trailer" not in headers
    assert "aws-chunked" not in headers.get("content-encoding", "")
