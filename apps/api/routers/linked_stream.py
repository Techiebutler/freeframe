"""Playing and downloading the videos a watched folder links instead of copying.

`GET /stream/linked/{media_file_id}?token=...` is what `/assets/{id}/stream` (and its share-link
twin) hands out for a linked video, the way it hands out an HLS proxy URL for a copied one: the
token, signed for that one file and valid for a day, is the whole authorisation, so a `<video>`
element can use the URL as it is.

The bytes are read from the media root on every request, with `Range` support so the player can
seek, and the file is opened through `media_source.open_source_file`: a path that is not
relative, goes through a link or leaves the root is refused here as it is everywhere else, even
if a database row were edited to say so.
"""
import logging
import re
import uuid
from typing import Iterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from ..database import get_db
from ..models.asset import Asset, AssetVersion, MediaFile
from ..models.media_source import WatchedFolderFile
from ..models.project import Project
from ..services import linked_media
from ..services import media_source as source
from ..services.s3_service import build_content_disposition

log = logging.getLogger(__name__)

router = APIRouter(prefix="/stream", tags=["streaming"])

CHUNK_BYTES = 1024 * 1024
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def parse_range(header: Optional[str], size: int) -> Optional[tuple[int, int]]:
    """The inclusive byte range a `Range` header asks for, or None to serve the whole file.

    A header that is not a single `bytes=` range is ignored, as the standard allows. One that
    starts past the end of the file is a 416.
    """
    match = _RANGE.fullmatch((header or "").strip())
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        length = int(last)
        if length == 0 or size == 0:
            raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        return max(size - length, 0), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if last and end < start:
        return None
    if start >= size:
        raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    return start, min(end, size - 1)


def _chunks(src: source.SourceFile, start: int, end: int) -> Iterator[bytes]:
    position = start
    try:
        while position <= end:
            chunk = src.read_at(position, min(CHUNK_BYTES, end - position + 1))
            if not chunk:
                break
            position += len(chunk)
            yield chunk
    finally:
        src.close()


@router.get("/linked/{media_file_id}")
def stream_linked_file(
    media_file_id: uuid.UUID,
    request: Request,
    token: str = Query(...),
    db: Session = Depends(get_db),
):
    try:
        claims = linked_media.decode_linked_token(token)
    except linked_media.LinkedMediaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    if claims["mf"] != str(media_file_id):
        raise HTTPException(status_code=403, detail="Invalid token type")

    row = (
        db.query(
            MediaFile.linked_path, MediaFile.original_filename,
            WatchedFolderFile.size_bytes, WatchedFolderFile.mtime_ns,
            WatchedFolderFile.fingerprint,
        )
        .join(AssetVersion, AssetVersion.id == MediaFile.version_id)
        .join(Asset, Asset.id == AssetVersion.asset_id)
        .join(Project, Project.id == Asset.project_id)
        .outerjoin(WatchedFolderFile, WatchedFolderFile.version_id == AssetVersion.id)
        .filter(
            MediaFile.id == media_file_id,
            AssetVersion.deleted_at.is_(None),
            Asset.deleted_at.is_(None),
            Project.deleted_at.is_(None),
        )
        .first()
    )
    if row is None or not row.linked_path:
        raise HTTPException(status_code=404, detail="Media file not found")
    linked_path, original_filename = row.linked_path, row.original_filename
    # The read can last as long as the video does: do not hold a connection for it.
    db.rollback()

    try:
        src = source.bounded(source.open_source_file, linked_path)
    except source.MediaSourceError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail="This video is no longer on the server. It was moved or deleted from "
                       "the watched folder.",
            )
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    try:
        size, mtime_ns = src.current_state()
        # A replaced source must not make V1 silently play V2. A date-only change is harmless.
        if (
            row.fingerprint
            and (size, mtime_ns) != (row.size_bytes, row.mtime_ns)
            and source.fingerprint(src, size) != row.fingerprint
        ):
            raise HTTPException(
                status_code=409,
                detail="This version's file was replaced in the watched folder. "
                       "Its original content is no longer available on the server.",
            )
        byte_range = parse_range(request.headers.get("range"), size)
    except OSError:
        src.close()
        log.warning("The linked file for media %s could not be verified", media_file_id)
        raise HTTPException(status_code=503, detail="This video could not be read from the server.") from None
    except BaseException:
        src.close()
        raise

    headers = {"Accept-Ranges": "bytes"}
    if claims.get("dl"):
        headers["Content-Disposition"] = build_content_disposition(str(claims["dl"]))
    if byte_range is None:
        start, end, status_code = 0, size - 1, 200
    else:
        start, end = byte_range
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(max(end - start + 1, 0))

    return StreamingResponse(
        _chunks(src, start, end),
        status_code=status_code,
        headers=headers,
        media_type=linked_media.content_type_for(original_filename),
        background=BackgroundTask(src.close),
    )
