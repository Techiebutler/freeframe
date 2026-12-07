"""The measured offset between the ladder's clock and the uploaded file's.

The player maps comments between the two, so the transcoder has to record the
difference it actually produced, not assume one. These tests pin the arithmetic
on the first HLS segment: a ladder zeroed at the earliest audio packet, and a
master whose picture starts later (or at a nonzero container time).
"""
import json
from unittest.mock import MagicMock, patch

from packages.transcoder.ffmpeg_transcoder import FFmpegTranscoder


def _transcoder() -> FFmpegTranscoder:
    return FFmpegTranscoder(MagicMock(), "bucket")


def _segment(tmp_path, name="0/seg_000.ts"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def _probe(video_start: float, audio_start: float) -> str:
    return json.dumps({
        "streams": [
            {"codec_type": "video", "start_time": str(video_start)},
            {"codec_type": "audio", "start_time": str(audio_start)},
        ],
    })


def test_a_master_with_aac_priming_maps_forward(tmp_path):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(transcoder, "_run", return_value=_probe(1.423222, 1.400000)):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0.000000"})

    assert offset == 0.023222


def test_a_master_with_a_nonzero_start_maps_back(tmp_path):
    _segment(tmp_path)
    transcoder = _transcoder()

    with patch.object(transcoder, "_run", return_value=_probe(1.423222, 1.400000)):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "3.000000"})

    assert offset == -2.976778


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
        return_value=json.dumps({"streams": [{"codec_type": "audio", "start_time": "1.4"}]}),
    ):
        offset = transcoder._timeline_offset_seconds(tmp_path, {"start_time": "0"})

    assert offset is None
