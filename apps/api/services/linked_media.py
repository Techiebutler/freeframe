"""Videos that stay on the server's media root and are played from there.

A watched folder in link mode does not copy a file into storage. Its import records where the
file is (`MediaFile.linked_path`, relative to MEDIA_SOURCE_ROOT), keeps a thumbnail in storage,
and leaves the file where it is: playing it, downloading it and reading its timecode all read
the file on the server, through `routers/linked_stream.py`.

That is why a linked video has to be one a browser plays as it is. There is no transcode to fall
back on, so `unplayable_reason` refuses what no browser reads (HEVC, ProRes, MKV, AVI,
uncompressed audio...) with a message that says what to do, and the folder can be added in copy
mode instead.

The file is always opened through `media_source.open_source_file`, so the rules of that module
(relative paths, no link followed, no way out of the root) apply every time a byte is read, and
ffprobe and ffmpeg are handed the descriptor of that checked file, never a path.
"""
import json
import logging
import math
import os
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt

from ..config import settings
from ..models.asset import MediaFile
from .media_source import SourceFile

log = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 60
THUMBNAIL_TIMEOUT_SECONDS = 120
TOKEN_HOURS = 24
THUMBNAIL_KEY_NAME = "thumbnail.jpg"

# The containers a browser opens, by extension, and the type each is served as. A QuickTime file
# is served as MP4 because the two share their layout and browsers only recognise the latter.
PLAYABLE_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/mp4",
    ".webm": "video/webm",
}
_PLAYABLE_FORMATS = {".webm": ("webm",)}
_PLAYABLE_MP4_FORMATS = ("mov", "mp4")
_PLAYABLE_VIDEO = ("h264", "vp8", "vp9", "av1")
_PLAYABLE_PIXEL_FORMATS = ("yuv420p", "yuvj420p")
_PLAYABLE_AUDIO = ("aac", "mp3", "opus", "vorbis")

# The poster frame: fitted in 1280x1280, de-squeezed and with square pixels, like the one the
# transcoder makes, so a linked video and a copied one look alike in a grid.
_THUMBNAIL_FILTER = (
    "scale=w='trunc(iw*min(1\\,sar)/2)*2':h='trunc(ih/max(1\\,sar)/2)*2',setsar=1,"
    "scale=1280:1280:force_original_aspect_ratio=decrease:force_divisible_by=2,"
    "setsar=1,format=yuvj420p"
)


class LinkedMediaError(Exception):
    """A linked video that cannot be read or played. The message is written for the person who
    sees it and never contains a path."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def is_linked(media_file: Optional[MediaFile]) -> bool:
    linked_path = getattr(media_file, "linked_path", None)
    return isinstance(linked_path, str) and bool(linked_path)


# ── Access tokens ────────────────────────────────────────────────────────────

def create_linked_token(
    media_file_id: uuid.UUID, download_filename: Optional[str] = None,
    expires_hours: int = TOKEN_HOURS,
) -> str:
    """A short-lived JWT that lets its holder read one linked file, like the HLS token does for
    a ladder. `download_filename` makes the response a download saved under that name."""
    payload = {
        "sub": "linked",
        "mf": str(media_file_id),
        "exp": datetime.now(timezone.utc) + timedelta(hours=expires_hours),
    }
    if download_filename:
        payload["dl"] = download_filename
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_linked_token(token: str) -> dict:
    """The claims of a valid linked-file token. Raises LinkedMediaError otherwise."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.InvalidTokenError:
        raise LinkedMediaError("Invalid or expired token", 401) from None
    if payload.get("sub") != "linked" or not isinstance(payload.get("mf"), str):
        raise LinkedMediaError("Invalid token type", 403)
    return payload


def linked_stream_url(media_file_id: uuid.UUID, download_filename: Optional[str] = None) -> str:
    """The URL a client plays or downloads a linked file from, relative to the API."""
    token = create_linked_token(media_file_id, download_filename)
    return f"/stream/linked/{media_file_id}?token={token}"


def content_type_for(filename: str) -> str:
    return PLAYABLE_CONTENT_TYPES.get(os.path.splitext(filename)[1].lower(), "video/mp4")


# ── Reading the file with ffprobe and ffmpeg ─────────────────────────────────

def _run(argv: list[str], source: SourceFile, timeout: int) -> subprocess.CompletedProcess:
    """Run `argv` (which names the file as `{fd}`) on the open file of `source`.

    The child inherits the checked descriptor and opens it again as `/proc/self/fd/N`: that is
    the very file that was checked and not a path that could be swapped meanwhile, and it is
    a fresh, seekable open with its own offset, which the parent's pread reads are not
    disturbed by. (ffmpeg's `fd:N` is not usable: it refuses a descriptor given in the URL, and
    `pipe:N` cannot seek, so an MP4 whose index is at the end would not open.)
    """
    fd = source.fileno()
    args = [part.replace("{fd}", f"/proc/self/fd/{fd}") for part in argv]
    extra = {"pass_fds": (fd,)} if os.name == "posix" else {}
    try:
        return subprocess.run(
            args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **extra,
        )
    except subprocess.TimeoutExpired:
        raise LinkedMediaError(
            "Reading this video took too long. The storage it is on may be slow or unavailable."
        ) from None
    except OSError:
        raise LinkedMediaError("ffmpeg is not available on the server.") from None


