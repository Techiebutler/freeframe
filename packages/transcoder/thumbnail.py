"""Thumbnails someone chooses: a frame of the original, or an uploaded image (#703).

The automatic thumbnail is made during the transcode (see `ffmpeg_transcoder`).
These two make the same kind of JPEG on request: a frame taken from the
original upload at a chosen time, with the tone mapping, de-squeeze and fit the
automatic one gets, or an uploaded picture fitted into the same box. Taking the
frame from the original rather than in the browser means the thumbnail never
depends on which rung the player happened to be streaming.
"""
import json
import logging
import math
import re
import subprocess
import time
from pathlib import Path

from .ffmpeg_transcoder import (
    _HDR_TRANSFERS,
    _PRIMARY_VIDEO_STREAM,
    _THUMB_GEOMETRY,
    _dovi_profile,
    _thumbnail_filter,
)
from .input_policy import upload_input_args
from .redact import redact_presigned_urls

log = logging.getLogger(__name__)

# A seek and one decoded frame: seconds even on a large original, since ffmpeg
# seeks the presigned URL with range requests rather than reading up to it.
_FRAME_TIMEOUT_SECONDS = 120
# An output-side seek decodes everything up to the frame, so it gets longer.
_DECODE_TO_FRAME_TIMEOUT_SECONDS = 300
_IMAGE_TIMEOUT_SECONDS = 60
# Refuses a small file that declares a huge picture before it is decoded:
# a 746 KB PNG can declare 16000x16000 and take a gigabyte to decode.
MAX_IMAGE_PIXELS = 50_000_000
# Containers without a seek index. An input seek there can land anywhere: it
# returns a frame from elsewhere in the file, or none at all before EOF.
_UNINDEXED_FORMATS = {"mpegts"}
# A time read off a frame boundary as 12.999999 frames still means frame 13.
_FRAME_EPSILON = 1e-6


class ThumbnailError(RuntimeError):
    """ffmpeg could not make the picture.

    `str(e)` is a fixed message that is safe to show an editor. `detail` is
    ffmpeg's last stderr line, presigned URLs redacted, for the log only: it
    can name temp paths and the storage host.
    """

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


def _run(cmd: list[str], timeout: int, failure: str) -> str:
    try:
        done = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise ThumbnailError("Making the thumbnail took too long") from e
    if done.returncode != 0:
        # The command line carries a presigned URL; never let it reach a log
        # unredacted.
        lines = (done.stderr or "").strip().splitlines()
        detail = redact_presigned_urls(lines[-1]) if lines else ""
        raise ThumbnailError(failure, detail)
    return done.stdout


def _rate(raw: str | None) -> float:
    num, _, den = (raw or "").partition("/")
    try:
        return float(num) / float(den) if float(den) else 0.0
    except ValueError:
        return 0.0


def frame_start(time_seconds: float, fps: float, duration: float) -> float:
    """The start of the frame a paused player shows at `time_seconds`.

    A paused browser shows the frame at or before its `currentTime`, which is
    almost never on a frame boundary, while ffmpeg's seek returns the first
    frame at or after the time it is given. Snapping down to the frame's start
    makes the two agree. A time at or past the end (the player stopped at the
    end) is the last frame. Without a frame rate the time is used as it is.
    """
    t = max(0.0, time_seconds)
    if fps <= 0:
        return t
    frame = math.floor(t * fps + _FRAME_EPSILON)
    if duration > 0:
        last = max(0, math.ceil(duration * fps - _FRAME_EPSILON) - 1)
        frame = min(frame, last)
    return frame / fps


#: Where to take an automatic thumbnail, as parts of the video's length. The
#: middle, and the rest only when that is blank.
_PLACES = (0.5, 0.3, 0.7, 0.4, 0.6, 0.2, 0.85)
#: How much of a picture has to be black, or white, for it to count as blank.
#: Measured on real videos: openings on black, fades and a few stray lights are
#: 99 % and up, night scenes with a practical light or two 80 to 90 %.
_BLANK_PERCENT = 96
#: Looking on from a blank middle, the first place with this little of either
#: will do.
_CLEAR_PERCENT = 70
#: A better thumbnail is not worth holding up a conversion for longer than this.
_LOOK_SECONDS = 60


def blank_percent(picture: str | Path) -> int:
    """How much of a picture is black, or how much is white, whichever is more."""
    most = 0
    for look in ("", "negate,"):
        out = _run(
            [
                "ffmpeg", "-v", "error", "-i", str(picture),
                "-vf", f"scale=320:-2,format=gray,{look}blackframe=amount=0:threshold=24,metadata=print:file=-",
                "-f", "null", "-",
            ],
            timeout=_FRAME_TIMEOUT_SECONDS,
            failure="The thumbnail could not be read",
        )
        found = re.search(r"blackframe\.pblack=(\d+)", out)
        # Nothing reported: take the picture as it is.
        most = max(most, int(found.group(1)) if found else 0)
    return most


