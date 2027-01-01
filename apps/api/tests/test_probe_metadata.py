"""parse_probe_metadata (#124): fps fraction handling, 0/0 guard, duration fallback."""
import json
import shutil
import subprocess

import pytest

from packages.transcoder.ffmpeg_transcoder import parse_probe_metadata


def test_fractional_ntsc_rate():
    meta = parse_probe_metadata({
        "streams": [{"r_frame_rate": "30000/1001", "width": 1920, "height": 1080, "duration": "10.5"}],
        "format": {"duration": "10.5"},
    })
    assert abs(meta.fps - 29.97002997) < 1e-6
    assert meta.width == 1920 and meta.height == 1080
    assert meta.duration_seconds == 10.5


def test_zero_denominator_rate_is_guarded():
    meta = parse_probe_metadata({"streams": [{"r_frame_rate": "0/0", "width": 640, "height": 480}]})
    assert meta.fps == 0.0


def test_a_time_base_is_not_taken_for_a_frame_rate():
    # What ffprobe says of 30 fps clips with a few milliseconds of jitter: the
    # track's time base as r_frame_rate, and the rate itself as the average.
    for r_frame_rate, avg_frame_rate in [
        ("90000/1", "810000/26989"),   # MP4
        ("600/1", "36000/1199"),       # QuickTime
        ("60000/1", "3600000/119951"),
    ]:
        meta = parse_probe_metadata({"streams": [
            {"r_frame_rate": r_frame_rate, "avg_frame_rate": avg_frame_rate, "width": 320, "height": 180}]})
        assert abs(meta.fps - 30) < 0.1, r_frame_rate


def test_a_time_base_without_an_average_is_no_frame_rate():
    # Matroska and WebM without a stated frame duration, as browsers record them.
    for average in ("0/0", "1000/1", "", None):
        meta = parse_probe_metadata({"streams": [
            {"r_frame_rate": "1000/1", "avg_frame_rate": average, "width": 320, "height": 180}]})
        assert meta.fps == 0.0, average


def test_a_plausible_rate_wins_over_the_average():
    # The average drifts from the nominal rate wherever a frame is dropped.
    for r_frame_rate, expected in [("30000/1001", 29.97002997), ("240/1", 240.0)]:
        meta = parse_probe_metadata({"streams": [
            {"r_frame_rate": r_frame_rate, "avg_frame_rate": "77/3", "width": 320, "height": 180}]})
        assert abs(meta.fps - expected) < 1e-6


@pytest.mark.parametrize("name, options, rate", [
    ("x.mp4", ["-enc_time_base", "1:90000", "-video_track_timescale", "90000"], 30.0),
    ("x.mov", ["-enc_time_base", "1:600", "-video_track_timescale", "600"], 30.0),
])
def test_a_real_clip_with_irregular_frame_times(tmp_path, name, options, rate):
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    path = str(tmp_path / name)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=4",
        "-vf", f"settb=1/{options[1].split(':')[1]},setpts='PTS+(random(1)-0.5)*0.012/TB'",
        "-fps_mode", "passthrough", *options, "-c:v", "mjpeg", path,
    ], check=True, timeout=60)
    data = json.loads(subprocess.run([
        "ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path,
    ], capture_output=True, text=True, check=True, timeout=60).stdout)
    # The premise: ffprobe does give the time base here.
    assert data["streams"][0]["r_frame_rate"] == f"{options[-1]}/1"

    assert abs(parse_probe_metadata(data).fps - rate) < 0.2


def test_missing_stream_duration_falls_back_to_format():
    meta = parse_probe_metadata({
        "streams": [{"r_frame_rate": "25/1", "width": 1280, "height": 720}],
        "format": {"duration": "42.25"},
    })
    assert meta.duration_seconds == 42.25


def test_no_video_stream_returns_none():
    assert parse_probe_metadata({"streams": [], "format": {"duration": "5"}}) is None


def test_missing_rate_yields_zero_fps_not_fabricated_30():
    meta = parse_probe_metadata({"streams": [{"width": 10, "height": 10, "duration": "1"}]})
    assert meta.fps == 0.0
