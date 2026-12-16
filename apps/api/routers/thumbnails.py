"""A video version's thumbnail, chosen by hand (#703).

Three endpoints on one version of a video asset, for editors and owners (the
people who can rename the asset):

- ``PUT .../thumbnail`` with ``time_seconds``: the server takes the frame at
  that time from the original upload, with the tone mapping and geometry the
  automatic thumbnail gets.
- ``POST .../thumbnail/image``: an uploaded JPEG or PNG, fitted into the same
  box.
- ``DELETE .../thumbnail``: back to the automatic thumbnail.

The chosen picture goes in ``media_files.s3_key_thumbnail_custom``, beside the
generated one, so a reset is instant and reprocessing the version does not
overwrite the choice. Every place that shows a thumbnail reads
``MediaFile.thumbnail_key``, so the choice shows in the project grid, folder
previews and share links alike.
"""
import logging
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.asset import Asset, AssetType, AssetVersion, MediaFile, ProcessingStatus
from ..models.project import ProjectRole
from ..models.user import User
from ..services.permissions import require_project_role
from ..services.s3_service import (
    delete_object,
    generate_internal_presigned_get_url,
    generate_presigned_get_url,
    put_object,
)

log = logging.getLogger(__name__)

router = APIRouter(tags=["thumbnails"])

MAX_THUMBNAIL_IMAGE_BYTES = 20 * 1024 * 1024


class ThumbnailFrameRequest(BaseModel):
    # Seconds from the start of the video, as the player reports its position.
    time_seconds: float = Field(ge=0)


class ThumbnailResponse(BaseModel):
    thumbnail_url: str | None = None
    # True while a chosen thumbnail is in place; the menu offers a reset then.
    custom: bool = False


