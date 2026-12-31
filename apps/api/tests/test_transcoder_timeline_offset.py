"""The measured offset between the ladder's clock and the uploaded file's.

The player maps comments between the two, so the transcoder has to record the
difference the player will actually experience, not an approximation:

* hls.js zeroes its clock at min(first audio PTS, first video DTS) of the first
  fragment, not at the segment's minimum stream `start_time`.
* the encode path must not pad the ladder's start with a duplicate of frame 0,
  or every frame after the first sits one frame late on the ladder.

The unit tests pin the arithmetic, and the real-ffmpeg test pins the whole
chain on a frame-indexed source with B-frames and a nonzero start.
"""
import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from packages.transcoder.base import TranscodeJob
from packages.transcoder.ffmpeg_transcoder import FFmpegTranscoder


def _transcoder() -> FFmpegTranscoder:
    return FFmpegTranscoder(MagicMock(), "bucket")


def _segment(tmp_path, name="0/seg_000.ts"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def _probe(
    video_pts: float = 1.480,
    video_dts: float = 1.400,
    audio_pts: float = 1.456778,
) -> str:
    """ffprobe JSON for a segment with B-frames in decode order."""
    return json.dumps({
        "streams": [
            {"index": 0, "codec_type": "video"},
            {"index": 1, "codec_type": "audio"},
        ],
        "packets": [
            {"stream_index": 0, "pts_time": str(video_pts), "dts_time": str(video_dts)},
            # A later decode-order packet with a later PTS: the first picture is
            # the minimum PTS, not simply the first packet in some encoders.
            {"stream_index": 0, "pts_time": str(video_pts + 0.16),
             "dts_time": str(video_dts + 0.04)},
            {"stream_index": 0, "pts_time": str(video_pts + 0.08),
             "dts_time": str(video_dts + 0.08)},
            {"stream_index": 1, "pts_time": str(audio_pts), "dts_time": str(audio_pts)},
            {"stream_index": 1, "pts_time": str(audio_pts + 0.021333),
             "dts_time": str(audio_pts + 0.021333)},
        ],
    })


def test_hls_js_zeros_at_video_dts_not_start_time(tmp_path):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(transcoder, "_run", return_value=_probe()):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0.000000"})

    # 1.480 PTS - 1.400 zero = 0.080 on the ladder, not 1.480 - 1.456778.
    assert offset == 0.08


def test_a_master_with_a_nonzero_start_maps_back(tmp_path):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(transcoder, "_run", return_value=_probe()):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "3.000000"})

    assert offset == -2.92


def test_no_segment_means_no_offset(tmp_path):
    transcoder = _transcoder()

    with patch.object(transcoder, "_run") as run:
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0"})

    assert offset is None
    run.assert_not_called()


def test_a_probe_failure_withholds_direct_play_instead_of_guessing(tmp_path):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(transcoder, "_run", side_effect=RuntimeError("ffprobe failed")):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0"})

    assert offset is None


def test_a_segment_without_a_video_stream_is_not_a_measurement(tmp_path):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(
        transcoder, "_run",
        return_value=json.dumps({
            "streams": [{"index": 0, "codec_type": "audio"}],
            "packets": [{"stream_index": 0, "pts_time": "1.4", "dts_time": "1.4"}],
        }),
    ):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0"})

    assert offset is None


@pytest.mark.parametrize("video_stream", [{}, {"start_time": None}, {"start_time": ""}])
def test_a_missing_source_start_is_not_assumed_to_be_zero(tmp_path, video_stream):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(transcoder, "_run", return_value=_probe()):
        offset = transcoder._timeline_offset_seconds(tmp_path, video_stream)

    assert offset is None


def test_the_first_segment_is_measured_not_the_last(tmp_path):
    _segment(tmp_path, "0/seg_000.ts")
    _segment(tmp_path, "0/seg_001.ts")
    transcoder = _transcoder()
    seen: list[str] = []

    def run(cmd, **_kwargs):
        path = str(cmd[-1])
        seen.append(path)
        if path.endswith("seg_000.ts"):
            return _probe()
        return _probe(video_pts=1.640, video_dts=1.400, audio_pts=1.456778)

    with patch.object(transcoder, "_run", side_effect=run):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0.000000"})

    assert offset == 0.08
    assert seen and seen[0].endswith("seg_000.ts")


# ─────────────────────────── real ffmpeg, frame-indexed regression

_FFMPEG = shutil.which("ffmpeg")
_FFPROBE = shutil.which("ffprobe")
_W, _H, _FPS = 160, 90, 25
_FRAME_BYTES = _W * _H * 3


def _run_ff(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args],
        check=True, capture_output=True,
    )


