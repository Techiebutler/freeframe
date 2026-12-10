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