def _video_media_file(
    db: Session, asset_id: uuid.UUID, version_id: uuid.UUID, user: User,
) -> tuple[Asset, AssetVersion, MediaFile]:
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, user, ProjectRole.editor)
    version = db.query(AssetVersion).filter(
        AssetVersion.id == version_id,
        AssetVersion.asset_id == asset.id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if asset.asset_type != AssetType.video:
        # Images are their own thumbnail and audio shows a waveform.
        raise HTTPException(status_code=409, detail="Only a video's thumbnail can be chosen")
    if version.processing_status != ProcessingStatus.ready:
        raise HTTPException(status_code=409, detail="The version is still processing")
    media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
    if not media_file:
        raise HTTPException(status_code=404, detail="Version has no media file")
    return asset, version, media_file


def _custom_key(asset: Asset, version: AssetVersion) -> str:
    # Under the version's transcode output prefix, so the version's purge and
    # the orphan sweep already cover it. A new name every time: the object is
    # served with a day of browser caching, and the same key would keep
    # showing the old picture.
    return (
        f"processed/{asset.project_id}/{asset.id}/{version.id}/"
        f"thumbnail-custom-{uuid.uuid4().hex[:12]}.jpg"
    )


def _store(db: Session, media_file: MediaFile, jpeg: Path, key: str) -> ThumbnailResponse:
    put_object(
        key, jpeg.read_bytes(), content_type="image/jpeg",
        cache_control="max-age=86400", media=True,
    )
    # The row was read before the render, without a lock, so a set or reset
    # that ran meanwhile has already replaced the key it holds. Read it again
    # under a row lock and replace what is there now: two racing requests then
    # each delete what the other stored, instead of both deleting the same old
    # key and leaving one new object that nothing points at.
    locked = _lock(db, media_file)
    previous = locked.s3_key_thumbnail_custom
    locked.s3_key_thumbnail_custom = key
    db.commit()
    _delete_quietly(previous)
    return _response(locked)


def _lock(db: Session, media_file: MediaFile) -> MediaFile:
    locked = (
        db.query(MediaFile)
        .filter(MediaFile.id == media_file.id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not locked:
        raise HTTPException(status_code=404, detail="Version has no media file")
    return locked


def _delete_quietly(key: str | None) -> None:
    # After the commit, so a failed delete leaves an unused object rather than
    # a row pointing at nothing. The orphan sweep does not collect it, since it
    # treats the live version's whole processed/ prefix as live; purging the
    # version does.
    if not key:
        return
    try:
        delete_object(key)
    except Exception:
        log.warning("thumbnails: could not delete replaced thumbnail %s", key, exc_info=True)


def _log_failure(what: str, media_file: MediaFile, e: Exception) -> None:
    # ffmpeg's own words go to the log, not to the editor: they can name
    # temp paths and the storage host.
    log.warning(
        "thumbnails: %s for media file %s failed: %s (%s)",
        what, media_file.id, e, getattr(e, "detail", "") or "no detail",
    )


def _response(media_file: MediaFile) -> ThumbnailResponse:
    key = media_file.thumbnail_key
    return ThumbnailResponse(
        thumbnail_url=generate_presigned_get_url(key) if key else None,
        custom=media_file.has_custom_thumbnail,
    )


@router.put(
    "/assets/{asset_id}/versions/{version_id}/thumbnail",
    response_model=ThumbnailResponse,
)
def set_thumbnail_from_frame(
    asset_id: uuid.UUID,
    version_id: uuid.UUID,
    body: ThumbnailFrameRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Use the frame at `time_seconds` of the original upload as the thumbnail."""
    from packages.transcoder.thumbnail import ThumbnailError, render_frame

    asset, version, media_file = _video_media_file(db, asset_id, version_id, current_user)
    # The player stopped at the end reports exactly the duration; the renderer
    # takes the last frame then. Only a time beyond the end is refused.
    if media_file.duration_seconds and body.time_seconds > media_file.duration_seconds:
        raise HTTPException(status_code=422, detail="That time is past the end of the video")
    with tempfile.TemporaryDirectory(prefix="ff-thumb-") as tmp:
        out = Path(tmp) / "frame.jpg"
        try:
            render_frame(
                generate_internal_presigned_get_url(media_file.s3_key_raw),
                body.time_seconds,
                out,
            )
        except ThumbnailError as e:
            _log_failure("frame", media_file, e)
            raise HTTPException(status_code=422, detail=str(e)) from e
        return _store(db, media_file, out, _custom_key(asset, version))


@router.post(
    "/assets/{asset_id}/versions/{version_id}/thumbnail/image",
    response_model=ThumbnailResponse,
)
def set_thumbnail_from_image(
    asset_id: uuid.UUID,
    version_id: uuid.UUID,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Use an uploaded JPEG or PNG as the thumbnail, fitted into the thumbnail box.

    A plain `def`, so FastAPI runs it in the threadpool: ffmpeg, S3 and the
    database all block, and an `async def` would hold the event loop while
    they run.
    """
    from packages.transcoder.thumbnail import ThumbnailError, image_format, render_image

    asset, version, media_file = _video_media_file(db, asset_id, version_id, current_user)
    data = file.file.read(MAX_THUMBNAIL_IMAGE_BYTES + 1)
    if len(data) > MAX_THUMBNAIL_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="The image must be under 20 MB")
    # The bytes decide, not the client's Content-Type.
    kind = image_format(data[:8])
    if kind is None:
        raise HTTPException(status_code=400, detail="The image must be a JPEG or PNG")
    with tempfile.TemporaryDirectory(prefix="ff-thumb-") as tmp:
        src = Path(tmp) / f"upload.{'png' if kind == 'png' else 'jpg'}"
        src.write_bytes(data)
        out = Path(tmp) / "thumbnail.jpg"
        try:
            render_image(src, out)
        except ThumbnailError as e:
            _log_failure("image", media_file, e)
            raise HTTPException(status_code=400, detail=str(e)) from e
        return _store(db, media_file, out, _custom_key(asset, version))


@router.delete(
    "/assets/{asset_id}/versions/{version_id}/thumbnail",
    response_model=ThumbnailResponse,
)
def reset_thumbnail(
    asset_id: uuid.UUID,
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Go back to the automatic thumbnail. Instant: the generated one was kept."""
    _, _, media_file = _video_media_file(db, asset_id, version_id, current_user)
    if not media_file.s3_key_thumbnail_custom:
        return _response(media_file)
    # Under the row lock, for the same reason as `_store`.
    locked = _lock(db, media_file)
    previous = locked.s3_key_thumbnail_custom
    if previous:
        locked.s3_key_thumbnail_custom = None
        db.commit()
        _delete_quietly(previous)
    return _response(locked)