def _frame_index_at(data: bytes, frame: int) -> int:
    """Read the 8-bit frame number painted by the geq source (4 bits R, 4 G)."""
    centre = (frame * _FRAME_BYTES) + ((_H // 2) * _W + _W // 2) * 3
    r, g = data[centre], data[centre + 1]
    return int(round(r / 16)) + 16 * int(round(g / 16))


def _decoded_indices(path: Path) -> list[int]:
    data = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", str(path),
            "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True, capture_output=True,
    ).stdout
    count = len(data) // _FRAME_BYTES
    return [_frame_index_at(data, i) for i in range(count)]


def _video_frame_pts(path: Path) -> list[float]:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(path),
        ],
        check=True, capture_output=True, text=True,
    ).stdout
    return [float(line) for line in out.split() if line]


class _FakeS3:
    def __init__(self, source: Path, out_dir: Path):
        self.source = source
        self.out_dir = out_dir

    def generate_presigned_url(self, *_args, **_kwargs) -> str:
        return str(self.source)

    def upload_file(self, filename: str, _bucket: str, key: str, **_kwargs) -> None:
        dest = self.out_dir / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(filename, dest)


@pytest.mark.skipif(
    _FFMPEG is None or _FFPROBE is None,
    reason="needs real ffmpeg and ffprobe",
)
def test_real_ffmpeg_frame_index_maps_across_a_nonzero_start_with_bframes(tmp_path):
    """A frame-indexed 25 fps source with B-frames and a 3 s start.

    The source has 50 frames (indices 0..49). After a real encode with the
    production command, every source frame's time mapped through the stored
    offset must show that same frame index on the ladder.
    """
    base = tmp_path / "indexed.mp4"
    source = tmp_path / "indexed-start3.mp4"
    _run_ff([
        "-f", "lavfi", "-i", f"color=c=black:s={_W}x{_H}:r={_FPS}:d=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
        "-vf", "geq=r='mod(N,16)*16':g='floor(N/16)*16':b=128",
        "-c:v", "libx264", "-preset", "fast", "-g", "25", "-bf", "2",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(base),
    ])
    _run_ff([
        "-i", str(base), "-c", "copy", "-output_ts_offset", "3",
        "-movflags", "+faststart", str(source),
    ])

    source_indices = _decoded_indices(source)
    assert source_indices == list(range(50))
    source_pts = _video_frame_pts(source)
    assert len(source_pts) == 50

    uploads = tmp_path / "uploads"
    job = TranscodeJob(
        media_id="m", version_id="v",
        input_s3_key="uploads/indexed-start3.mp4",
        output_s3_prefix="hls/m/v",
        qualities=["360p"],
    )
    env = {k: v for k, v in os.environ.items() if k != "TRANSCODER_SOURCE_COPY"}
    env["TRANSCODER_SOURCE_COPY"] = "false"
    with patch.dict(os.environ, env, clear=True), \
         patch("packages.transcoder.ffmpeg_transcoder.get_backend", return_value="cpu"):
        result = asyncio.run(
            FFmpegTranscoder(_FakeS3(source, uploads), "bucket").transcode(job)
        )

    assert result.success, result.error
    assert result.timeline_offset_seconds is not None

    hls_dir = uploads / "hls/m/v"
    playlist = hls_dir / "0/playlist.m3u8"
    assert playlist.exists()
    # The encode must not pad the ladder with a duplicate of frame 0.
    hls_indices = _decoded_indices(playlist)
    assert hls_indices == list(range(50)), hls_indices

    # hls.js zeroes at min(first audio PTS, first video DTS) in seg_000.
    first_seg = hls_dir / "0/seg_000.ts"
    probe = json.loads(subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_entries",
            "stream=index,codec_type:packet=stream_index,pts_time,dts_time",
            str(first_seg),
        ],
        check=True, capture_output=True, text=True,
    ).stdout)
    kinds = {s["index"]: s["codec_type"] for s in probe["streams"]}
    video_dts = []
    audio_pts = []
    for packet in probe["packets"]:
        kind = kinds.get(packet["stream_index"])
        if kind == "video" and "dts_time" in packet:
            video_dts.append(float(packet["dts_time"]))
        elif kind == "audio" and "pts_time" in packet:
            audio_pts.append(float(packet["pts_time"]))
    zero = min(video_dts + audio_pts)
    hls_pts = _video_frame_pts(playlist)
    ladder_times = [pt - zero for pt in hls_pts]
    offset = result.timeline_offset_seconds

    for source_index, (source_t, hls_index) in enumerate(zip(source_pts, hls_indices)):
        mapped = source_t + offset
        # The ladder frame nearest the mapped time must be the same picture.
        closest = min(range(len(ladder_times)), key=lambda i: abs(ladder_times[i] - mapped))
        assert abs(ladder_times[closest] - mapped) < 0.005, (source_index, mapped)
        assert hls_indices[closest] == hls_index == source_index, (
            f"source frame {source_index} at {source_t} maps to ladder "
            f"{mapped}, where the ladder shows frame {hls_indices[closest]}"
        )
