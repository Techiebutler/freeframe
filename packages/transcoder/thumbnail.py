"""Thumbnails someone chooses: a frame of the original, or an uploaded image (#703).

The automatic thumbnail is made during the transcode (see `ffmpeg_transcoder`).
These two make the same kind of JPEG on request: a frame taken from the
original upload at a chosen time, with the tone mapping, de-squeeze and fit the
automatic one gets, or an uploaded picture fitted into the same box. Taking the
frame from the original rather than in the browser means the thumbnail never
depends on which rung the player happened to be streaming.
"""
import json
import subprocess
from pathlib import Path

from .ffmpeg_transcoder import (
    _HDR_TRANSFERS,
    _PRIMARY_VIDEO_STREAM,
    _THUMB_GEOMETRY,
    _dovi_profile,
    _thumbnail_filter,
)
from .redact import redact_presigned_urls

# A seek and one decoded frame: seconds even on a large original, since ffmpeg
# seeks the presigned URL with range requests rather than reading up to it.
_FRAME_TIMEOUT_SECONDS = 120


class ThumbnailError(RuntimeError):
    """ffmpeg could not make the picture. The message is safe to show."""


def _run(cmd: list[str], timeout: int) -> str:
    try:
        done = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise ThumbnailError("Making the thumbnail took too long") from e
    if done.returncode != 0:
        # The command line carries a presigned URL; never let it reach a log or
        # a response unredacted.
        lines = (done.stderr or "").strip().splitlines()
        detail = redact_presigned_urls(lines[-1]) if lines else ""
        raise ThumbnailError(f"ffmpeg failed: {detail}" if detail else "ffmpeg failed")
    return done.stdout


def render_frame(input_url: str, time_seconds: float, out_path: str | Path) -> None:
    """Write the frame at `time_seconds` of the video at `input_url` as a thumbnail JPEG.

    HDR and Dolby Vision profile 5 are mapped to SDR exactly as the automatic
    thumbnail is, so a chosen frame looks like the one it replaces.
    """
    probe = json.loads(_run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", "-select_streams", _PRIMARY_VIDEO_STREAM, input_url,
        ],
        timeout=_FRAME_TIMEOUT_SECONDS,
    ) or "{}")
    streams = probe.get("streams") or []
    if not streams:
        raise ThumbnailError("The original has no video stream")
    stream = streams[0]
    is_hdr = stream.get("color_transfer") in _HDR_TRANSFERS
    dv_software = _dovi_profile(stream) == 5
    vf = _thumbnail_filter(is_hdr, dv_software, pick=False)
    out = Path(out_path)
    out.unlink(missing_ok=True)
    _run(
        [
            "ffmpeg", "-y", "-v", "error",
            # Before -i: an input seek, which jumps through the file instead of
            # decoding everything up to the frame. Accurate to the frame, since
            # ffmpeg decodes from the keyframe before it and drops the rest.
            "-ss", f"{max(0.0, time_seconds):.3f}",
            "-i", input_url,
            "-map", f"0:{_PRIMARY_VIDEO_STREAM}",
            "-vf", vf, "-q:v", "2", "-frames:v", "1", str(out),
        ],
        timeout=_FRAME_TIMEOUT_SECONDS,
    )
    if not out.exists() or out.stat().st_size == 0:
        # A time at or past the last frame decodes nothing.
        raise ThumbnailError("There is no frame at that time")


def render_image(in_path: str | Path, out_path: str | Path) -> None:
    """Fit an uploaded picture into the thumbnail box and write it as JPEG."""
    out = Path(out_path)
    out.unlink(missing_ok=True)
    _run(
        [
            "ffmpeg", "-y", "-v", "error", "-i", str(in_path),
            "-vf", f"{_THUMB_GEOMETRY},format=yuvj420p",
            "-q:v", "2", "-frames:v", "1", str(out),
        ],
        timeout=60,
    )
    if not out.exists() or out.stat().st_size == 0:
        raise ThumbnailError("The image could not be read")