def automatic_thumbnail(
    input_url: str, out_path: str | Path, duration: float, vf: str, *, local: bool = False,
) -> bool:
    """Write a thumbnail from the middle of a video, or near it if that is blank.

    The start of a video is often black, a slate, bars or a countdown. `vf` is
    `_thumbnail_filter`'s, whose `thumbnail` picks the most typical frame; here
    out of a short stretch, so a cut or a flash is not what is taken.

    Returns whether there is a picture. False leaves nothing at `out_path` and
    means: use the start. Never raises, as a thumbnail is no reason to fail a
    conversion.
    """
    out = Path(out_path)
    if not duration or duration <= 0:
        return False
    vf = vf.replace("thumbnail,", "thumbnail=24,", 1)
    best, least = None, _BLANK_PERCENT
    until = time.monotonic() + _LOOK_SECONDS
    try:
        for number, part in enumerate(_PLACES):
            left = until - time.monotonic()
            if left <= 0:
                break
            candidate = out.with_name(f"{out.stem}_place{number}.jpg")
            try:
                _run(
                    [
                        "ffmpeg", "-y", "-v", "error", "-ss", f"{duration * part:.3f}",
                        *upload_input_args(local=local), "-i", input_url,
                        "-map", f"0:{_PRIMARY_VIDEO_STREAM}",
                        "-vf", vf, "-q:v", "2", "-frames:v", "1", str(candidate),
                    ],
                    timeout=left,
                    failure="No frame there",
                )
                blank = blank_percent(candidate)
            except ThumbnailError:
                continue
            if blank < least:
                least, best = blank, candidate
            # The middle only has to be a picture. Elsewhere, a clear one.
            if best is not None and (number == 0 or least <= _CLEAR_PERCENT):
                break
        if best is None:
            return False
        best.replace(out)
        return True
    except Exception as e:  # noqa: BLE001 - see above
        log.warning("No thumbnail from the middle: %s", redact_presigned_urls(str(e)))
        return False
    finally:
        for leftover in out.parent.glob(f"{out.stem}_place*.jpg"):
            leftover.unlink(missing_ok=True)


def render_frame(
    input_url: str, time_seconds: float, out_path: str | Path, *, local: bool = False,
) -> None:
    """Write the frame shown at `time_seconds` of the video at `input_url` as a thumbnail JPEG.

    `input_url` is a presigned URL of the original; `local` is for a path on
    disk instead (the tests). Either way ffmpeg reads it under the upload
    input policy, since the original is the uploader's bytes.

    HDR and Dolby Vision profile 5 are mapped to SDR exactly as the automatic
    thumbnail is, so a chosen frame looks like the one it replaces.
    """
    probe = json.loads(_run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", "-select_streams", _PRIMARY_VIDEO_STREAM,
            *upload_input_args(local=local), input_url,
        ],
        timeout=_FRAME_TIMEOUT_SECONDS,
        failure="The original could not be read",
    ) or "{}")
    streams = probe.get("streams") or []
    if not streams:
        raise ThumbnailError("The original has no video stream")
    stream = streams[0]
    fmt = probe.get("format") or {}
    fps = _rate(stream.get("r_frame_rate")) or _rate(stream.get("avg_frame_rate"))
    duration = float(stream.get("duration") or fmt.get("duration") or 0)
    at = f"{frame_start(time_seconds, fps, duration):.6f}"

    is_hdr = stream.get("color_transfer") in _HDR_TRANSFERS
    dv_software = _dovi_profile(stream) == 5
    vf = _thumbnail_filter(is_hdr, dv_software, pick=False)
    out = Path(out_path)
    tail = [
        "-map", f"0:{_PRIMARY_VIDEO_STREAM}",
        "-vf", vf, "-q:v", "2", "-frames:v", "1", str(out),
    ]
    # Before -i: an input seek, which jumps through the file instead of
    # decoding everything up to the frame, and decodes from the keyframe
    # before it. After -i: decode from the start and drop frames until the
    # time, slower but right in a file without an index.
    # The original is the uploader's bytes, so ffmpeg may open it only through
    # the containers the upload allowlist admits (see input_policy).
    read = [*upload_input_args(local=local), "-i", input_url]
    input_seek = ["ffmpeg", "-y", "-v", "error", "-ss", at, *read, *tail]
    output_seek = ["ffmpeg", "-y", "-v", "error", *read, "-ss", at, *tail]

    format_names = set((fmt.get("format_name") or "").split(","))
    attempts = (
        [(output_seek, _DECODE_TO_FRAME_TIMEOUT_SECONDS)]
        if format_names & _UNINDEXED_FORMATS
        else [
            (input_seek, _FRAME_TIMEOUT_SECONDS),
            # An input seek that decoded nothing before EOF: try once more the
            # slow way before saying there is no frame.
            (output_seek, _DECODE_TO_FRAME_TIMEOUT_SECONDS),
        ]
    )
    for cmd, timeout in attempts:
        out.unlink(missing_ok=True)
        _run(cmd, timeout=timeout, failure="The frame could not be taken from the original")
        if out.exists() and out.stat().st_size > 0:
            return
    raise ThumbnailError("There is no frame at that time")


def image_format(head: bytes) -> str | None:
    """`png` or `jpeg` from a file's first bytes, else None.

    The client's Content-Type is not evidence, and ffmpeg left to itself
    detects any container it can read: an MKV renamed to .png renders fine.
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    return None


def render_image(in_path: str | Path, out_path: str | Path) -> None:
    """Fit an uploaded PNG or JPEG into the thumbnail box and write it as JPEG."""
    src = Path(in_path)
    with src.open("rb") as f:
        kind = image_format(f.read(8))
    if kind is None:
        raise ThumbnailError("The image must be a JPEG or PNG")
    out = Path(out_path)
    out.unlink(missing_ok=True)
    _run(
        [
            "ffmpeg", "-y", "-v", "error",
            # Only the local file, read by the demuxer its magic bytes name,
            # which refuses anything but a real PNG or JPEG.
            "-protocol_whitelist", "file",
            "-f", f"{kind}_pipe",
            "-max_pixels", str(MAX_IMAGE_PIXELS),
            "-i", str(src),
            "-vf", f"{_THUMB_GEOMETRY},format=yuvj420p",
            "-q:v", "2", "-frames:v", "1", str(out),
        ],
        timeout=_IMAGE_TIMEOUT_SECONDS,
        failure="The image could not be read",
    )
    if not out.exists() or out.stat().st_size == 0:
        raise ThumbnailError("The image could not be read")
