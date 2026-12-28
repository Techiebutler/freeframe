from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, literal, or_, select
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.user import User
from ..models.asset import Asset, AssetVersion, MediaFile, AssetType, FileType, ProcessingStatus
from ..models.project import Project, ProjectMember, ProjectRole
from ..models.share import AssetShare
from ..models.activity import Mention, Notification, NotificationType
from ..models.comment import Comment, COMMENT_TREE_MAX_DEPTH
from ..schemas.asset import AssetResponse, AssetVersionResponse, AssetVersionChangeResponse, CurrentVersionUpdate, DeletedVersionResponse, AssetUpdate, StreamUrlResponse, MediaFileResponse, DownloadOption
from ..schemas.notification import AssignmentUpdate
from ..schemas.verdict import VerdictSummary
from ..services.permissions import require_project_role, require_project_visible, require_asset_access, can_access_asset_audited
from ..services.s3_service import generate_presigned_get_url, build_download_filename
from ..services.verdicts import verdict_summaries
from ..services.downloads import (
    describe_choices, download_choices, download_filename, may_download_original,
    original_allowed_for_download, pick_or_refuse, ready_versions, version_in_name,
)
from .hls_proxy import create_hls_token
from ..schemas.upload import (
    InitiateUploadRequest, InitiateUploadResponse,
    NON_MEDIA_CONTENT_TYPE, file_type_for, is_media_mime, non_media_mime, normalize_mime,
    version_type_error,
)
from ..services.storage import choose_part_size, get_allow_non_media_uploads, upload_guard_error
from ..services.folder_paths import live_subtree
from ..services.restore_rules import RESTORABLE_STATUSES, version_comes_back
from ..services.versions import UNVIEWABLE_STATUSES, current_version, end_current_version, next_version_number
from ..services.s3_service import create_multipart_upload
from .upload import commit_initiated_upload, storage_initiate_error

router = APIRouter(tags=["assets"])




def _pick_version(
    db: Session, asset_id: uuid.UUID, preferred, follow_pin: bool = True,
) -> AssetVersion | None:
    """The current version matching `preferred`, falling back to the newest overall.

    Current is the version an editor set as current, else the newest (see
    `current_version`). The fallback is what keeps a brand new asset honest:
    with nothing preferable to show it still reports the version that is
    uploading, rather than reporting nothing at all.
    """
    return (
        current_version(db, asset_id, preferred, follow_pin=follow_pin)
        or current_version(db, asset_id, follow_pin=follow_pin)
    )


def _display_version(db: Session, asset_id: uuid.UUID) -> AssetVersion | None:
    """The version to show for an asset in a listing or detail view.

    An interrupted v2 no longer makes an approved, viewable v1 read as failed for
    the whole reaper window. `processing` counts as showable, because "this one is
    being worked on" is true and useful.
    """
    return _pick_version(
        db, asset_id, AssetVersion.processing_status.notin_(UNVIEWABLE_STATUSES)
    )


def _display_version_by_default(db: Session, asset_id: uuid.UUID) -> AssetVersion | None:
    """`_display_version` as it would be with no version set as current."""
    return _pick_version(
        db, asset_id, AssetVersion.processing_status.notin_(UNVIEWABLE_STATUSES),
        follow_pin=False,
    )


def _playable_version(db: Session, asset_id: uuid.UUID) -> AssetVersion | None:
    """The version to serve when a caller asked for the asset without naming one.

    Stricter than `_display_version`: only `ready` can actually be streamed or
    downloaded, so a v2 that is merely processing must not shadow a v1 that plays.
    """
    return _pick_version(
        db, asset_id, AssetVersion.processing_status == ProcessingStatus.ready
    )


