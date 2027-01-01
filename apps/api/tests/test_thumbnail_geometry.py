"""Video thumbnails are de-squeezed to square pixels and fit within 1280x1280.

The poster frame used to be written at the source's storage size. JPEG carries
no pixel aspect a browser honours, so an anamorphic master (1440x1080 at 4:3
pixels, a 2x-squeezed scope frame) came out squeezed, and a 4K source made a 4K
JPEG. Now the frame is scaled to square pixels and fit within a 1280 box,
keeping its shape: no letterbox, so a portrait clip stays portrait.
"""
import asyncio
import json
import math
import shutil
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from packages.transcoder.base import TranscodeJob
from packages.transcoder.ffmpeg_transcoder import (
    FFmpegTranscoder,
    _THUMB_GEOMETRY,
    _thumbnail_filter,
)

SDR = {"codec_name": "h264", "pix_fmt": "yuv420p"}
HDR = {"codec_name": "hevc", "pix_fmt": "yuv420p10le", "color_transfer": "smpte2084"}


def _desqueeze_index(vf: str) -> int:
    return vf.index("scale=w='trunc(iw*min(1\\,sar)")


# ── the filter ────────────────────────────────────────────────────────────────

def test_sdr_frames_are_desqueezed_then_fit():
    vf = _thumbnail_filter(is_hdr=False, dv_software=False)

    assert vf.startswith("thumbnail,")
    assert vf.endswith(",format=yuvj420p")
    desqueeze = _desqueeze_index(vf)
    fit = vf.index("scale=1280:1280:force_original_aspect_ratio=decrease")
    # force_original_aspect_ratio ignores SAR, so the de-squeeze must come first.
    assert desqueeze < fit
    # No letterbox: the thumbnail keeps the source's shape.
    assert "pad=" not in vf


def _desqueezed_size(width: int, height: int, sar: float) -> tuple[int, int]:
    """Evaluate the de-squeeze scale's own w/h expressions for a known SAR.

    CI has no ffmpeg, so the real-ffmpeg test below is skipped there. This runs
    the expressions from the filter string itself, so a flipped operator in
    either one fails in CI too. ffmpeg evaluates them in doubles, as Python does.
    """
    desqueeze = _THUMB_GEOMETRY.split(",setsar=1,")[0]
    w_expr = desqueeze.split("w='")[1].split("'")[0].replace("\\,", ",")
    h_expr = desqueeze.split("h='")[1].split("'")[0].replace("\\,", ",")
    names = {"iw": width, "ih": height, "sar": sar, "trunc": math.trunc, "min": min, "max": max}
    return eval(w_expr, {"__builtins__": {}}, names), eval(h_expr, {"__builtins__": {}}, names)


@pytest.mark.parametrize("width, height, sar, expected", [
    (1920, 1080, 2.0, (1920, 540)),      # 2x anamorphic: height halves
    (3840, 2160, 2.0, (3840, 1080)),     # 4K 2x: never widened to 8K
    (1440, 1080, 4 / 3, (1440, 810)),    # HDV
    (720, 576, 64 / 45, (720, 404)),     # PAL 16:9
    (720, 480, 8 / 9, (640, 480)),       # NTSC DV: width narrows
    (1080, 1920, 1.0, (1080, 1920)),     # square pixels: untouched
])
def test_the_desqueeze_math_for_a_known_sar(width, height, sar, expected):
    assert _desqueezed_size(width, height, sar) == expected


@pytest.mark.parametrize("is_hdr, dv_software, colour_step", [
    (True, False, "tonemap=tonemap="),
    (False, True, "libplacebo="),
])
def test_the_geometry_follows_the_tone_map(is_hdr, dv_software, colour_step):
    vf = _thumbnail_filter(is_hdr=is_hdr, dv_software=dv_software)

    assert vf.index(colour_step) < _desqueeze_index(vf)
    assert _THUMB_GEOMETRY in vf


# ── the transcode ─────────────────────────────────────────────────────────────

def _thumbnail_commands(video_stream: dict) -> list[list[str]]:
    """The poster-frame commands a mocked transcode() runs, none of which makes a file."""
    calls: list[list[str]] = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        if "-select_streams" in cmd and cmd[cmd.index("-select_streams") + 1] == "V:0":
            stream = {"r_frame_rate": "25/1", "duration": 6.0,
                      "width": 1440, "height": 1080, "sample_aspect_ratio": "4:3",
                      **video_stream}
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"streams": [stream]}))
        if "-select_streams" in cmd and cmd[cmd.index("-select_streams") + 1] == "a":
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"streams": []}))
        return MagicMock(returncode=0, stderr="", stdout="")

    job = TranscodeJob(media_id="m", version_id="v1", input_s3_key="uploads/a.mov",
                       output_s3_prefix="hls/m/v1", qualities=["720p"])
    s3 = MagicMock()
    s3.generate_presigned_url.return_value = "https://s3.example.com/uploads/a.mov"
    with patch("subprocess.run", side_effect=run), \
         patch("packages.transcoder.ffmpeg_transcoder.get_backend", return_value="cpu"), \
         patch("builtins.open", MagicMock()), \
         patch("pathlib.Path.glob", return_value=[]), \
         patch("pathlib.Path.rglob", return_value=[]), \
         patch("pathlib.Path.mkdir"), \
         patch("shutil.rmtree"):
        asyncio.run(FFmpegTranscoder(s3, "bucket").transcode(job))

    return [c for c in calls if "-frames:v" in c and "-vf" in c]


@pytest.mark.parametrize("stream, is_hdr", [(SDR, False), (HDR, True)])
def test_transcode_uses_the_thumbnail_filter(stream, is_hdr):
    middle, start = _thumbnail_commands(stream)
    expected = _thumbnail_filter(is_hdr=is_hdr, dv_software=False)

    # The middle of six seconds, then the start since the first gave no picture:
    # the same tone map and geometry either way.
    assert middle[middle.index("-ss") + 1] == "3.000"
    assert middle[middle.index("-vf") + 1] == expected.replace("thumbnail,", "thumbnail=24,", 1)
    assert "-ss" not in start
    assert start[start.index("-vf") + 1] == expected


# ── on real ffmpeg ────────────────────────────────────────────────────────────

def _probe(path) -> tuple[int, int, str]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,sample_aspect_ratio", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    s = json.loads(out)["streams"][0]
    return s["width"], s["height"], s.get("sample_aspect_ratio", "1:1")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("source, size", [
    ("testsrc=s=960x540:d=1,setsar=2", (1280, 360)),      # 2x squeeze, 3.56:1
    ("testsrc=s=3840x2160:d=1,setsar=2", (1280, 360)),    # 4K 2x, not a 4K JPEG
    ("testsrc=s=1440x1080:d=1,setsar=4/3", (1280, 720)),  # HDV, 16:9
    ("testsrc=s=720x576:d=1,setsar=64/45", (1280, 718)),  # PAL 16:9
    ("testsrc=s=720x480:d=1,setsar=8/9", (1280, 960)),    # NTSC DV, 4:3
    ("testsrc=s=540x960:d=1", (720, 1280)),               # portrait stays portrait
])
def test_real_ffmpeg_makes_a_square_pixel_jpeg_within_the_box(source, size, tmp_path):
    out = tmp_path / "thumb.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source,
                    "-vf", _thumbnail_filter(is_hdr=False, dv_software=False),
                    "-q:v", "2", "-frames:v", "1", str(out)], check=True)

    assert _probe(out) == (*size, "1:1")
