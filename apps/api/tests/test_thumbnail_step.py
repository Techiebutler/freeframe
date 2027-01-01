"""The thumbnail is the last step of a transcode, and never a reason to fail it.

The ladder is stored by then. Real ffmpeg reads the original from a small server
that checks its links as an object store does, so what is tested is the whole
job and not how the step is called.
"""
import asyncio
import http.server
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from packages.transcoder.base import TranscodeJob
from packages.transcoder.ffmpeg_transcoder import FFmpegTranscoder

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


class _Store:
    """An S3 client with one object, whose links stop working when told to."""

    def __init__(self, video: bytes):
        self.links = 0
        self.valid_from = 0
        self.uploaded = []
        self.refuse_jpg = False
        #: What happens while the encode runs. Called before the first upload.
        self.meanwhile = lambda: None
        store = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                link = int(self.path.rpartition("=")[2])
                asked = self.headers.get("Range")
                start = int(asked[len("bytes="):].partition("-")[0]) if asked else 0
                if link <= store.valid_from:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = video[start:]
                self.send_response(206 if asked else 200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                if asked:
                    self.send_header("Content-Range", f"bytes {start}-{len(video) - 1}/{len(video)}")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass  # ffmpeg has what it wanted

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def generate_presigned_url(self, *_args, **_kwargs):
        self.links += 1
        return f"http://127.0.0.1:{self.server.server_port}/in.mp4?X-Amz-Signature={self.links}"

    def upload_file(self, path, _bucket, key, ExtraArgs=None):
        if not self.uploaded:
            self.meanwhile()
        if self.refuse_jpg and key.endswith(".jpg"):
            raise RuntimeError("SlowDown")
        self.uploaded.append(key)

    def expire_links(self):
        self.valid_from = self.links

    def refuse_every_link(self):
        self.valid_from = 10**9


@pytest.fixture
def store(tmp_path):
    video = tmp_path / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    made = _Store(video.read_bytes())
    yield made
    made.server.shutdown()
    made.server.server_close()


def _transcode(store):
    job = TranscodeJob(
        media_id="m1", version_id="v1", input_s3_key="raw/in.mp4",
        output_s3_prefix="processed/m1/v1", qualities=["180p"],
    )
    return asyncio.run(FFmpegTranscoder(store, "bucket").transcode(job))


def _assert_the_ladder_is_stored(result, store):
    assert result.success, result.error
    assert result.hls_prefix == "processed/m1/v1"
    assert result.mp4_key in store.uploaded
    assert any(key.endswith("master.m3u8") for key in store.uploaded)


def test_an_encode_that_outlasts_its_link_still_gets_a_thumbnail(store):
    """A link is good for two hours and an encode may take four. The thumbnail
    read the original through the link signed before the encode, so the store
    answered 403 and a finished transcode was failed, and then retried."""
    store.meanwhile = store.expire_links

    result = _transcode(store)

    _assert_the_ladder_is_stored(result, store)
    assert result.thumbnail_keys == ["processed/m1/v1/thumbnail.jpg"]
    assert store.uploaded[-1] == "processed/m1/v1/thumbnail.jpg"


def test_an_original_that_cannot_be_read_again_costs_only_the_thumbnail(store, capsys):
    store.meanwhile = store.refuse_every_link

    result = _transcode(store)

    _assert_the_ladder_is_stored(result, store)
    assert result.thumbnail_keys == []
    log = capsys.readouterr().out
    assert "[transcoder] no thumbnail for processed/m1/v1: " in log
    assert "403" in log
    assert "X-Amz-Signature" not in log


def test_a_thumbnail_the_store_will_not_take_is_left_out(store, capsys):
    store.refuse_jpg = True

    result = _transcode(store)

    _assert_the_ladder_is_stored(result, store)
    assert result.thumbnail_keys == []
    assert "SlowDown" in capsys.readouterr().out


def test_a_store_that_goes_silent_cannot_hold_the_worker(store, tmp_path):
    """Nothing bounded the read at the start of the video, which is where a
    thumbnail comes from when the rest gives none."""
    seen = {}

    def run(cmd, timeout=None, label=""):
        seen.update(cmd=cmd, timeout=timeout)
        Path(cmd[-1].replace("%04d", "0001")).write_bytes(b"jpg")

    with patch("packages.transcoder.thumbnail.automatic_thumbnail", return_value=False), \
            patch.object(FFmpegTranscoder, "_run", staticmethod(run)):
        key = FFmpegTranscoder(store, "bucket")._build_thumbnail(
            "raw/in.mp4", tmp_path, "processed/m1/v1", 2.0, "thumbnail",
        )

    assert key == "processed/m1/v1/thumbnail.jpg"
    assert seen["timeout"]
    # Before the input, or ffmpeg takes it for the output's.
    assert seen["cmd"].index("-rw_timeout") < seen["cmd"].index("-i")