def _comment_counts(db: Session, version_ids: list) -> dict:
    """Comments on each version, as its comment panel shows them, by version id.

    The panel lists a version's live top-level comments, public and internal,
    each with its live replies down to COMMENT_TREE_MAX_DEPTH; a reply under a
    deleted comment is not shown and is not counted. One query for all the
    versions, so a grid of assets costs one round trip, not one per card. The
    share grid counts the same way with internal comments left out
    (_latest_version_comment_count in routers/share.py).
    """
    if not version_ids:
        return {}
    tree = select(
        Comment.id.label("id"),
        Comment.version_id.label("version_id"),
        literal(0).label("depth"),
    ).where(
        Comment.version_id.in_(version_ids),
        Comment.parent_id.is_(None),
        Comment.deleted_at.is_(None),
    ).cte(name="panel_comments", recursive=True)
    replies = select(
        Comment.id,
        tree.c.version_id,
        (tree.c.depth + 1),
    ).join(tree, Comment.parent_id == tree.c.id).where(
        Comment.deleted_at.is_(None),
        tree.c.depth < COMMENT_TREE_MAX_DEPTH,
    )
    tree = tree.union_all(replies)
    rows = db.query(tree.c.version_id, func.count(tree.c.id)).group_by(tree.c.version_id).all()
    return {version_id: count for version_id, count in rows}


def _build_asset_response(asset: Asset, db: Session) -> AssetResponse:
    """Build AssetResponse with latest version and its files."""
    latest_version = _display_version(db, asset.id)

    version_response = None
    thumbnail_url = None
    if latest_version:
        files = db.query(MediaFile).filter(MediaFile.version_id == latest_version.id).all()
        version_response = AssetVersionResponse.model_validate(latest_version)
        version_response.files = [MediaFileResponse.model_validate(f) for f in files]
        # Get thumbnail from first file that has one.
        # Audio stores waveform JSON in s3_key_thumbnail — skip it, it's not an image.
        if asset.asset_type != AssetType.audio:
            for f in files:
                if f.thumbnail_key:
                    thumbnail_url = generate_presigned_get_url(f.thumbnail_key)
                    break

    resp = AssetResponse.model_validate(asset)
    resp.latest_version = version_response
    resp.thumbnail_url = thumbnail_url
    if latest_version:
        resp.comment_count = _comment_counts(db, [latest_version.id]).get(latest_version.id, 0)
        resp.verdict_summary = verdict_summaries(db, [latest_version.id])[latest_version.id]
    else:
        resp.verdict_summary = VerdictSummary()
    return resp


def _build_asset_responses_bulk(
    assets: list[Asset], db: Session, uploaded_by: Optional[uuid.UUID] = None,
) -> list[AssetResponse]:
    """Build AssetResponse list with bulk-loaded versions and files (no N+1).

    With `uploaded_by`, each response also carries `uploaded_version`: that
    user's newest live version of the asset, or none when they have none.
    """
    if not assets:
        return []

    asset_ids = [a.id for a in assets]

    # Bulk load the version to display per asset, matching _display_version: the
    # newest viewable one, falling back to the newest overall. Two grouped queries
    # rather than one, still no N+1.
    def _max_version_rows(viewable_only: bool, created_by: Optional[uuid.UUID] = None):
        q = db.query(
            AssetVersion.asset_id,
            func.max(AssetVersion.version_number).label("max_version"),
        ).filter(AssetVersion.asset_id.in_(asset_ids), AssetVersion.deleted_at.is_(None))
        if viewable_only:
            q = q.filter(AssetVersion.processing_status.notin_(UNVIEWABLE_STATUSES))
        if created_by is not None:
            q = q.filter(AssetVersion.created_by == created_by)
        subq = q.group_by(AssetVersion.asset_id).subquery()
        return (
            db.query(AssetVersion)
            .join(
                subq,
                (AssetVersion.asset_id == subq.c.asset_id)
                & (AssetVersion.version_number == subq.c.max_version),
            )
            .all()
        )

    version_by_asset = {v.asset_id: v for v in _max_version_rows(viewable_only=False)}
    # Viewable wins where one exists; the fallback above covers assets with none.
    version_by_asset.update({v.asset_id: v for v in _max_version_rows(viewable_only=True)})
    # And a version set as current wins over both, while it is live and viewable.
    pinned = [a.current_version_id for a in assets if a.current_version_id]
    if pinned:
        version_by_asset.update({v.asset_id: v for v in db.query(AssetVersion).filter(
            AssetVersion.id.in_(pinned),
            AssetVersion.deleted_at.is_(None),
            AssetVersion.processing_status.notin_(UNVIEWABLE_STATUSES),
        ).all()})
    latest_versions = list(version_by_asset.values())
    # Whatever its status: an upload that is still going, or that failed, is
    # still the user's upload.
    uploaded_by_asset = (
        {v.asset_id: v for v in _max_version_rows(viewable_only=False, created_by=uploaded_by)}
        if uploaded_by is not None else {}
    )

    # Bulk load media files for all those versions
    version_ids = [v.id for v in latest_versions]
    file_version_ids = list({*version_ids, *(v.id for v in uploaded_by_asset.values())})
    all_files = db.query(MediaFile).filter(MediaFile.version_id.in_(file_version_ids)).all() if file_version_ids else []
    comment_counts = _comment_counts(db, version_ids)
    # One grouped query for the page: every version asked for is present, zeroed.
    verdicts = verdict_summaries(db, version_ids)
    files_by_version: dict = {}
    for f in all_files:
        files_by_version.setdefault(f.version_id, []).append(f)

    def _version_response(version: AssetVersion) -> AssetVersionResponse:
        response = AssetVersionResponse.model_validate(version)
        response.files = [MediaFileResponse.model_validate(f) for f in files_by_version.get(version.id, [])]
        return response

    result = []
    for asset in assets:
        version = version_by_asset.get(asset.id)
        version_response = None
        thumbnail_url = None
        if version:
            files = files_by_version.get(version.id, [])
            version_response = _version_response(version)
            # Audio stores waveform JSON in s3_key_thumbnail — skip it, it's not an image.
            if asset.asset_type != AssetType.audio:
                for f in files:
                    if f.thumbnail_key:
                        thumbnail_url = generate_presigned_get_url(f.thumbnail_key)
                        break

        asset_resp = AssetResponse.model_validate(asset)
        asset_resp.latest_version = version_response
        asset_resp.thumbnail_url = thumbnail_url
        asset_resp.comment_count = comment_counts.get(version.id, 0) if version else 0
        asset_resp.verdict_summary = verdicts[version.id] if version else VerdictSummary()
        uploaded = uploaded_by_asset.get(asset.id)
        if uploaded is not None:
            asset_resp.uploaded_version = _version_response(uploaded)
        result.append(asset_resp)
    return result


