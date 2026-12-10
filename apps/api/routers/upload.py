import logging
import math
import os
import ssl
import time
from botocore.exceptions import (
    BotoCoreError, ClientError, HTTPClientError, SSLError,
    ConnectionError as BotoConnectionError,
)
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.orm import Session
import uuid
from datetime import datetime, timedelta, timezone
from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.user import User
from ..models.asset import Asset, AssetVersion, MediaFile, AssetType, ProcessingStatus, FileType
from ..models.folder import Folder
from ..models.project import Project
from ..services.s3_service import (
    ObjectSizeUnavailable,
    create_multipart_upload, presign_upload_part,
    complete_multipart_upload, abort_multipart_upload,
    list_upload_parts, head_object_size, UPLOAD_GONE_CODES,
    MultipartUploadGone, MultipartListingUnsupported,
)
from ..services.permissions import (
    asset_project_is_live, get_project_member, require_asset_project_live, require_project_role,
)
from ..models.project import ProjectRole
from ..schemas.upload import (
    InitiateUploadRequest, InitiateUploadResponse,
    PresignPartRequest, PresignPartResponse,
    CompleteUploadRequest, CompleteUploadResponse, AbortUploadRequest,
    ResumeUploadResponse,
    CHUNK_SIZE_BYTES, NON_MEDIA_CONTENT_TYPE, _format_bytes,
    file_type_for, is_media_mime, mime_to_asset_type, non_media_mime, normalize_mime,
    version_type_error,
)
from ..services.storage import choose_part_size, get_allow_non_media_uploads, upload_guard_error
from ..services.versions import next_version_number

logger = logging.getLogger(__name__)

# A completion slower than this is logged with where the time went. Logged as a
# warning because nothing configures this logger: only warnings reach the API's
# output, and a fast completion is not worth a line per upload.
SLOW_COMPLETION_SECONDS = 5.0

router = APIRouter(prefix="/upload", tags=["upload"])

