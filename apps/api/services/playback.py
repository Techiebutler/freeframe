"""The uploaded file as something a viewer can play directly.

A transcode exists so a camera master plays everywhere. Where the browser can
play the master itself and the link can carry it, playing the master is both
sharper and cheaper than a ladder built for the slowest viewer: the ladder's
top rung is capped at 1080p by default, while the master keeps every pixel it
was uploaded with.

This module decides only *who may be offered* the master. Whether a particular
browser can decode it, and whether a particular connection can sustain it, are
questions the client answers: browser codec support differs (Safari's HEVC,
Chrome's H.264 subset) and a link's speed is only knowable from the client's
own measurements. The server hands out a presigned URL; the player decides.

Reusing the download policy is deliberate. An original stream is capturable in
exactly the way a download is, so it must not be more generous: project members
always, everyone else only where the instance already lets them have the master
(`allow_original_downloads`). See services/downloads.py.
"""
import logging
from typing import Optional

from sqlalchemy.orm import Session

from ..models.asset import Asset, AssetType, MediaFile
from ..models.user import User
from ..schemas.asset import OriginalSource
from .downloads import may_download_original
from .s3_service import generate_presigned_get_url

logger = logging.getLogger(__name__)

# The player may hold this URL for a long review session, so it lives as long as
# the HLS token it sits beside: a review can outlast a one-hour signature, and a
# master that expires mid-session would drop the viewer back to the ladder. That
# is a deliberate tradeoff against link revocation: the HLS token has the same
# lifetime on main, and the master is not signed longer than the transcode the
# player is already watching. Signing it shorter would mean re-fetching the
# stream and recovering from a 403 mid-playback, which this feature does not do.
ORIGINAL_STREAM_EXPIRY_SECONDS = 24 * 60 * 60

# Audio codecs a browser can be expected to decode directly. Video-only support
# is not enough: an AC-3 master passes a `loadeddata` probe in Chrome and then
# plays silent. The list is deliberately narrower than ffmpeg: AAC, Opus and
# MP3 are the compressed codecs HTML media supports broadly, and PCM is the
# usual camera/NLE audio in MOV. Anything else -- AC-3, E-AC-3, DTS, TrueHD --
# keeps the ladder, whose AAC track always plays.
_DIRECT_PLAY_AUDIO_CODECS = frozenset({
    "aac", "mp3", "opus",
    "pcm_s16le", "pcm_s24le", "pcm_s32le",
    "pcm_s16be", "pcm_s24be", "pcm_s32be",
    "pcm_f32le", "pcm_f32be", "pcm_u8",
})


def may_stream_original(
    db: Session, asset: Asset, media_file: MediaFile, user: Optional[User],
    *,
    share_link_allows_download: Optional[bool] = None,
) -> bool:
    """Whether this caller may be offered the uploaded file for playback.

    A share link's own download switch is a second gate. The instance setting
    says an instance is willing to hand out originals at all; it does not
    overrule an individual link created as view-only. `None` means the request
    is not on a share path and the link gate does not apply.
    """
    if asset.asset_type != AssetType.video:
        return False
    if not media_file.s3_key_raw:
        return False
    if share_link_allows_download is not None and not share_link_allows_download:
        return False
    # Direct playback maps comments between two clocks. Without the measured
    # offset there is no honest map, so an older transcode keeps its ladder.
    if media_file.timeline_offset_seconds is None:
        return False
    # NULL audio_codec is "not measured", which is not the same as "no audio".
    codec = media_file.audio_codec
    if codec is None:
        return False
    if codec and codec not in _DIRECT_PLAY_AUDIO_CODECS:
        return False
    return may_download_original(db, asset, user)


def _number(value) -> Optional[float]:
    """A real number, or None for anything a malformed row might hold instead."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def original_stream_source(
    db: Session, asset: Asset, media_file: MediaFile, user: Optional[User],
    *,
    share_link_allows_download: Optional[bool] = None,
) -> Optional[OriginalSource]:
    """The original as a playable source, or None where it must not be offered.

    Direct playback is an enhancement on top of a working ladder, never a
    dependency of it: anything unexpected here -- a refused signature, a row
    with no size, a storage client that will not answer -- leaves the viewer on
    the transcode rather than failing the request that also serves it.
    """
    try:
        if not may_stream_original(
            db, asset, media_file, user,
            share_link_allows_download=share_link_allows_download,
        ):
            return None
        return _build_source(media_file)
    except Exception as exc:  # noqa: BLE001 - playback must not depend on this
        logger.warning(
            "direct playback unavailable for media file %s: %s",
            getattr(media_file, "id", "?"), exc,
        )
        return None


def _build_source(media_file: MediaFile) -> OriginalSource:
    duration = _number(media_file.duration_seconds)
    size = _number(media_file.file_size_bytes)
    bitrate = round(size * 8 / duration) if duration and duration > 0 and size else None
    width = media_file.width if isinstance(media_file.width, int) else None
    height = media_file.height if isinstance(media_file.height, int) else None
    content_type = (
        media_file.mime_type
        if isinstance(media_file.mime_type, str) and media_file.mime_type
        else "application/octet-stream"
    )
    return OriginalSource(
        url=generate_presigned_get_url(
            media_file.s3_key_raw, expires_in=ORIGINAL_STREAM_EXPIRY_SECONDS,
        ),
        content_type=content_type,
        size_bytes=int(size) if size is not None and size >= 0 else 0,
        duration_seconds=duration if duration and duration > 0 else None,
        bitrate_bps=bitrate,
        width=width,
        height=height,
        timeline_offset_seconds=float(media_file.timeline_offset_seconds),
        audio_codec=media_file.audio_codec or "",
    )