@router.get("/projects/{project_id}/assets", response_model=list[AssetResponse])
def list_assets(
    project_id: uuid.UUID,
    include_failed: bool = Query(False, description="Include assets whose latest version failed processing"),
    folder_id: Optional[str] = Query(None, description="Filter by folder. 'root' for root level, UUID for specific folder."),
    recursive: bool = Query(
        False,
        description=(
            "Also list the assets in every folder below `folder_id`, as the Flatten Folders "
            "view shows them. Folders in the trash, and everything below them, are left out. "
            "With 'root' or no `folder_id`, the whole project."
        ),
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Allow access if user is a project member OR the project is public
    require_project_visible(db, project_id, current_user)

    query = db.query(Asset).filter(
        Asset.project_id == project_id,
        Asset.deleted_at.is_(None),
    )

    if recursive:
        top = None if folder_id in (None, "root") else uuid.UUID(folder_id)
        below = Asset.folder_id.in_(live_subtree(project_id, top))
        query = query.filter(below if top is not None else or_(Asset.folder_id.is_(None), below))
    elif folder_id == "root":
        query = query.filter(Asset.folder_id.is_(None))
    elif folder_id is not None:
        query = query.filter(Asset.folder_id == uuid.UUID(folder_id))

    assets = query.all()

    if not include_failed:
        # Exclude assets where the only version is failed or still uploading
        asset_ids = [a.id for a in assets]
        if asset_ids:
            # Find assets that have at least one non-failed, non-uploading version
            usable = set(
                row[0] for row in db.query(AssetVersion.asset_id).filter(
                    AssetVersion.asset_id.in_(asset_ids),
                    AssetVersion.deleted_at.is_(None),
                    AssetVersion.processing_status.notin_([ProcessingStatus.failed, ProcessingStatus.uploading]),
                ).distinct().all()
            )
            # Also include assets with no versions yet (just created)
            has_any_version = set(
                row[0] for row in db.query(AssetVersion.asset_id).filter(
                    AssetVersion.asset_id.in_(asset_ids),
                    AssetVersion.deleted_at.is_(None),
                ).distinct().all()
            )
            assets = [a for a in assets if a.id in usable or a.id not in has_any_version]

    return _build_asset_responses_bulk(assets, db)


# Declared before `/assets/{asset_id}`: routes match in order, and after it
# "batch" is read as an asset id and refused with a 422.
@router.get("/assets/batch", response_model=list[AssetResponse])
def get_assets_batch(
    ids: list[uuid.UUID] = Query(..., min_length=1, max_length=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """`GET /assets/{id}` for many assets in one request (#524).

    What the uploads panel polls with, so the poll costs one read per tick rather
    than one per row. An asset `GET /assets/{id}` would refuse with a 403 or 404
    is left out of the answer instead of failing the request.

    Audited like the single-asset read it replaces: an instance admin reaching
    an asset in a project it is not a member of writes one `admin_project_access`
    row per request and project.
    """
    assets = db.query(Asset).filter(Asset.id.in_(ids), Asset.deleted_at.is_(None)).all()
    visible = [a for a in assets if can_access_asset_audited(db, a, current_user)]
    return _build_asset_responses_bulk(visible, db)


@router.get("/assets/{asset_id}", response_model=AssetResponse)
def get_asset(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_asset_access(db, asset, current_user)
    return _build_asset_response(asset, db)


@router.patch("/assets/{asset_id}", response_model=AssetResponse)
def update_asset(
    asset_id: uuid.UUID,
    body: AssetUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(asset, field, value)
    db.commit()
    db.refresh(asset)
    return _build_asset_response(asset, db)


@router.delete("/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_asset(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
    asset.deleted_at = datetime.now(timezone.utc)
    db.commit()


def _version_response(db: Session, version: AssetVersion | None) -> AssetVersionResponse | None:
    if version is None:
        return None
    response = AssetVersionResponse.model_validate(version)
    files = db.query(MediaFile).filter(MediaFile.version_id == version.id).all()
    response.files = [MediaFileResponse.model_validate(f) for f in files]
    return response


def _lock_live_asset(db: Session, asset_id: uuid.UUID, current_user: User) -> Asset:
    """The live asset, row-locked, for a change to which of its versions are live.

    The lock serialises two such changes on one asset, so two people deleting its
    last two versions at once cannot both see the other's version as the one that
    stays. Version numbering takes the same row lock.
    """
    asset = db.query(Asset).filter(
        Asset.id == asset_id, Asset.deleted_at.is_(None),
    ).with_for_update().first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
    return asset


@router.delete("/assets/{asset_id}/versions/{version_id}", response_model=AssetVersionChangeResponse)
def delete_asset_version(
    asset_id: uuid.UUID,
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Soft-delete one version (#419); `POST .../restore` brings it back.

    Refused unless another version of the asset is ready: the asset is
    deleted instead, never as a side effect of deleting a version, and its
    only playable cut never goes while the next one is still transcoding.

    Until the retention purge, or an admin's permanent delete from the trash, it
    keeps its media, comments and approvals. The version, comment and approval
    listings leave them out with it, share links included, and so do the
    notifications, the Mentioned list and the routes handed one of them by id.
    The purge then reclaims them as it does for any soft-deleted version. Its
    number stays burned either way (see `next_version_number`).

    Answers with the asset's latest version afterwards, because deleting the
    newest one quietly makes the previous one current, share links set to show
    the latest included. Deleting the version set as current ends that
    setting, and a restore does not bring it back.
    """
    _lock_live_asset(db, asset_id, current_user)
    version = db.query(AssetVersion).filter(
        AssetVersion.id == version_id,
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if version.processing_status == ProcessingStatus.uploading:
        raise HTTPException(
            status_code=409,
            detail="This version is still uploading. Discard the upload instead.",
        )
    # The version that stays has to be a ready one: what this delete must not
    # take is the asset's only playable cut. Not an upload in flight nor a failed
    # version, which the reaper reclaims (a failed one when storage holds no
    # master for it), and with them the asset (`_strip_asset_with_no_versions`).
    # Not a processing one either: until it finishes, share streams answer 404
    # and `/stream` 409, and if it then fails, the asset's only live version is
    # `failed` and leaves the grid while this one's retention clock runs.
    other_statuses = {status for (status,) in db.query(AssetVersion.processing_status).filter(
        AssetVersion.asset_id == asset_id,
        AssetVersion.id != version.id,
        AssetVersion.deleted_at.is_(None),
    ).all()}
    if ProcessingStatus.ready not in other_statuses:
        raise HTTPException(
            status_code=409,
            detail=(
                "No other version of this asset is ready yet. Wait for its transcode to finish, "
                "or delete the asset instead."
                if ProcessingStatus.processing in other_statuses
                else "No other version of this asset is ready. Delete the asset instead."
            ),
        )
    version.deleted_at = datetime.now(timezone.utc)
    end_current_version(db, [asset_id], [version.id])
    db.flush()
    latest = _version_response(db, _display_version(db, asset_id))
    db.commit()
    return AssetVersionChangeResponse(latest_version=latest)


@router.post("/assets/{asset_id}/versions/{version_id}/restore", response_model=AssetVersionChangeResponse)
def restore_asset_version(
    asset_id: uuid.UUID,
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bring back a version deleted on its own, until the retention purge takes it.

    The rule is the trash's (`restore_rules.version_comes_back`): a version that
    ran (processing or ready) comes back, and a failed one only while storage
    still holds its master, since a transcode failure can be someone's only copy
    of the original. A failed one without it is refused with a 409: the reaper
    soft-deletes a failed upload whose master never assembled, so it may be an
    empty row nobody deleted. An upload that was discarded or reclaimed in
    flight has no bytes left to return to, and is not found. A version of an
    asset in the trash comes back with the asset, not here.
    """
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
    version = db.query(AssetVersion).filter(
        AssetVersion.id == version_id,
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.isnot(None),
        AssetVersion.processing_status != ProcessingStatus.uploading,
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Deleted version not found")
    if not version_comes_back(db, version):
        raise HTTPException(
            status_code=409,
            detail="This version failed and its upload is no longer in storage, so it cannot be restored.",
        )
    # Only now, after the check above: it can be a HEAD, and a comment on the
    # asset would wait for storage behind this lock.
    _lock_live_asset(db, asset_id, current_user)
    # Guarded on the row still being in the trash, as restore_asset is: the
    # retention purge may have locked and hard-deleted it since it was read.
    restored = db.query(AssetVersion).filter(
        AssetVersion.id == version_id, AssetVersion.deleted_at.isnot(None),
    ).update({"deleted_at": None}, synchronize_session="fetch")
    if not restored:
        db.rollback()
        raise HTTPException(status_code=404, detail="Deleted version not found")
    db.flush()
    latest = _version_response(db, _display_version(db, asset_id))
    db.commit()
    return AssetVersionChangeResponse(latest_version=latest)


@router.get("/assets/{asset_id}/versions", response_model=list[AssetVersionResponse])
def list_asset_versions(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_asset_access(db, asset, current_user)

    versions = db.query(AssetVersion).filter(
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.is_(None),
    ).order_by(AssetVersion.version_number.desc()).all()

    result = []
    version_ids = [v.id for v in versions]
    all_files = db.query(MediaFile).filter(MediaFile.version_id.in_(version_ids)).all() if version_ids else []
    files_by_version: dict = {}
    for f in all_files:
        files_by_version.setdefault(f.version_id, []).append(f)

    # The version a share link or the player opens with.
    current = current_version(db, asset_id, AssetVersion.processing_status == ProcessingStatus.ready)
    for v in versions:
        vr = AssetVersionResponse.model_validate(v)
        vr.files = [MediaFileResponse.model_validate(f) for f in files_by_version.get(v.id, [])]
        vr.is_current = current is not None and v.id == current.id
        result.append(vr)
    return result


@router.put("/assets/{asset_id}/current-version", response_model=AssetVersionChangeResponse)
def set_current_version(
    asset_id: uuid.UUID,
    body: CurrentVersionUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Set the version that stands for the asset in place of the newest one.

    It then is the version everything else resolves as the latest: the grid's
    thumbnail and comment count, the version the review page opens with,
    share links that show the latest only, downloads and the comment export
    when no version is named. Only a ready version can be set. Setting the
    version that is current by default anyway clears the setting, so at the
    moment it is set a setting always changes something. It need not stay
    that way: deleting the newer versions can make the set version the
    default as well, and the setting then stays, so restoring one of them
    leaves the asset where it was set. It ends when that version is deleted,
    and when a newer version becomes ready.
    """
    asset = _lock_live_asset(db, asset_id, current_user)
    version = db.query(AssetVersion).filter(
        AssetVersion.id == body.version_id,
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if version.processing_status != ProcessingStatus.ready:
        raise HTTPException(
            status_code=409,
            detail="Only a version that is ready can be the current version.",
        )
    default = _display_version_by_default(db, asset_id)
    asset.current_version_id = None if default is not None and default.id == version.id else version.id
    db.flush()
    latest = _version_response(db, _display_version(db, asset_id))
    db.commit()
    return AssetVersionChangeResponse(latest_version=latest)


@router.get("/assets/{asset_id}/deleted-versions", response_model=list[DeletedVersionResponse])
def list_deleted_versions(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The asset's versions deleted on their own that can still be restored, newest first.

    Its own route rather than a flag on `GET .../versions`: that list feeds the
    player, compare and every viewer, and must never carry a deleted version.
    This one answers only the role that may restore (editor and above), and
    lists only what `restore_asset_version` would take back, not yet purged,
    under the same rule (`restore_rules.version_comes_back`): a version that ran
    (processing or ready), and a failed one while storage still holds its
    master, which is one HEAD per failed row. A discarded upload, or a failed
    upload the reaper soft-deleted with nothing stored, never appears.
    """
    from ..tasks.cleanup_tasks import _retention_days

    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    versions = db.query(AssetVersion).filter(
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.isnot(None),
        AssetVersion.processing_status.in_(RESTORABLE_STATUSES),
    ).order_by(AssetVersion.version_number.desc()).all()
    days = _retention_days()
    result = []
    for v in versions:
        if not version_comes_back(db, v):
            continue
        item = DeletedVersionResponse.model_validate(v)
        if days > 0:
            item.restorable_until = v.deleted_at + timedelta(days=days)
        result.append(item)
    return result


def _ready_media_file(
    db: Session, asset_id: uuid.UUID, version_id: Optional[uuid.UUID], current_user: User,
) -> tuple[Asset, MediaFile]:
    """The asset and the media file of the version a stream or download serves."""
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_asset_access(db, asset, current_user)

    # Get the requested version or latest
    if version_id:
        version = db.query(AssetVersion).filter(
            AssetVersion.id == version_id,
            AssetVersion.asset_id == asset_id,
            AssetVersion.deleted_at.is_(None),
        ).first()
    else:
        # With no version asked for, serve the current one that can actually play:
        # the one set as current, else the newest.
        # Picking the highest-numbered version regardless meant an upload in flight,
        # or one that died, made every earlier version unplayable: the newest was
        # selected and then rejected as not ready, with no way to reach v1 short of
        # naming its id. The share-side viewer already resolves it this way.
        version = _playable_version(db, asset_id)

    if not version:
        raise HTTPException(status_code=404, detail="No version found")
    if version.processing_status != ProcessingStatus.ready:
        raise HTTPException(status_code=409, detail="Asset version is not ready yet")

    media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
    if not media_file:
        raise HTTPException(status_code=404, detail="Media file not found")
    return asset, media_file


@router.get("/assets/{asset_id}/stream", response_model=StreamUrlResponse)
def get_stream_url(
    asset_id: uuid.UUID,
    version_id: Optional[uuid.UUID] = Query(default=None),
    download: bool = Query(default=False),
    # Which file a download serves: an id from GET /assets/{id}/downloads.
    # Omitted, a download is the first transcode, as it was before the choice.
    rendition: Optional[str] = Query(default=None, max_length=32),
    # Bulk downloads: the original when the instance allows originals outside a
    # project, else the default. Members included; see original_allowed_for_download.
    prefer_original: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset, media_file = _ready_media_file(db, asset_id, version_id, current_user)

    if not download and asset.asset_type == AssetType.file:
        # There is nothing to play, and the object is never handed out to be
        # opened in a page: its type is the uploader's word. A download is
        # served with an attachment disposition, and is the only way out.
        raise HTTPException(status_code=409, detail="This file has no preview. Download it instead.")

    if download:
        # A download needs one file, and the ladder is segments. With no choice
        # made this is the MP4 remuxed from the top rung: it is what the reviewer
        # watched, where the raw file is the camera master and can be an order of
        # magnitude larger. Versions transcoded before that rung existed (and any
        # whose remux failed) have none, and still get the master.
        choice = pick_or_refuse(
            asset, media_file, rendition,
            allow_original=original_allowed_for_download(
                db, asset, current_user, rendition, prefer_original,
            ),
            prefer_original=prefer_original,
        )
        url = generate_presigned_get_url(
            choice.s3_key,
            download_filename=download_filename(
                asset, media_file, choice,
                version_in_name(ready_versions(db, asset.id), media_file.version_id),
            ),
            # Not left to the stored type: see NON_MEDIA_CONTENT_TYPE.
            response_content_type=(
                NON_MEDIA_CONTENT_TYPE if asset.asset_type == AssetType.file else None
            ),
        )
    elif asset.asset_type == AssetType.video and media_file.s3_key_processed:
        # Route through the HLS proxy so the master playlist, variant
        # playlists, and .ts segments all get served via short-lived
        # presigned URLs — the S3 bucket can stay fully private. (#51)
        token = create_hls_token(media_file.s3_key_processed)
        url = f"/stream/hls/master.m3u8?token={token}"
    else:
        url = generate_presigned_get_url(media_file.s3_key_processed or media_file.s3_key_raw)

    return StreamUrlResponse(url=url, asset_type=asset.asset_type)


@router.get("/assets/{asset_id}/downloads", response_model=list[DownloadOption])
def list_download_options(
    asset_id: uuid.UUID,
    version_id: Optional[uuid.UUID] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The files a version can be downloaded as: the original, then each transcode."""
    asset, media_file = _ready_media_file(db, asset_id, version_id, current_user)
    choices = download_choices(
        asset.asset_type, media_file,
        allow_original=may_download_original(db, asset, current_user),
    )
    describe_choices(asset.asset_type, media_file, choices)
    return [
        DownloadOption(id=c.id, label=c.label, format=c.format, size_bytes=c.size_bytes)
        for c in choices
    ]


@router.post("/assets/{asset_id}/versions", response_model=InitiateUploadResponse)
def initiate_new_version(
    asset_id: uuid.UUID,
    body: InitiateUploadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Initiate upload of a new version for an existing asset."""
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    # See initiate_upload: a type that is not media is accepted only where the
    # instance allows it, and only as a version of an asset that is not media.
    declared = normalize_mime(body.mime_type)
    media = is_media_mime(declared)
    if not media and not get_allow_non_media_uploads(db):
        raise HTTPException(status_code=400, detail="Unsupported file type")
    type_error = version_type_error(asset.asset_type, declared)
    if type_error:
        raise HTTPException(status_code=400, detail=type_error)
    mime_type = declared if media else non_media_mime(declared)
    guard_error = upload_guard_error(db, body.file_size_bytes)
    if guard_error:
        raise HTTPException(status_code=400, detail=guard_error)
    part_size, part_error = choose_part_size(db, body.file_size_bytes)
    if part_error:
        raise HTTPException(status_code=400, detail=part_error)

    next_version = next_version_number(db, asset_id)

    version = AssetVersion(
        asset_id=asset_id,
        version_number=next_version,
        processing_status=ProcessingStatus.uploading,
        created_by=current_user.id,
    )
    db.add(version)
    db.flush()

    ext = os.path.splitext(body.original_filename)[1].lower()
    s3_key = f"raw/{asset.project_id}/{asset_id}/{version.id}/original{ext}"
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
    # See initiate_upload: the part size belongs to the upload, not to the build
    # of the client that happens to be pushing it.
    version.chunk_size_bytes = part_size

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
        asset_id=asset_id,
        version_id=version.id,
        chunk_size_bytes=part_size,
    )


@router.patch("/assets/{asset_id}/assignment", response_model=AssetResponse)
def update_assignment(
    asset_id: uuid.UUID,
    body: AssignmentUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    if "assignee_id" in body.model_fields_set:
        asset.assignee_id = body.assignee_id
    if "due_date" in body.model_fields_set:
        asset.due_date = body.due_date

    if "assignee_id" in body.model_fields_set and body.assignee_id is not None:
        notification = Notification(
            user_id=body.assignee_id,
            type=NotificationType.assignment,
            asset_id=asset.id,
        )
        db.add(notification)

    db.commit()
    db.refresh(asset)
    return _build_asset_response(asset, db)


@router.get("/assets/{asset_id}/assignment")
def get_assignment(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    require_project_role(db, asset.project_id, current_user, ProjectRole.viewer)
    return {
        "assignee_id": str(asset.assignee_id) if asset.assignee_id else None,
        "due_date": asset.due_date.isoformat() if asset.due_date else None,
    }