def run_ffprobe(source: SourceFile, timeout: int = PROBE_TIMEOUT_SECONDS) -> dict:
    """ffprobe's JSON for the file: its format and every stream."""
    result = _run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", "{fd}"],
        source, timeout,
    )
    if result.returncode != 0:
        raise LinkedMediaError("This file could not be read as a video.")
    try:
        data = json.loads(result.stdout or b"{}")
    except ValueError:
        raise LinkedMediaError("This file could not be read as a video.") from None
    if not isinstance(data, dict):
        raise LinkedMediaError("This file could not be read as a video.")
    return data


@dataclass
class LinkedProbe:
    format_name: str
    video_codec: str
    pixel_format: str
    audio_codec: Optional[str]
    width: int
    height: int
    fps: float
    duration_seconds: float


def _number(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _frame_rate(raw) -> float:
    if isinstance(raw, str) and "/" in raw:
        numerator, _, denominator = raw.partition("/")
        denominator_value = _number(denominator)
        if denominator_value:
            return _number(numerator) / denominator_value
    return 0.0


def parse_probe(data: dict) -> LinkedProbe:
    """What the import needs from ffprobe's output. Raises LinkedMediaError when the file has
    no picture."""
    streams = [s for s in data.get("streams") or [] if isinstance(s, dict)]
    video = next(
        (
            s for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    if video is None:
        raise LinkedMediaError("This file has no video.")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    format_data = data.get("format") if isinstance(data.get("format"), dict) else {}
    duration = _number(video.get("duration")) or _number(format_data.get("duration"))
    return LinkedProbe(
        format_name=str(format_data.get("format_name") or ""),
        video_codec=str(video.get("codec_name") or ""),
        pixel_format=str(video.get("pix_fmt") or ""),
        audio_codec=str(audio.get("codec_name") or "unknown") if audio else None,
        width=int(_number(video.get("width"))),
        height=int(_number(video.get("height"))),
        fps=_frame_rate(video.get("r_frame_rate")) or _frame_rate(video.get("avg_frame_rate")),
        duration_seconds=duration,
    )


def unplayable_reason(filename: str, probe: LinkedProbe, *, advice: bool = True) -> Optional[str]:
    """Why a browser cannot play this file as it is, or None when it can. With `advice`, the
    reason ends with what to do about it."""
    extension = os.path.splitext(filename)[1].lower()
    tail = (
        " Convert it to H.264 MP4, or switch the folder to copy mode, which transcodes it."
        if advice else ""
    )
    expected = _PLAYABLE_FORMATS.get(extension, _PLAYABLE_MP4_FORMATS)
    if extension not in PLAYABLE_CONTENT_TYPES or not any(
        name in probe.format_name.split(",") for name in expected
    ):
        shown = extension or "this kind of file"
        return f"A browser cannot play {shown} files as they are.{tail}"
    if probe.video_codec not in _PLAYABLE_VIDEO:
        return f"A browser cannot play {probe.video_codec or 'this'} video as it is.{tail}"
    if probe.video_codec == "h264" and probe.pixel_format not in _PLAYABLE_PIXEL_FORMATS:
        return (
            f"A browser cannot play H.264 video in {probe.pixel_format or 'this pixel format'}"
            f" as it is.{tail}"
        )
    if probe.audio_codec is not None and probe.audio_codec not in _PLAYABLE_AUDIO:
        return f"A browser cannot play {probe.audio_codec} audio as it is.{tail}"
    return None


def make_thumbnail(source: SourceFile, duration_seconds: float) -> bytes:
    """A JPEG poster frame, taken a tenth of the way in (at most 5 s) and, failing that, at
    the very start."""
    wanted = min(duration_seconds * 0.1, 5.0) if duration_seconds else 0.0
    attempts = [wanted, 0.0] if wanted else [0.0]
    for seconds in attempts:
        result = _run(
            [
                "ffmpeg", "-v", "error", "-nostdin", "-ss", f"{seconds:.3f}", "-i", "{fd}",
                "-frames:v", "1", "-an", "-sn", "-vf", _THUMBNAIL_FILTER,
                "-q:v", "3", "-f", "mjpeg", "pipe:1",
            ],
            source, THUMBNAIL_TIMEOUT_SECONDS,
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
    raise LinkedMediaError("No picture could be read from this video.")
