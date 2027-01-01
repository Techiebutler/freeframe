"""The automatic thumbnail comes from the middle of a video, not its start.

Real ffmpeg on small made-up videos, through the function the transcode calls.
"""
import shutil
import subprocess

import pytest

from packages.transcoder import thumbnail as t
from packages.transcoder.ffmpeg_transcoder import _thumbnail_filter

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

BLACK = "color=black:s=320x180:r=25"
WHITE = "color=white:s=320x180:r=25"
RED = "color=red:s=320x180:r=25"
GREEN = "color=0x00c000:s=320x180:r=25"
BLUE = "color=blue:s=320x180:r=25"
#: A night scene: mostly black, with a lit fifth.
NIGHT = "color=black:s=320x180:r=25,drawbox=x=0:y=0:w=64:h=180:c=0x503020:t=fill"
VF = _thumbnail_filter(False, False)


def _video(tmp_path, *parts):
    """`parts` are (source, seconds), one after another."""
    path = tmp_path / "video.mp4"
    inputs = [arg for source, seconds in parts for arg in ("-f", "lavfi", "-t", str(seconds), "-i", source)]
    joined = "".join(f"[{i}:v]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=1:a=0,format=yuv420p"
    subprocess.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", joined,
                    "-c:v", "libx264", "-preset", "ultrafast", str(path)], check=True)
    return str(path), float(sum(seconds for _, seconds in parts))


def _make(tmp_path, *parts):
    video, length = _video(tmp_path, *parts)
    out = tmp_path / "thumb_0001.jpg"
    made = t.automatic_thumbnail(video, out, length, VF, local=True)
    assert [p.name for p in tmp_path.glob("*.jpg")] == (["thumb_0001.jpg"] if made else [])
    return out if made else None


def _colour(picture):
    """The colour of the whole picture: `red`, `green`, `blue` or `other`."""
    r, g, b = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(picture), "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True).stdout[:3]
    names = [n for n, on in (("red", r > 120), ("green", g > 120), ("blue", b > 120)) if on]
    return names[0] if len(names) == 1 else "other"


def test_a_slate_at_the_start_is_not_the_thumbnail(tmp_path):
    assert _colour(_make(tmp_path, (RED, 5), (GREEN, 10), (BLUE, 5))) == "green"


def test_a_video_that_opens_on_black_gets_a_picture(tmp_path):
    assert _colour(_make(tmp_path, (BLACK, 6), (GREEN, 14))) == "green"


@pytest.mark.parametrize("blank", [BLACK, WHITE])
def test_a_blank_middle_is_passed_over(tmp_path, blank):
    assert _colour(_make(tmp_path, (GREEN, 8), (blank, 4), (GREEN, 8))) == "green"


def test_a_dark_scene_in_the_middle_is_a_picture(tmp_path):
    out = _make(tmp_path, (GREEN, 6), (NIGHT, 8), (GREEN, 6))
    assert 70 < t.blank_percent(out) < t._BLANK_PERCENT


def test_a_dark_video_gets_its_least_blank_place(tmp_path):
    out = _make(tmp_path, (BLACK, 12), (NIGHT, 5), (BLACK, 3))
    assert t.blank_percent(out) < t._BLANK_PERCENT


def test_a_video_blank_all_through_is_left_to_the_start(tmp_path):
    assert _make(tmp_path, (BLACK, 6)) is None


def test_a_very_short_video_still_works(tmp_path):
    out = _make(tmp_path, (GREEN, 0.4))
    assert out is None or _colour(out) == "green"


def test_trouble_never_fails_the_conversion(tmp_path):
    out = tmp_path / "thumb_0001.jpg"
    assert t.automatic_thumbnail("/nowhere/gone.mp4", out, 60.0, VF, local=True) is False
    assert t.automatic_thumbnail("/nowhere/gone.mp4", out, 0, VF, local=True) is False
    assert not out.exists()


def test_it_gives_up_when_looking_takes_too_long(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "_LOOK_SECONDS", 0)
    assert _make(tmp_path, (GREEN, 10)) is None
