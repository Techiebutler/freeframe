"""Comments and exported markers land on the frame that was on screen."""
from datetime import datetime

import pytest

from apps.api.services import comment_export as ce
from apps.api.tests.test_transcoder_audio_bitrate import _encode_cmd


@pytest.mark.parametrize("spec", ce.FPS_TABLE)
def test_any_moment_within_a_frame_is_that_frame(spec):
    for n in (0, 1, 98, 719, 17982, 215784):
        for part in (0.0, 0.25, 0.5, 0.75, 0.99):
            assert ce.frame_at((n + part) / spec.fps, spec) == n


def test_marker_from_a_player_parked_mid_frame():
    spec = ce.snap_fps(24000 / 1001)
    rows = [ce.CommentRow("1", None, "Reviewer", "", "x", (99 + 0.5) / spec.fps, None, False, datetime(2026, 1, 1), 1)]
    assert ce.build_markers(rows, spec)[0].frames == 99


def test_csv_timecode_from_a_player_parked_mid_frame():
    spec = ce.snap_fps(25)
    row = ce.CommentRow("1", None, "Reviewer", "", "x", 99.5 / 25, None, False, datetime(2026, 1, 1), 1)
    assert "00:00:03:24" in ce.to_csv([row], spec)


def test_a_range_is_as_long_as_the_frames_it_spans():
    spec = ce.snap_fps(25)
    row = ce.CommentRow("1", None, "Reviewer", "", "x", 10.6 / 25, 20.6 / 25, False, datetime(2026, 1, 1), 1)
    assert ce.build_markers([row], spec)[0].duration_frames == 10


@pytest.mark.parametrize("spec", ce.FPS_TABLE)
@pytest.mark.parametrize("frames", [1, 240, 300, 17982])
def test_the_last_frame_of_a_clip(spec, frames):
    # ffprobe gives the length to the microsecond, so it can be a hair short.
    for duration in (frames / spec.fps, round(frames / spec.fps, 6), frames / spec.fps - 1e-6):
        assert ce.last_frame(duration, spec) == frames - 1


def test_an_unknown_length_has_no_last_frame():
    spec = ce.snap_fps(25)
    assert [ce.last_frame(d, spec) for d in (None, 0, 0.0)] == [None, None, None]


def test_a_comment_stored_at_the_end_of_the_clip_is_on_its_last_frame():
    """Before #736 a comment written when playback had ended was stored at the
    clip's length: 12.0 s on a 300 frame clip, where frame 300 would begin."""
    spec = ce.snap_fps(25)
    last = ce.last_frame(12.0, spec)
    rows = [
        ce.CommentRow("1", None, "Reviewer", "", "x", at, None, False, datetime(2026, 1, 1), 1)
        for at in (12.0, 12.005, 11.97)
    ]
    assert [m.frames for m in ce.build_markers(rows, spec, last=last)] == [299]
    assert ce.to_csv(rows, spec, last).count("00:00:11:24") == 3
    # The seconds are what was stored.
    assert "12.005" in ce.to_csv(rows, spec, last)


def test_a_range_to_the_end_of_the_clip_keeps_its_length():
    spec = ce.snap_fps(25)
    row = ce.CommentRow("1", None, "Reviewer", "", "x", 290 / 25, 12.0, False, datetime(2026, 1, 1), 1)
    marker = ce.build_markers([row], spec, last=ce.last_frame(12.0, spec))[0]
    assert (marker.frames, marker.duration_frames) == (290, 10)


def test_every_rung_is_encoded_to_start_on_its_first_frame():
    """What the real encode below checks, asked of the command the ladder runs."""
    cmd = _encode_cmd()
    rungs = sum(a.startswith("-c:v:") for a in cmd)
    assert rungs == 3
    for i in range(rungs):
        assert cmd[cmd.index(f"-bf:v:{i}") + 1] == "0"
        assert cmd[cmd.index(f"-filter:a:{i}") + 1] == "atrim=start_sample=1024"


@pytest.mark.parametrize("audio,seconds", [(True, 3), (False, 3), (True, 0.01)])
def test_the_picture_starts_with_the_stream(tmp_path, audio, seconds):
    """Encoded for real with the ladder's options: nothing may start before the
    first frame, or every position the player reports is late by that much."""
    import json
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    out = tmp_path / "x.ts"
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=3"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=r=48000:d={seconds}"]
    cmd += ["-map", "0:v", "-c:v:0", "libx264", "-bf:v:0", "0"]
    if audio:
        cmd += ["-map", "1:a", "-filter:a:0", "atrim=start_sample=1024"]
    subprocess.run([*cmd, str(out)], check=True, timeout=60)

    def probe(*args):
        return json.loads(subprocess.run(
            ["ffprobe", "-v", "error", *args, "-of", "json", str(out)],
            capture_output=True, text=True, check=True).stdout)

    starts = {s["codec_type"]: float(s["start_time"])
              for s in probe("-show_entries", "stream=codec_type,start_time")["streams"] if s.get("start_time")}
    assert starts["video"] - min(starts.values()) < 0.002
    # `start_time` is when the first picture is shown. hls.js starts its timeline
    # when it is decoded, which B-frames put two frames earlier.
    first = probe("-select_streams", "v", "-show_entries", "packet=pts_time,dts_time", "-read_intervals", "%+#1")["packets"][0]
    assert first["pts_time"] == first["dts_time"]
