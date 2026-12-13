"""ffmpeg must not follow a playlist an uploader planted.

An HLS playlist uploaded as media made the worker fetch every segment URL it
named, from any host, and read the stream back through the probe. These run the
real ffprobe on a local playlist: refused by name with the policy, and (as the
control that keeps the first assertion from being vacuous) opened as `hls`
without it.
"""
import json
import shutil
import subprocess

import pytest

from packages.transcoder.input_policy import UPLOAD_DEMUXERS, upload_input_args

pytestmark = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="needs ffprobe")

_PLAYLIST = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
    "#EXTINF:3.0,\nseg.ts\n#EXT-X-ENDLIST\n"
)


def _probe(path, *extra):
    return subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", *extra, "-show_format", str(path)],
        capture_output=True, text=True, timeout=60,
    )


@pytest.fixture
def playlist(tmp_path):
    # A segment ffmpeg can read, so the control really opens as HLS.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x48:d=1",
         "-c:v", "mpeg2video", "-f", "mpegts", str(tmp_path / "seg.ts")],
        check=True, timeout=60,
    )
    path = tmp_path / "original.m3u8"
    path.write_text(_PLAYLIST)
    return path


def test_without_the_policy_a_playlist_opens_as_hls(playlist):
    result = _probe(playlist)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["format"]["format_name"] == "hls"


def test_the_policy_refuses_a_playlist_before_it_is_read(playlist):
    result = _probe(playlist, *upload_input_args(local=True))
    assert result.returncode != 0
    assert "Format not on whitelist" in result.stderr


def test_the_policy_still_opens_real_media(tmp_path):
    path = tmp_path / "in.audio"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x48:d=1",
         "-c:v", "libx264", "-f", "mp4", str(path)],
        check=True, timeout=60,
    )
    result = _probe(path, *upload_input_args(local=True))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", ["hls", "dash", "concat", "imf", "sdp", "ffmetadata"])
def test_no_demuxer_that_opens_other_inputs_is_listed(name):
    assert name not in UPLOAD_DEMUXERS


# The chosen-thumbnail path (#712) reads the original in the API process, over
# its presigned URL. Served here over real HTTP, so the remote protocol list is
# the one in force and a segment request would show up in the log.

import functools
import http.server
import threading


@pytest.fixture
def served(tmp_path):
    """Serve tmp_path over HTTP; yields (base_url, requested_paths)."""
    requested: list[str] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            super().do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(tmp_path)),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requested
    finally:
        server.shutdown()
        server.server_close()


def test_a_chosen_thumbnail_refuses_a_planted_playlist(playlist, served, tmp_path):
    from packages.transcoder.thumbnail import ThumbnailError, render_frame

    base, requested = served
    with pytest.raises(ThumbnailError):
        render_frame(f"{base}/original.m3u8?X-Amz-Signature=x", 0.5, tmp_path / "t.jpg")
    assert not any(p.startswith("/seg.ts") for p in requested), requested


def test_without_the_policy_a_chosen_thumbnail_follows_the_playlist(
    playlist, served, tmp_path, monkeypatch,
):
    # The control: the same call with the policy taken out fetches the segment
    # and makes a thumbnail of it, so the refusal above is the policy's doing.
    from packages.transcoder import thumbnail

    monkeypatch.setattr(thumbnail, "upload_input_args", lambda **_: [])
    base, requested = served
    out = tmp_path / "t.jpg"
    thumbnail.render_frame(f"{base}/original.m3u8?X-Amz-Signature=x", 0.5, out)
    assert out.stat().st_size > 0
    assert any(p.startswith("/seg.ts") for p in requested), requested


def test_a_chosen_thumbnail_still_reads_a_real_original_over_http(served, tmp_path):
    from packages.transcoder.thumbnail import render_frame

    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )
    base, _ = served
    out = tmp_path / "t.jpg"
    render_frame(f"{base}/clip.mp4?X-Amz-Signature=x", 1.0, out)
    assert out.stat().st_size > 0