@router.post("/initiate", response_model=InitiateUploadResponse)
def initiate_upload(
    body: InitiateUploadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Validate mime type. A type that is not media is accepted only where the
    # instance allows files that are not media, and never reaches the transcoder.
    # Every check below and the stored value read the normalized type, so
    # `Video/MP4` and `video/mp4; codecs=avc1` are the `video/mp4` they mean.
    declared = normalize_mime(body.mime_type)
    media = is_media_mime(declared)
    if not media and not get_allow_non_media_uploads(db):
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {body.mime_type}")
    mime_type = declared if media else non_media_mime(declared)
    guard_error = upload_guard_error(db, body.file_size_bytes)
    if guard_error:
        raise HTTPException(status_code=400, detail=guard_error)
    part_size, part_error = choose_part_size(db, body.file_size_bytes)
    if part_error:
        raise HTTPException(status_code=400, detail=part_error)

    # Verify project access (editor or above)
    project = db.query(Project).filter(Project.id == body.project_id, Project.deleted_at.is_(None)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_role(db, body.project_id, current_user, ProjectRole.editor)

    # Get or create asset
    if body.asset_id:
        asset = db.query(Asset).filter(Asset.id == body.asset_id, Asset.deleted_at.is_(None)).first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        if asset.project_id != body.project_id:
            raise HTTPException(status_code=400, detail="Asset does not belong to the specified project")
        type_error = version_type_error(asset.asset_type, declared)
        if type_error:
            raise HTTPException(status_code=400, detail=type_error)
    else:
        # Validate the target folder for a new asset: it must exist, belong to this project, and not
        # be soft-deleted -- otherwise a live asset could be placed under a trashed folder and later
        # hard-deleted by the retention GC's folder cascade. folder_id is only persisted here (new
        # asset); the new-version path above ignores it, so it must not be validated there.
        if body.folder_id is not None:
            folder = db.query(Folder).filter(
                Folder.id == body.folder_id,
                Folder.project_id == body.project_id,
                Folder.deleted_at.is_(None),
            ).first()
            if not folder:
                raise HTTPException(status_code=404, detail="Folder not found")

        asset_type = mime_to_asset_type(declared)
        asset = Asset(
            project_id=body.project_id,
            name=body.asset_name,
            asset_type=asset_type,
            created_by=current_user.id,
            folder_id=body.folder_id,
        )
        db.add(asset)
        db.flush()

    next_version = next_version_number(db, asset.id)

    # Build S3 key: raw/{project_id}/{asset_id}/{version_id}/{filename}
    version = AssetVersion(
        asset_id=asset.id,
        version_number=next_version,
        processing_status=ProcessingStatus.uploading,
        created_by=current_user.id,
    )
    db.add(version)
    db.flush()

    ext = os.path.splitext(body.original_filename)[1].lower()
    s3_key = f"raw/{body.project_id}/{asset.id}/{version.id}/original{ext}"

    # Initiate S3 multipart upload. A file that is not media is stored under a
    # fixed Content-Type, never the declared one: see NON_MEDIA_CONTENT_TYPE.
    try:
        upload_id = create_multipart_upload(s3_key, mime_type if media else NON_MEDIA_CONTENT_TYPE)
    except Exception as exc:  # noqa: BLE001 - classified by storage_initiate_error
        err = storage_initiate_error(exc)
        if err is None:
            raise
        db.rollback()
        raise err from exc

    # Record which S3 upload backs this version. Without it nothing server-side can
    # map a version to its multipart upload, so the reaper has to sweep the whole
    # bucket and presign-part has nothing to validate against.
    version.upload_id = upload_id
    version.last_activity_at = datetime.now(timezone.utc)
    # Pin the part size to the upload rather than leaving it to whatever constant
    # the browser's build carries. A resume has to cut the file on the same
    # boundaries the parts already in the bucket were cut on, and R2 rejects a
    # non-final part that is not the same size as its siblings.
    version.chunk_size_bytes = part_size

    # Create MediaFile record
    media_file = MediaFile(
        version_id=version.id,
        file_type=file_type_for(asset.asset_type),
        original_filename=body.original_filename,
        mime_type=mime_type,
        file_size_bytes=body.file_size_bytes,
        s3_key_raw=s3_key,
    )
    db.add(media_file)
    commit_initiated_upload(db, s3_key, upload_id)

    return InitiateUploadResponse(
        upload_id=upload_id,
        s3_key=s3_key,
        asset_id=asset.id,
        version_id=version.id,
        chunk_size_bytes=part_size,
    )


def _require_upload_project_live(db: Session, version: AssetVersion) -> None:
    """404 "Project not found" once the upload's project is deleted, so no more
    bytes go into it and nothing in it is transcoded. Abort is left open: it is what
    the client's Cancel sends, and it disposes of the upload's bytes now instead of
    leaving them to the reaper. Abort never promotes an upload into a deleted
    project either: it records it failed even when the object is assembled."""
    require_asset_project_live(db, version.asset_id)


@router.post("/presign-part", response_model=PresignPartResponse)
def presign_part(
    body: PresignPartRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if body.part_number < 1 or body.part_number > 10000:
        raise HTTPException(status_code=400, detail="Part number must be between 1 and 10000")

    # Verify the s3_key belongs to an upload initiated by this user
    media_file = db.query(MediaFile).filter(MediaFile.s3_key_raw == body.s3_key).first()
    if not media_file:
        raise HTTPException(status_code=404, detail="Upload not found")
    version = db.query(AssetVersion).filter(
        AssetVersion.id == media_file.version_id,
        # A version the reaper has already soft-deleted must not keep accepting
        # parts: those bytes would be written to a key nothing owns, and no later
        # sweep would attribute them to anything.
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version or version.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized for this upload")

    # Sign only the upload this version actually belongs to. Previously whatever
    # upload id the caller sent was passed straight to the signer, because there
    # was nothing recorded to compare it against. NULL means the row predates
    # that being stored, so it is accepted rather than breaking uploads that are
    # already in flight across the upgrade.
    if version.upload_id is not None and version.upload_id != body.upload_id:
        raise HTTPException(status_code=403, detail="Not authorized for this upload")
    _require_upload_project_live(db, version)

    url = presign_upload_part(body.s3_key, body.upload_id, body.part_number)

    # Proof of life for the reaper: an upload slower than its window is still
    # making progress and must not be aborted underneath the user.
    version.last_activity_at = datetime.now(timezone.utc)
    db.commit()

    return PresignPartResponse(presigned_url=url, part_number=body.part_number)


# Codes S3 and its clones use for "try again shortly", throttling included. Some
# stores answer them with a 4xx, so the code is checked as well as the status.
_TRANSIENT_STORAGE_CODES = frozenset({
    "SlowDown", "ServiceUnavailable", "InternalError", "RequestTimeout",
    "Throttling", "ThrottlingException", "TooManyRequests", "RequestThrottled",
})


# What a TLS failure says when the TLS setup itself is wrong: a certificate that
# does not validate, a protocol version the two ends do not share, or TLS spoken
# to a port that does not speak it. Matched lowercase against the whole error
# chain. Anything else -- the peer closing the connection or resetting it during
# the handshake, which a TCP proxy in front of restarting storage does -- is an
# outage like any dropped connection.
_TLS_CONFIG_MARKERS = (
    "certificate",
    "wrong version number",
    "unsupported protocol",
    "protocol version",
    "no protocols available",
    "unknown ca",
    "hostname",
)


def _tls_misconfigured(exc: BaseException) -> bool:
    """Whether an SSLError is a configuration fault that waiting will not fix.

    botocore raises its SSLError around urllib3's, around the `ssl` module's, so
    the whole chain is read: the wrapped error, causes and contexts, and their
    text. The endpoint URL botocore puts in its message is left out, so a host
    that happens to be called "certificates" decides nothing.
    """
    texts: list[str] = []
    urls: list[str] = []
    stack: list[object] = [exc]
    seen: set[int] = set()
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, ssl.SSLCertVerificationError):
            return True
        texts.append(str(e))
        if not isinstance(e, BaseException):
            continue
        kwargs = getattr(e, "kwargs", None)
        if isinstance(kwargs, dict):
            stack.append(kwargs.get("error"))
            if isinstance(kwargs.get("endpoint_url"), str):
                urls.append(kwargs["endpoint_url"])
        stack.extend([e.__cause__, e.__context__])
        stack.extend(a for a in e.args if isinstance(a, BaseException))
    text = " ".join(texts)
    for url in urls:
        text = text.replace(url, " ")
    return any(marker in text.lower() for marker in _TLS_CONFIG_MARKERS)


def storage_initiate_error(exc: Exception) -> HTTPException | None:
    """The coded answer for a storage failure while an upload is being started.

    503 `storage_unavailable` (with `Retry-After`) when waiting could help: storage
    could not be reached, timed out, cut a TLS handshake short, or is shedding load
    or throttling (a 429, or a throttling code on any status). 500 `storage_error`
    when it answered and refused (a 4xx, or a 501 for a call it does not
    implement), or its TLS setup is wrong (a certificate that does not validate, a
    protocol version mismatch): waiting will not fix either, and the admin has to.
    None for everything else, which the caller re-raises: a bad argument or a bug
    is not a storage outage and must stay loud.

    The web queue keys off `code` to decide between backing off and giving up.
    """
    transient = False
    if isinstance(exc, SSLError):
        # botocore files SSLError under ConnectionError, so this has to come first.
        transient = not _tls_misconfigured(exc)
    elif isinstance(exc, (BotoConnectionError, HTTPClientError)):
        transient = True
    elif isinstance(exc, ClientError):
        status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = exc.response.get("Error", {}).get("Code")
        # 429 is throttling whatever the code says. 501 is the store saying it
        # does not implement the call: a 5xx, but no wait will change it.
        transient = (
            (isinstance(status_code, int) and (status_code == 429 or (status_code >= 500 and status_code != 501)))
            or code in _TRANSIENT_STORAGE_CODES
        )
    else:
        return None

    # Handled here, so nothing else will record why storage failed.
    logger.warning("Storage failed while starting an upload: %r", exc)
    if transient:
        return HTTPException(
            status_code=503,
            detail={
                "code": "storage_unavailable",
                "message": "Could not reach storage to start this upload. Please retry.",
                "retry_after": 5,
            },
            headers={"Retry-After": "5"},
        )
    return HTTPException(
        status_code=500,
        detail={
            "code": "storage_error",
            "message": "Storage refused the upload. Ask your admin to check the storage settings.",
        },
    )


def commit_initiated_upload(db: Session, s3_key: str, upload_id: str) -> None:
    """Commit the version an initiate route just started a multipart upload for.

    CreateMultipartUpload has already succeeded by the time this runs, so a
    commit that fails would otherwise leave that upload in the bucket with no row
    naming it, and the client's retries add one more each time (#637: seven for
    one file on R2). Abort it before failing the request. Best-effort: an abort
    that fails is logged and the original error is what the caller gets, and the
    stale-upload reaper's bucket sweep is the backstop for what is left.

    The rollback comes first. Until it runs, PostgreSQL holds the failed
    transaction open, along with the key-share locks its inserts took on the
    rows they reference, and the abort is a storage call that can take as long
    as its retries do. A rollback that fails too (the connection is gone) is
    logged and does not replace the commit's error either.
    """
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception as rollback_exc:  # noqa: BLE001 - must not mask the commit's error
            logger.warning(
                "could not roll back after the version for %s failed to save: %r",
                s3_key, rollback_exc,
            )
        try:
            abort_multipart_upload(s3_key, upload_id)
        except Exception as abort_exc:  # noqa: BLE001 - must not mask the commit's error
            logger.warning(
                "could not abort multipart upload for %s after its version failed to "
                "save: %r", s3_key, abort_exc,
            )
        raise


def _storage_unreachable(what: str = "check") -> HTTPException:
    """The answer to "could not find out" on every path that has to give one.

    Never 409. A conflict says the request can never succeed, and this client
    treats it as final -- it marks the upload failed and fires /upload/abort -- so
    answering a storage hiccup that way destroys a version that may be complete.

    Coded the way `storage_initiate_error` codes its 503, so the web queue reads
    a `/parts` that cannot reach storage as a storage hold ("Waiting for
    storage") rather than as the user's connection. `message` is the sentence
    the string detail used to be, which is what a client shows.
    """
    return HTTPException(
        status_code=503,
        detail={
            "code": "storage_unavailable",
            "message": f"Could not reach storage to {what} this upload. Please retry.",
            "retry_after": 5,
        },
        headers={"Retry-After": "5"},
    )


def _already_assembled(s3_key: str, expected_bytes: int, version_id) -> bool | None:
    """Whether a fully assembled object is sitting at `s3_key` at the expected size.

    Three answers, not two: True, False, and None for "storage could not tell us".
    Used to distinguish "this upload already finished" from "this upload is gone".
    Size rather than ETag, because a completed multipart object's ETag is a
    composite whose form is not guaranteed off AWS.

    The third answer is the point. Every caller here does something destructive or
    user-visible with a False -- marks a version failed and hands it to the reaper,
    or tells a client its upload is not there -- and a failed lookup is not
    evidence of absence. Collapsing the two loses finished uploads: a HeadObject
    that times out during an abort would write off a fully transferred master as
    `failed`, and nothing ever transcodes a failed version.
    """
    try:
        return head_object_size(s3_key) == expected_bytes
    except (ClientError, BotoCoreError, ObjectSizeUnavailable):
        # All three, because they are the three ways to not get an answer: a refusal
        # from the backend is a ClientError, never reaching it --
        # EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError -- is a
        # BotoCoreError, and a 200 carrying no size at all is neither.
        logger.warning("could not check whether upload %s already completed", version_id,
                       exc_info=True)
        return None


def _pinned_chunk_size(version, stored: list[dict]) -> int:
    """The part size this upload is cut on.

    The recorded value wins. It is NULL only for versions created before it was
    recorded, and for those the parts already in the bucket are better evidence
    than today's constant: a part that is not the object's last one is a full
    chunk by definition, and a part whose number is below some other held part's
    number cannot be the last one. That needs two parts to work, which is why the
    constant remains the final fallback -- with nothing uploaded there is nothing
    to be inconsistent with.
    """
    if version.chunk_size_bytes:
        return version.chunk_size_bytes
    if len(stored) >= 2:
        highest = max(p["PartNumber"] for p in stored)
        full = [p["Size"] for p in stored if p["PartNumber"] < highest and p.get("Size")]
        if full:
            # max rather than any: a short part would be a broken upload, and
            # under-reporting the chunk size is the failure that corrupts.
            return max(full)
    return CHUNK_SIZE_BYTES


def _held_part_numbers(stored: list[dict], chunk_size: int, total_bytes: int) -> list[int]:
    """Which parts the backend already holds, at the size this upload cuts them at.

    Size, not ETag. ETag-as-MD5 holds on S3, MinIO and Garage, but it is a
    convention rather than a guarantee: bucket-level default encryption changes
    it invisibly -- create_multipart_upload passes no encryption settings, so
    an operator's SSE-KMS default is not something this code can see -- and
    rclone ships `use_multipart_etag: false` for R2 and SeaweedFS,
    which is the reference client saying the vendor docs are wrong. Size is
    reported by every backend and means the same thing on all of them.

    A part that does not match is simply left out and sent again. That is free:
    re-PUTting a part number into an open multipart upload replaces it.

    A part number listed more than once is left out too. SeaweedFS keeps both
    writes of a retried part, and telling them apart needs exactly the ETag
    comparison this function refuses to rely on. Completion rejects such an
    upload either way; re-sending is at least the branch that does not assemble
    bytes we did not choose.
    """
    total_parts = math.ceil(total_bytes / chunk_size) if chunk_size > 0 else 0
    counts: dict[int, int] = {}
    for part in stored:
        counts[part["PartNumber"]] = counts.get(part["PartNumber"], 0) + 1

    held = []
    for part in stored:
        number = part["PartNumber"]
        if number < 1 or number > total_parts or counts[number] > 1:
            continue
        expected = (
            total_bytes - (total_parts - 1) * chunk_size
            if number == total_parts
            else chunk_size
        )
        if part.get("Size") == expected:
            held.append(number)
    return sorted(held)


# At least as long as the web client's `LIVE_WINDOW_MS`: every request the
# client refuses on activity has to be one that did not record any.
RESUME_TOUCH_INTERVAL = timedelta(minutes=5)


@router.get("/{version_id}/parts", response_model=ResumeUploadResponse)
def list_held_parts(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """What an interrupted upload still needs, so the client can send only that.

    Keyed on the version rather than on a client-supplied key and upload id. The
    upload id is recorded server-side, so the caller does not have to have
    survived the interruption holding it -- which is the common case, since a
    closed tab takes it with it. It also means no form of bucket scan is
    involved: ListMultipartUploads treats its Prefix as an exact key on MinIO
    (minio/minio#20989) and is served there from a node-local cache that is empty
    after a restart, so a scan is not a mechanism this can be built on.

    Like the rest of `/upload/*`, this is exempt from the global rate limiter and
    makes one ListParts call per request.
    """
    version = db.query(AssetVersion).filter(
        AssetVersion.id == version_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if version.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized for this upload")
    _require_upload_project_live(db, version)
    if version.processing_status != ProcessingStatus.uploading:
        # Nothing to resume: the version has either finished, been resolved as
        # failed, or been completed by another tab. The client shows the real
        # status instead of an offer it cannot honour.
        raise HTTPException(
            status_code=409, detail=f"This upload is already {version.processing_status.value}."
        )

    media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
    if not media_file or not media_file.s3_key_raw:
        raise HTTPException(status_code=404, detail="Upload not found for this version")
    if not version.upload_id:
        # A row from before upload ids were recorded. There is no way to name the
        # multipart upload it belongs to, so its parts cannot be reached.
        raise HTTPException(
            status_code=409,
            detail="This upload cannot be resumed. Please upload the file again.",
        )

    s3_key = media_file.s3_key_raw
    # Captured before anything below records this request as activity. Both
    # initiate paths set it, so it is only missing on a row older than the column.
    previous_activity = version.last_activity_at
    try:
        stored = list_upload_parts(s3_key, version.upload_id)
    except MultipartUploadGone:
        # Either the reaper took it, or CompleteMultipartUpload already ran and
        # only the status write is missing. HeadObject is what tells those apart,
        # and getting it wrong in the second direction tells a user whose file is
        # sitting in the bucket to send all of it again.
        assembled = _already_assembled(s3_key, media_file.file_size_bytes, version.id)
        if assembled is None:
            raise _storage_unreachable()
        if not assembled:
            raise HTTPException(
                status_code=409,
                detail="This upload is no longer available. Please upload the file again.",
            )
        return ResumeUploadResponse(
            state="assembled",
            upload_id=version.upload_id,
            s3_key=s3_key,
            asset_id=version.asset_id,
            version_id=version.id,
            chunk_size_bytes=_pinned_chunk_size(version, []),
            file_size_bytes=media_file.file_size_bytes,
            original_filename=media_file.original_filename,
            mime_type=media_file.mime_type,
            held_part_numbers=[],
            last_activity_at=previous_activity,
            server_time=datetime.now(timezone.utc),
        )
    except MultipartListingUnsupported:
        # No listing, so nothing is known to be held and every part is sent
        # again. The upload still resumes in the sense that matters -- it goes
        # into the same multipart upload and completes -- it just saves nothing.
        logger.info(
            "storage backend does not support ListParts; upload %s restarts from part 1",
            version.id,
        )
        stored = []
    except (ClientError, BotoCoreError) as e:
        logger.warning("listing parts for upload %s failed: %s", version.id, e)
        raise _storage_unreachable() from e

    chunk_size = _pinned_chunk_size(version, stored)
    held = _held_part_numbers(stored, chunk_size, media_file.file_size_bytes)

    # Same proof of life presign-part records. Asking to resume is activity, and
    # without this a resume started just inside the reaper's window races it.
    #
    # Only when nothing has happened for a while, though. The client reads
    # `last_activity_at` to refuse touching an upload that moved within the last
    # few minutes, and a refused request that recorded itself as activity would
    # refuse the next attempt too, and the one after -- an upload that could
    # never be resumed for as long as someone kept trying. The reaper's window
    # is hours, so an upload that moved minutes ago needs no help from here.
    now = datetime.now(timezone.utc)
    if previous_activity is None or now - previous_activity >= RESUME_TOUCH_INTERVAL:
        version.last_activity_at = now
        db.commit()

    return ResumeUploadResponse(
        state="resumable",
        upload_id=version.upload_id,
        s3_key=s3_key,
        asset_id=version.asset_id,
        version_id=version.id,
        chunk_size_bytes=chunk_size,
        file_size_bytes=media_file.file_size_bytes,
        original_filename=media_file.original_filename,
        mime_type=media_file.mime_type,
        held_part_numbers=held,
        last_activity_at=previous_activity,
        server_time=datetime.now(timezone.utc),
    )


def _parts_from_listing(stored: list[dict], expected_total_bytes: int) -> list[dict]:
    """Turn what the backend holds into a parts list for CompleteMultipartUpload.

    ListParts proves a part exists; it does not prove the set is complete. That
    distinction is the whole point of this function, because completing with a
    gap is not an error on most backends: MinIO, Garage and SeaweedFS all
    assemble the parts they were given and return success, so a client that
    under-reports produces a silently truncated master that transcodes fine and
    shows a green tick. Only Ceph rejects it.

    Validated here, against the size the client declared at initiate:
      - part numbers are exactly 1..N with no holes
      - every part but the last is the same size (also what R2 requires)
      - the sizes add up to the whole file

    Raises ValueError with a message meant for the uploader.
    """
    by_number: dict[int, list[dict]] = {}
    for part in stored:
        by_number.setdefault(part["PartNumber"], []).append(part)

    numbers = sorted(by_number)
    if not numbers:
        raise ValueError("No uploaded parts were found for this upload.")
    if numbers != list(range(1, len(numbers) + 1)):
        missing = sorted(set(range(1, numbers[-1] + 1)) - set(numbers))
        raise ValueError(
            f"Upload is incomplete: {len(missing)} part(s) missing, starting at part {missing[0]}."
        )

    # A part number listed twice means the backend kept both writes of a retried
    # part (SeaweedFS does this). Picking between them needs the ETag to match the
    # bytes we want, which is exactly the thing we cannot verify, so refuse rather
    # than guess: choosing the stale row would assemble the wrong bytes silently.
    duplicated = [n for n in numbers if len(by_number[n]) > 1]
    if duplicated:
        raise ValueError(
            f"Storage reported part {duplicated[0]} more than once; please upload this file again."
        )

    parts = [by_number[n][0] for n in numbers]
    if any(p["Size"] is None for p in parts):
        raise ValueError("Storage did not report part sizes, so the upload cannot be verified.")

    chunk_size = parts[0]["Size"]
    for part in parts[:-1]:
        if part["Size"] != chunk_size:
            raise ValueError(
                f"Part {part['PartNumber']} is {part['Size']} bytes but every part before the "
                f"last must be {chunk_size}; please upload this file again."
            )
    if parts[-1]["Size"] > chunk_size:
        raise ValueError("The final part is larger than the parts before it.")

    total = sum(p["Size"] for p in parts)
    if total != expected_total_bytes:
        raise ValueError(
            f"Uploaded {total} bytes but the file was declared as {expected_total_bytes}."
        )

    return [{"PartNumber": p["PartNumber"], "ETag": p["ETag"]} for p in parts]


@router.post("/complete", response_model=CompleteUploadResponse)
def complete_upload(
    body: CompleteUploadRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Validate DB first
    version = db.query(AssetVersion).filter(
        AssetVersion.id == body.version_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if version.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized for this upload")
    _require_upload_project_live(db, version)

    # Same reasoning as the key below, for the id nothing downstream questions:
    # `_trigger_processing` hands this straight to `process_asset`, which resolves
    # the asset with no cross-check of its own and derives both the output prefix
    # and the SSE channel from whatever it finds. Ownership was proved for the
    # version, never for the asset id the body carried, so a mismatch here is one
    # version's owner writing their transcode into somebody else's project.
    if body.asset_id != version.asset_id:
        raise HTTPException(status_code=400, detail="Asset does not match this version")

    # Match the key against this version rather than taking the request's word for
    # it: ownership was proved for the version, never for whatever key the body
    # carried. Matching on both also keeps working if a version ever holds more
    # than one file, which an image carousel would need.
    media_file = db.query(MediaFile).filter(
        MediaFile.version_id == version.id,
        MediaFile.s3_key_raw == body.s3_key,
    ).first()
    if not media_file:
        raise HTTPException(status_code=404, detail="Upload not found for this version")

    s3_key = media_file.s3_key_raw

    # Only an upload that is still uploading can be *completed*. Without this, a
    # replay of this request against an already-finished version rewinds it to
    # `processing` and queues a second transcode -- and because `/upload/*` is
    # exempt from the global rate limiter, a loop over it would park the whole
    # transcoding queue on re-runs. The upload id is not a credential either: any
    # unrecognised value reads as "already gone", so replaying needs no secret.
    #
    # A retry after a lost response lands here too, though, and it is the more
    # common way to arrive: the first call committed `processing` and then the
    # response never made it back. Answering that with 409 tells a user whose
    # upload worked that it failed -- and the client fires /upload/abort from the
    # catch of every completion failure, so the report is not even inert. Ask
    # storage first: if the assembled object is sitting there at the declared
    # size, this request already succeeded, and saying so costs one HeadObject on
    # a path that is by definition not the hot one.
    #
    # The replay protection is unchanged. Everything expensive -- the status
    # write, and the transcode dispatch -- still only ever runs from `uploading`.
    if version.processing_status != ProcessingStatus.uploading:
        # Only these two mean a completion actually ran. `failed` is a version
        # somebody resolved as broken; answering that with a success because an
        # object happens to sit at the key would paper over the disagreement
        # rather than surface it.
        completed_before = version.processing_status in (
            ProcessingStatus.processing,
            ProcessingStatus.ready,
        )
        # Refuse a mismatched upload id from stored state, without a network call --
        # the same check presign-part already makes. This is a filter, not a
        # discriminator: a replay of a captured request carries the *correct* id, so
        # it only rejects the ones that made an id up. It still means the storage
        # lookup below is reachable in a loop on an endpoint family the global rate
        # limiter exempts, bounded only by the probe client's timeouts.
        # NULL means the row predates upload ids being stored.
        same_upload = version.upload_id is None or version.upload_id == body.upload_id
        assembled = (
            _already_assembled(s3_key, media_file.file_size_bytes, version.id)
            if completed_before and same_upload
            else False
        )
        if assembled:
            # Re-read before answering, and re-apply the carve-out to what comes
            # back. The status was loaded before a network call that can take
            # seconds and the transcode runs in another process, so it can have
            # moved either way since -- and a version that went `failed` during the
            # HeadObject must get the same 409 it would have got a moment earlier,
            # not a 200 with "failed" in the body.
            db.refresh(version)
            if version.processing_status in (
                ProcessingStatus.processing,
                ProcessingStatus.ready,
            ):
                logger.info(
                    "completion retried for upload %s after it already finished; "
                    "reporting %s", version.id, version.processing_status.value,
                )
                # The version's own status, not a hardcoded "processing": one that
                # has since gone `ready` must not read as still transcoding.
                return CompleteUploadResponse(
                    status=version.processing_status.value,
                    asset_id=version.asset_id,
                    version_id=version.id,
                )
        elif assembled is None:
            raise _storage_unreachable()
        raise HTTPException(
            status_code=409,
            detail=f"This upload is already {version.processing_status.value}.",
        )

    def _reconcile_size() -> None:
        """Record what storage actually holds, not what the client declared.

        file_size_bytes is written once at initiate from a number the client
        chose, and until now it was never compared with reality. Both the
        per-file limit and the instance storage cap are enforced against that
        column, and per-project usage is a SUM over it, so a client that
        under-declares makes every one of those answers wrong -- and stays wrong,
        because nothing ever revisits the row.

        A HeadObject after assembly is the portable way to find out: the object
        is there, and ContentLength is the one integrity signal that holds across
        S3-compatible backends (a composite ETag's form is not guaranteed off
        AWS). It does not make the pre-upload guard binding -- the bytes have
        already landed by the time we can ask -- but it stops one wrong number
        from permanently defeating the accounting. Best-effort: the upload
        genuinely succeeded, so a storage hiccup here must not fail it.
        """
        try:
            actual = head_object_size(s3_key)
        except Exception:  # noqa: BLE001 - reconciliation must never fail a good upload
            logger.warning("could not reconcile size for version %s", version.id, exc_info=True)
            return
        if actual is None or actual == media_file.file_size_bytes:
            return
        logger.warning(
            "version %s declared %d bytes but storage holds %d; recording the actual size",
            version.id, media_file.file_size_bytes, actual,
        )
        media_file.file_size_bytes = actual

    def _finish() -> CompleteUploadResponse:
        # Read the ids before the commit: `expire_on_commit` is on, so touching
        # them afterwards costs a fresh SELECT per completion.
        asset_id, version_id = version.asset_id, version.id
        # A file that is not media has nothing to transcode: the object the
        # upload assembled is the whole of the version. It goes straight to
        # `ready` and is never dispatched, so only media reaches the transcoder.
        plain_file = media_file.file_type == FileType.file
        landed = ProcessingStatus.ready if plain_file else ProcessingStatus.processing
        _reconcile_size()
        if plain_file:
            # Measured, and nothing: no job will ever write output for it. Left
            # NULL, the storage overview would count it as unmeasured for good.
            media_file.derived_size_bytes = 0

        # Claim the version rather than assigning to it. The status check above is
        # an unsynchronised read, so two concurrent completions can both pass it:
        # the loser's CompleteMultipartUpload fails NoSuchUpload (completing
        # consumed the id), it finds the object assembled, and it arrives here too.
        # Assigning would let both dispatch, and two transcodes would write the
        # same processed/ prefix at once.
        #
        # UPDATE ... WHERE processing_status = 'uploading' makes exactly one of
        # them win, decided by the row lock rather than by timing. Both callers
        # still get the same successful answer, because for the loser the work
        # genuinely is underway -- it just is not this request that started it.
        claimed = (
            db.query(AssetVersion)
            .filter(
                AssetVersion.id == version_id,
                AssetVersion.processing_status == ProcessingStatus.uploading,
            )
            .update(
                {AssetVersion.processing_status: landed},
                synchronize_session=False,
            )
        )
        db.commit()

        if claimed:
            # The bulk UPDATE does not touch the instance already loaded in this
            # session, so without this the row says `processing` while the object
            # in hand still says `uploading`.
            version.processing_status = landed
            if plain_file:
                # Read here, not in the task: the request's session is closed
                # by the time a background task runs.
                project_id = db.query(Asset.project_id).filter(Asset.id == asset_id).scalar()
                background_tasks.add_task(_announce_file_ready, project_id, asset_id, version_id)
            else:
                # The rows, not the request. The guard above makes these equal, but
                # reading them from the version keeps the dispatch correct on its own
                # rather than by way of a check thirty lines up that a later edit
                # could move.
                background_tasks.add_task(_trigger_processing, asset_id, version_id)
        else:
            # Someone else moved it off `uploading` first. Dispatching again would
            # be the double transcode this guard exists to prevent. A version that
            # ends up claimed but never dispatched is recoverable separately (#270)
            # and must not be papered over by re-dispatching on every retry.
            logger.info(
                "completion for version %s did not claim it; another request is "
                "already processing it",
                version_id,
            )

        return CompleteUploadResponse(
            status=landed.value, asset_id=asset_id, version_id=version_id
        )

    # Read before anything commits: `expire_on_commit` would turn each into a
    # SELECT once _finish has run.
    timed_version_id = version.id
    timed_part_size = version.chunk_size_bytes
    timed_file_size = media_file.file_size_bytes
    started = time.monotonic()
    try:
        stored = list_upload_parts(s3_key, body.upload_id)
    except (ClientError, BotoCoreError) as e:
        # This runs on every genuine completion, not just on a retry, and it had no
        # handling at all: list_upload_parts re-raises everything outside
        # UPLOAD_GONE_CODES, so a SlowDown or a connection blip at the end of a
        # multi-hour transfer escaped as a 500. The client answers any completion
        # failure with /upload/abort, which correctly reports not-assembled --
        # CompleteMultipartUpload never ran -- and commits `failed`, and the reaper
        # then deletes a file that transferred perfectly.
        logger.warning("listing parts for upload %s failed: %s", version.id, e)
        raise HTTPException(
            status_code=503,
            detail="Could not reach storage to complete this upload. Please retry.",
            headers={"Retry-After": "5"},
        ) from e
    except MultipartUploadGone:
        # Completing consumes the upload id, so a client that retries after losing
        # the first response lands here. If the object is sitting there at the right
        # size the work is already done, and saying so is far better than failing:
        # a version left at `uploading` is deleted by the reaper a day later.
        assembled = _already_assembled(s3_key, media_file.file_size_bytes, version.id)
        if assembled:
            logger.warning("upload %s was already complete; treating retry as success", version.id)
            return _finish()
        if assembled is None:
            # "Could not find out" is not "gone". Telling the client to upload the
            # whole file again over a storage hiccup is the worst answer available
            # here, and it is the one this branch used to give.
            raise _storage_unreachable()
        raise HTTPException(
            status_code=409,
            detail="This upload is no longer available. Please upload the file again.",
        )
    except MultipartListingUnsupported:
        logger.warning(
            "storage backend does not support ListParts; completing upload %s from the "
            "client-reported part list, which cannot be verified",
            version.id,
        )
        stored = None

    if stored is None:
        if not body.parts:
            raise HTTPException(status_code=400, detail="No parts were reported for this upload.")
        parts = [p.model_dump() for p in body.parts]
    else:
        try:
            parts = _parts_from_listing(stored, media_file.file_size_bytes)
        except ValueError as e:
            # The user has just spent minutes or hours transferring this. Whatever we
            # tell them, the operator needs enough to correlate a support ticket:
            # rejecting after every byte moved is precisely the shape of failure that
            # made this class of bug so hard to find in the first place.
            logger.warning(
                "rejected completion of upload %s (user %s, key %s): %s "
                "[%d parts listed, %d bytes declared]",
                version.id, current_user.id, s3_key, e, len(stored),
                media_file.file_size_bytes,
            )
            raise HTTPException(status_code=409, detail=str(e)) from e

    listed = time.monotonic()
    try:
        complete_multipart_upload(s3_key, body.upload_id, parts)
    except ClientError as e:
        # Same race as above, one step later: another request completed this upload
        # between our listing and our call.
        if str(e.response.get("Error", {}).get("Code", "")) in UPLOAD_GONE_CODES:
            assembled = _already_assembled(s3_key, media_file.file_size_bytes, version.id)
            if assembled:
                return _finish()
            if assembled is None:
                raise _storage_unreachable() from e
        logger.warning("completing upload %s failed: %s", version.id, e)
        raise
    except BotoCoreError as e:
        # Never reaching the backend is not a ClientError, and this is the longest
        # call in the handler: CompleteMultipartUpload on a multi-gigabyte object can
        # sit for minutes while it assembles. A read timeout here says nothing about
        # whether it worked, so ask the same question the gone-code branch asks
        # rather than letting it escape as a 500 the client answers with an abort.
        if _already_assembled(s3_key, media_file.file_size_bytes, version.id) is True:
            logger.warning(
                "completing upload %s did not answer (%s) but the object is assembled; "
                "treating it as done", version.id, e,
            )
            return _finish()
        logger.warning("completing upload %s failed: %s", version.id, e)
        raise HTTPException(
            status_code=503,
            detail="Could not reach storage to complete this upload. Please retry.",
            headers={"Retry-After": "5"},
        ) from e

    assembled = time.monotonic()
    response = _finish()
    finished = time.monotonic()
    if finished - started >= SLOW_COMPLETION_SECONDS:
        # Where an upload's "95%" went: listing the parts back, the storage
        # backend assembling them, or the size check and the status write.
        logger.warning(
            "completing upload %s took %.1fs (%d parts of %s, %s total): "
            "listing %.1fs, assembling %.1fs, finishing %.1fs",
            timed_version_id, finished - started, len(parts),
            _format_bytes(timed_part_size or CHUNK_SIZE_BYTES), _format_bytes(timed_file_size),
            listed - started, assembled - listed, finished - assembled,
        )
    return response


def _trigger_processing(asset_id: uuid.UUID, version_id: uuid.UUID):
    """Dispatch Celery task to process the uploaded asset."""
    from ..tasks.transcode_tasks import process_asset
    from ..tasks.celery_app import send_task_safe
    send_task_safe(process_asset, str(asset_id), str(version_id))


def _announce_file_ready(project_id, asset_id: uuid.UUID, version_id: uuid.UUID) -> None:
    """Tell the project's open pages that a file that is not media is ready.

    The event a finished transcode sends, because it means the same thing to a
    page: this version can now be shown, so read the listing again. Nothing
    was transcoded, so no webhook goes out. Best effort: the upload already
    succeeded, and a page that misses the event shows the file on its next load.
    """
    try:
        from ..services import event_service
        if project_id is None:
            return
        event_service.publish_sync(str(project_id), "transcode_complete", {
            "asset_id": str(asset_id),
            "version_id": str(version_id),
        })
    except Exception:  # noqa: BLE001 - an announcement must never fail an upload
        logger.warning("could not announce that file version %s is ready", version_id, exc_info=True)


def _may_remove_asset(db: Session, asset_id: uuid.UUID, user: User) -> bool:
    """Whether `user` holds the role that deleting this asset requires."""
    asset = db.query(Asset).filter(Asset.id == asset_id).first()
    if asset is None:
        return False
    try:
        require_project_role(db, asset.project_id, user, ProjectRole.editor)
    except HTTPException:
        return False
    return True


@router.post("/abort", status_code=status.HTTP_204_NO_CONTENT)
def abort_upload(
    body: AbortUploadRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version = db.query(AssetVersion).filter(
        AssetVersion.id == body.version_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if version.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized for this upload")

    # Abort what this version recorded, not what the body names. Ownership was
    # proved for the version only, so a key or upload id taken from the request
    # could point the abort at somebody else's upload. The request's values must
    # match the stored ones, the same checks complete and presign-part make. A
    # NULL upload id predates it being stored and is accepted, as there.
    media_file = db.query(MediaFile).filter(
        MediaFile.version_id == version.id,
        MediaFile.s3_key_raw == body.s3_key,
    ).first()
    if not media_file:
        raise HTTPException(status_code=404, detail="Upload not found for this version")
    if version.upload_id is not None and version.upload_id != body.upload_id:
        raise HTTPException(status_code=403, detail="Not authorized for this upload")
    s3_key = media_file.s3_key_raw
    upload_id = version.upload_id or body.upload_id

    # The status write must happen even if S3 refuses the abort. An upload the
    # reaper already took raises NoSuchUpload here, and letting that propagate
    # leaves the version at `uploading` forever -- indistinguishable in the UI
    # from a stalled transcode, and the exact state this endpoint exists to avoid.
    try:
        abort_multipart_upload(s3_key, upload_id)
    except ClientError as e:
        # Only swallow "there was nothing to abort". Anything else -- a permissions
        # problem, the wrong bucket, a throttle -- means parts are still sitting in
        # storage, and reporting success would hide that from the operator.
        if str(e.response.get("Error", {}).get("Code", "")) not in UPLOAD_GONE_CODES:
            logger.warning("abort of upload %s failed: %s", version.id, e)
            raise
        logger.info("upload %s was already gone when aborted", version.id)
    except BotoCoreError as e:
        # Never reaching the backend is a sibling class of being refused by it, so
        # it gets the same treatment a non-gone ClientError already gets above: the
        # request stops here and the status is left alone, because parts are still
        # sitting in storage and reporting success would hide that. The only change
        # from the unhandled 500 this used to be is a code that says "try again".
        # It does leave the version in the panel's Active tab; the fix for that is
        # a client that retries, not a status written on a guess.
        logger.warning("abort of upload %s could not reach storage: %s", version.id, e)
        raise HTTPException(
            status_code=503,
            detail="Could not reach storage to abort this upload. Please retry.",
            headers={"Retry-After": "5"},
        ) from e

    # A discard is not a failure, and it is answered before anything is inspected.
    # The user asked for this upload to be gone, so whether the object happens to
    # be assembled makes no difference to what should happen to it -- and taking
    # the assembled branch below would publish the upload the button exists to
    # throw away. Only an upload still in progress can be discarded: the flag must
    # not become a way to delete a version that already landed.
    if body.discard:
        # Re-read before trusting that status. `version` was loaded before the
        # abort above, which is a blocking round trip to storage, and a
        # `/upload/complete` committing `processing` in that window is invisible
        # to this transaction under READ COMMITTED. Deciding on the stale value
        # would delete the assembled master of a version whose transcode has just
        # been dispatched. The lock holds a concurrent complete off until this
        # commits; `populate_existing` is what makes the re-read land on the
        # object rather than only in the SELECT. Same shape as
        # `_lock_if_still_purgeable` in the cleanup tasks.
        version = (
            db.query(AssetVersion)
            .filter(AssetVersion.id == body.version_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if version is None:
            raise HTTPException(status_code=404, detail="Version not found")

    if (
        body.discard
        and version.deleted_at is None
        and version.processing_status == ProcessingStatus.uploading
    ):
        from ..tasks.cleanup_tasks import (
            _dispose_version_files, _strip_asset_with_no_versions,
        )
        asset_id = version.asset_id
        last_version = db.query(AssetVersion).filter(
            AssetVersion.asset_id == asset_id,
            AssetVersion.id != version.id,
            AssetVersion.deleted_at.is_(None),
        ).first() is None
        # Removing the asset is authorized the way deleting an asset is
        # everywhere else, by a live role on a live project. `created_by` only
        # says who started the upload, and survives that person being taken off
        # the project; and nothing in a project in the trash is changed, so a
        # restore brings it back as it was.
        #
        # Without that, an upload that is the asset's last version is not
        # disposed of here: the version alone would go, and the asset would be
        # left with none, a card in the grid that cannot be opened, which no
        # sweep ever collects (the reaper strips only the assets of versions it
        # reaps itself). Its multipart upload is already aborted above, so its
        # bytes are gone now; the version stays `uploading` for the reaper, which
        # takes it and the asset together once it has been idle for the window,
        # as it did for every upload before Discard existed.
        if last_version and not _may_remove_asset(db, asset_id, current_user):
            db.commit()
            logger.info(
                "upload %s discarded by user %s; its multipart is aborted and the "
                "version is left to the reaper with asset %s",
                version.id, current_user.id, asset_id,
            )
            return
        _dispose_version_files(db, version)
        db.flush()
        stripped = last_version and _strip_asset_with_no_versions(db, asset_id)
        db.commit()
        logger.info(
            "upload %s discarded by user %s; asset %s %s",
            version.id, current_user.id, asset_id,
            "removed with it" if stripped else "kept",
        )
        return

    # Only an upload still in progress is resolved here. The client fires this from
    # the catch of every completion failure, so a version that already reached
    # `processing` must be left alone.
    if version.processing_status == ProcessingStatus.uploading:
        # Still `uploading` does not prove the upload failed. CompleteMultipartUpload
        # can have succeeded with the process dying before the status was committed,
        # which leaves a finished object and a version that still looks in-flight.
        # Marking that failed leaves a finished file that is never transcoded, since
        # nothing re-queues a failed version -- so ask storage what actually
        # happened before deciding.
        assembled = _already_assembled(s3_key, media_file.file_size_bytes, version.id)
        # Only a confirmed object promotes the version. "Could not find out" is
        # recorded as failed exactly like "not there". `_reap_stale_uploads` asks
        # storage again before it reclaims a `failed` version and keeps one whose
        # object is there, whereas it takes an `uploading` one without asking, so
        # leaving it `uploading` would put the bytes at more risk, not less, and
        # park the row in the panel's Active tab instead of Failed.
        # An assembled object in a deleted project is recorded failed too, as
        # /upload/complete refuses it: nothing in a deleted project is transcoded,
        # and the project's purge removes it.
        if assembled and not asset_project_is_live(db, version.asset_id):
            logger.info(
                "abort called for assembled upload %s in a deleted project; "
                "recording it as failed", version.id,
            )
            assembled = False
        if assembled:
            logger.warning(
                "abort called for upload %s but the object is already complete; "
                "recording it as processing instead of failed", version.id,
            )
            version.processing_status = ProcessingStatus.processing
            db.commit()
            background_tasks.add_task(_trigger_processing, version.asset_id, version.id)
            return
        version.processing_status = ProcessingStatus.failed
        db.commit()
