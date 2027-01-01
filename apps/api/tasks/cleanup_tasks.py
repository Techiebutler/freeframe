import logging
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta

from botocore.exceptions import ClientError
from sqlalchemy import text, func, or_
from sqlalchemy.orm import Session

from .celery_app import celery_app
from ..database import SessionLocal
from ..config import settings
from ..models.asset import (
    Asset, AssetVersion, MediaFile, CarouselItem, ProcessingStatus,
)
from ..models.comment import Comment, Annotation, CommentAttachment, CommentReaction
from ..models.approval import Approval
from ..models.share import ShareLink, ShareLinkItem, ShareLinkActivity, AssetShare
from ..models.project import Project, ProjectMember
from ..models.folder import Folder
from ..models.metadata import MetadataField, AssetMetadata, Collection, CollectionShare
from ..models.branding import ProjectBranding, WatermarkSettings
from ..models.instance_branding import InstanceBranding
from ..models.user import User
from ..models.activity import Mention, ActivityLog, Notification
from ..services.owned_keys import is_project_logo_key
from ..services.asset_locks import lock_assets
from ..services.transcode_heartbeat import forget, is_dead
from ..services.versions import newer_version_ready
from ..services.s3_service import (
    list_stale_multipart_uploads, abort_multipart_upload, delete_object, delete_prefix, list_keys,
    head_object_size, UPLOAD_GONE_CODES,
)

log = logging.getLogger("celery.cleanup")

_MAX_RETENTION_DAYS = 36500  # 100 years; guards timedelta OverflowError on absurd misconfig (e.g. seconds mistaken for days)
_PURGE_ADVISORY_LOCK_KEY = 5477651  # identifies the retention GC purge (pg advisory lock space)


def _retention_days() -> int:
    """Effective retention window in days, clamped to a sane max so a misconfigured huge value can't
    raise OverflowError and silently kill the GC. `<= 0` (disabled) is handled by callers and passes through."""
    days = settings.soft_delete_retention_days
    if days > _MAX_RETENTION_DAYS:
        log.warning("cleanup: soft_delete_retention_days=%s exceeds max %s; clamping", days, _MAX_RETENTION_DAYS)
        return _MAX_RETENTION_DAYS
    return days


def _safe(fn, *args) -> bool:
    """Run a best-effort S3 op; log and swallow any error so the sweep never aborts.

    Returns whether it actually ran. Swallowing is still the right behaviour -- one
    unreachable key must not abort a sweep -- but a caller that reports how much it
    reclaimed has to be able to tell a success from a logged failure, or it reports
    storage as freed that is still being paid for.
    """
    try:
        fn(*args)
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup
        log.warning("reaper: %s%r failed: %s", fn.__name__, args, exc)
        return False


@dataclass
class PurgeCounts:
    """Accumulates what a purge run reclaimed. `retention_days` is filled by `_run_cleanup`.

    `s3_deletes` counts object/prefix deletes that **succeeded**, excluding multipart
    aborts, and `s3_failures` counts reclaim operations that failed, including aborts. These are the ones
    that were logged and swallowed. It used to count attempts, so a store that was down had
    the rows go, the objects stay, and the figures report the bytes as reclaimed.

    With `deferred` set to a list the cascade collects its object-store work instead of doing
    it, so a caller can commit the rows first and reclaim afterwards; `run_deferred` then does
    it and counts the outcome. `None` (the nightly collector) reclaims inline as before.
    """
    retention_days: int = 0
    projects: int = 0
    folders: int = 0
    assets: int = 0
    versions: int = 0
    media_files: int = 0
    comments: int = 0
    share_links: int = 0
    share_links_expired: int = 0
    s3_deletes: int = 0
    s3_failures: int = 0
    deferred: list | None = None


def _abort_open_upload(key: str, upload_id: str) -> None:
    """A completed or already reaped multipart has nothing left to abort."""
    try:
        abort_multipart_upload(key, upload_id)
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code", "")) not in UPLOAD_GONE_CODES:
            raise


def _run_reclaim(counts: PurgeCounts, op: str, args: tuple) -> None:
    """Do one object-store reclaim now and count whether it worked.

    The function is looked up here rather than held in a table, so a test that
    replaces this module's `delete_object` replaces what runs.
    """
    fn = {
        "object": delete_object,
        "prefix": delete_prefix,
        "abort": _abort_open_upload,
    }[op]
    if _safe(fn, *args):
        if op != "abort":
            counts.s3_deletes += 1
    else:
        counts.s3_failures += 1


def _reclaim(counts: PurgeCounts, op: str, *args) -> None:
    """Reclaim one object, prefix or open upload, or collect it for after the commit."""
    if counts.deferred is not None:
        counts.deferred.append((op, args))
        return
    _run_reclaim(counts, op, args)


def run_deferred(counts: PurgeCounts) -> None:
    """Reclaim what a deferred cascade collected, after its rows are committed.

    Called by the caller that asked for the deferral, once the deletes are safe.
    Ordering it this way leaks objects if the process dies in between, where the
    other order left rows that `/admin/trash/restore` would bring back with
    their media already gone.
    """
    pending, counts.deferred = counts.deferred or [], []
    for op, args in pending:
        _run_reclaim(counts, op, args)


def _purge_comment(db, comment_id, counts: PurgeCounts) -> None:
    """Hard-delete a comment and its whole subtree (replies, annotations, attachments (+S3),
    reactions, mentions, comment-scoped notifications). Mutates db; does NOT commit.

    The subtree is walked level by level, not by recursion: nothing limits how deep
    a chain of replies goes, and one past Python's recursion limit failed the purge
    of everything else with it."""
    level = [i for (i,) in db.query(Comment.id).filter(Comment.id == comment_id)]
    subtree = {}  # a dict for its order: every comment after the one it answers
    while level:
        subtree.update(dict.fromkeys(level))
        replies = db.query(Comment.id).filter(Comment.parent_id.in_(level))
        level = [i for (i,) in replies if i not in subtree]
    for cid in reversed(subtree):
        for att in db.query(CommentAttachment).filter(CommentAttachment.comment_id == cid).all():
            _reclaim(counts, "object", att.s3_key)
        db.query(CommentAttachment).filter(CommentAttachment.comment_id == cid).delete(synchronize_session=False)
        db.query(Annotation).filter(Annotation.comment_id == cid).delete(synchronize_session=False)
        db.query(CommentReaction).filter(CommentReaction.comment_id == cid).delete(synchronize_session=False)
        db.query(Mention).filter(Mention.comment_id == cid).delete(synchronize_session=False)
        db.query(Notification).filter(Notification.comment_id == cid).delete(synchronize_session=False)
        db.query(Comment).filter(Comment.id == cid).delete(synchronize_session=False)
        counts.comments += 1
    db.flush()


def _reclaim_media_s3(mf, counts: PurgeCounts) -> None:
    """Best-effort delete of a MediaFile's S3 objects. processed is a prefix (HLS or single key).

    Deletes by key, with no check that another live row points at the same
    object, and that is safe only because of an invariant this app holds today:
    every media file gets its own keys, derived from its own version id, at
    upload and at transcode. Nothing copies, duplicates or re-parents a
    `media_files` row onto an existing key.

    **If that ever changes** -- a duplicate-asset feature, a cheap "copy to
    another project", an import that reuses an existing object -- this function
    becomes a way to delete somebody else's media. A reference check belongs
    here then, and it is not a one-liner: the equality cases (`s3_key_raw`,
    `s3_key_download`, `s3_key_thumbnail`) are easy, but `s3_key_processed` is a
    *prefix* delete, and a prefix cannot be cleared by asking whether another
    row holds the same string. It has to ask whether any live row's keys fall
    under it.
    """
    _reclaim(counts, "object", mf.s3_key_raw)
    if mf.s3_key_processed:
        _reclaim(counts, "prefix", mf.s3_key_processed)
    if mf.s3_key_download:
        # Written under the processed prefix, so the sweep above reclaims it in
        # practice. Named anyway: the download rung is a whole rendition, and
        # its reclamation must not rest on the two keys happening to be related.
        _reclaim(counts, "object", mf.s3_key_download)
    if mf.s3_key_thumbnail:
        _reclaim(counts, "object", mf.s3_key_thumbnail)
    if mf.s3_key_thumbnail_custom:
        # A chosen thumbnail (#703), written under the processed prefix like
        # the download rung, and named for the same reason.
        _reclaim(counts, "object", mf.s3_key_thumbnail_custom)


def _purge_version(db, version_id, counts: PurgeCounts) -> None:
    """Hard-delete a version's media (+S3), carousel items, comments and approvals, then the row."""
    v = db.query(AssetVersion).filter(AssetVersion.id == version_id).first()
    if v is None:
        return
    # carousel items reference media_file_id + version_id — remove before media files
    db.query(CarouselItem).filter(CarouselItem.version_id == version_id).delete(synchronize_session=False)
    media = db.query(MediaFile).filter(MediaFile.version_id == version_id).all()
    for mf in media:
        # An upload still open leaks its parts if only the keys go: the parts are
        # not reachable by key and no listing finds them on every backend. Same
        # call `_dispose_version_files` makes when a user discards an upload.
        if v.upload_id and v.processing_status == ProcessingStatus.uploading:
            _reclaim(counts, "abort", mf.s3_key_raw, v.upload_id)
        _reclaim_media_s3(mf, counts)
    counts.media_files += len(media)
    db.query(MediaFile).filter(MediaFile.version_id == version_id).delete(synchronize_session=False)
    # comments on this version (recurse each; every comment has a version_id, NOT NULL)
    for c in db.query(Comment).filter(Comment.version_id == version_id).all():
        _purge_comment(db, c.id, counts)
    db.query(Approval).filter(Approval.version_id == version_id).delete(synchronize_session=False)
    db.query(AssetVersion).filter(AssetVersion.id == version_id).delete(synchronize_session=False)
    counts.versions += 1
    db.flush()


def _purge_share_link(db, share_link_id, counts: PurgeCounts) -> None:
    """Hard-delete a share link and its items, activity, and watermark override."""
    link = db.query(ShareLink).filter(ShareLink.id == share_link_id).first()
    if link is None:
        return
    db.query(ShareLinkItem).filter(ShareLinkItem.share_link_id == share_link_id).delete(synchronize_session=False)
    db.query(ShareLinkActivity).filter(ShareLinkActivity.share_link_id == share_link_id).delete(synchronize_session=False)
    db.query(WatermarkSettings).filter(WatermarkSettings.share_link_id == share_link_id).delete(synchronize_session=False)
    # A verdict given through the link outlives it: unlink it and keep the row. The FK is
    # ON DELETE SET NULL as well, so this is belt and braces: the unlink does not depend
    # on the constraint being there. (It does not touch the session's identity map, since
    # `synchronize_session=False`.) `via_link_title` already holds the name.
    db.query(Approval).filter(Approval.share_link_id == share_link_id).update(
        {Approval.share_link_id: None}, synchronize_session=False,
    )
    db.query(ShareLink).filter(ShareLink.id == share_link_id).delete(synchronize_session=False)
    counts.share_links += 1
    db.flush()


# The audit actions that outlive what they audit. A purge takes a row's own
# history with it, which is right for "uploaded", "commented" or "approved":
# nothing is left to read it against. It is wrong for the admin audit, whose
# whole job is to say that somebody reached or destroyed something, and a read
# followed by a trash and a purge would otherwise leave no record of the read.
#
# Those rows stay. The foreign key is cleared, because the row it names is
# gone, and the id moves into `payload` as `purged_project_id` or
# `purged_asset_id`, so the audit still says what it was about.
# `activity_logs.project_id` and `.asset_id` are both nullable.
_AUDIT_ACTIONS_KEPT = (
    "admin_project_access",  # services/permissions.py
    "admin_bulk_delete",     # services/admin_panel.py
    "admin_restore",
    "admin_trash_purge",
)


def _purge_activity_logs(db, column, value) -> None:
    """Delete a purged row's activity log, keeping and detaching the admin audit.

    `column` is `ActivityLog.project_id` or `ActivityLog.asset_id`. Flushes, so
    the detached rows no longer name the row the caller deletes next.
    """
    db.query(ActivityLog).filter(
        column == value,
        ActivityLog.action.notin_(_AUDIT_ACTIONS_KEPT),
    ).delete(synchronize_session=False)
    for row in db.query(ActivityLog).filter(column == value).all():
        payload = dict(row.payload or {})
        payload[f"purged_{column.key}"] = str(value)
        row.payload = payload
        setattr(row, column.key, None)
    db.flush()


def _purge_asset(db, asset_id, counts: PurgeCounts) -> None:
    """Hard-delete an asset and everything hanging off it."""
    a = db.query(Asset).filter(Asset.id == asset_id).first()
    if a is None:
        return
    for v in db.query(AssetVersion).filter(AssetVersion.asset_id == asset_id).all():
        _purge_version(db, v.id, counts)
    # defensive: comments not removed via a version (all comments have a version_id, so usually none)
    for c in db.query(Comment).filter(Comment.asset_id == asset_id).all():
        _purge_comment(db, c.id, counts)
    # defensive: Approval.version_id is NOT NULL, so _purge_version already removed these
    db.query(Approval).filter(Approval.asset_id == asset_id).delete(synchronize_session=False)
    db.query(AssetMetadata).filter(AssetMetadata.asset_id == asset_id).delete(synchronize_session=False)
    for link in db.query(ShareLink).filter(ShareLink.asset_id == asset_id).all():
        _purge_share_link(db, link.id, counts)
    # share-link items in OTHER (multi-asset) links that reference this asset
    db.query(ShareLinkItem).filter(ShareLinkItem.asset_id == asset_id).delete(synchronize_session=False)
    db.query(AssetShare).filter(AssetShare.asset_id == asset_id).delete(synchronize_session=False)
    _purge_activity_logs(db, ActivityLog.asset_id, asset_id)
    db.query(Notification).filter(Notification.asset_id == asset_id).delete(synchronize_session=False)
    db.query(Asset).filter(Asset.id == asset_id).delete(synchronize_session=False)
    counts.assets += 1
    db.flush()


def _purge_folder(db, folder_id, counts: PurgeCounts) -> None:
    """Hard-delete a folder, its nested folders, its assets, and folder-scoped shares."""
    f = db.query(Folder).filter(Folder.id == folder_id).first()
    if f is None:
        return
    child_ids = [c.id for c in db.query(Folder.id).filter(Folder.parent_id == folder_id).all()]
    for cid in child_ids:
        # re-check under lock: skip a child folder reparented out (e.g. restored to root) since the scan
        if db.query(Folder).filter(Folder.id == cid, Folder.parent_id == folder_id).with_for_update().first() is None:
            continue
        _purge_folder(db, cid, counts)
    # In id order, as every door that takes several assets (`services/asset_locks`).
    asset_ids = [a.id for a in db.query(Asset.id).filter(Asset.folder_id == folder_id).order_by(Asset.id).all()]
    for aid in asset_ids:
        # re-check under lock: skip an asset reparented out (restored to root) since the scan
        if db.query(Asset).filter(Asset.id == aid, Asset.folder_id == folder_id).with_for_update().first() is None:
            continue
        _purge_asset(db, aid, counts)
    for link in db.query(ShareLink).filter(ShareLink.folder_id == folder_id).all():
        _purge_share_link(db, link.id, counts)
    db.query(ShareLinkItem).filter(ShareLinkItem.folder_id == folder_id).delete(synchronize_session=False)
    db.query(AssetShare).filter(AssetShare.folder_id == folder_id).delete(synchronize_session=False)
    db.query(Folder).filter(Folder.id == folder_id).delete(synchronize_session=False)
    counts.folders += 1
    db.flush()


def _purge_project(db, project_id, counts: PurgeCounts) -> None:
    """Hard-delete a project and its entire contents."""
    p = db.query(Project).filter(Project.id == project_id).first()
    if p is None:
        return
    # assets first (covers foldered + loose); folder loops below are then empty.
    # In id order, as every door that takes several assets (`services/asset_locks`).
    for a in db.query(Asset).filter(Asset.project_id == project_id).order_by(Asset.id).all():
        _purge_asset(db, a.id, counts)
    for f in db.query(Folder).filter(Folder.project_id == project_id, Folder.parent_id.is_(None)).all():
        _purge_folder(db, f.id, counts)
    # catch orphaned folders (folders.parent_id has no same-project constraint) not reachable from the project's root folders
    for f in db.query(Folder).filter(Folder.project_id == project_id).all():
        _purge_folder(db, f.id, counts)
    for link in db.query(ShareLink).filter(ShareLink.project_id == project_id).all():
        _purge_share_link(db, link.id, counts)
    field_ids = [mf.id for mf in db.query(MetadataField).filter(MetadataField.project_id == project_id).all()]
    if field_ids:
        db.query(AssetMetadata).filter(AssetMetadata.field_id.in_(field_ids)).delete(synchronize_session=False)
    db.query(MetadataField).filter(MetadataField.project_id == project_id).delete(synchronize_session=False)
    coll_ids = [c.id for c in db.query(Collection).filter(Collection.project_id == project_id).all()]
    if coll_ids:
        db.query(CollectionShare).filter(CollectionShare.collection_id.in_(coll_ids)).delete(synchronize_session=False)
    db.query(Collection).filter(Collection.project_id == project_id).delete(synchronize_session=False)
    branding = db.query(ProjectBranding).filter(ProjectBranding.project_id == project_id).first()
    if branding is not None:
        # Only a logo this project's upload step issued. A row written before
        # that was checked can name any object in the bucket, another project's
        # media included, and purging this project must not take it with it.
        if is_project_logo_key(project_id, branding.logo_s3_key):
            _reclaim(counts, "object", branding.logo_s3_key)
        db.query(ProjectBranding).filter(ProjectBranding.project_id == project_id).delete(synchronize_session=False)
    db.query(WatermarkSettings).filter(WatermarkSettings.project_id == project_id).delete(synchronize_session=False)
    db.query(ProjectMember).filter(ProjectMember.project_id == project_id).delete(synchronize_session=False)
    _purge_activity_logs(db, ActivityLog.project_id, project_id)
    if p.poster_s3_key:
        _reclaim(counts, "object", p.poster_s3_key)
    db.query(Project).filter(Project.id == project_id).delete(synchronize_session=False)
    counts.projects += 1
    db.flush()


def _strip_asset_with_no_versions(db: Session, asset_id) -> bool:
    """Soft-delete an asset whose last live version has just gone.

    Left alone it reappears in the project grid, because `list_assets`
    deliberately shows assets with no versions yet (a just-created one) and a
    stripped asset is indistinguishable from that -- so a discarded or reclaimed
    upload comes back as a card that cannot be opened, streamed or re-versioned.
    Mutates `db` without committing. Returns whether the asset was removed.
    """
    asset = db.query(Asset).filter(
        Asset.id == asset_id, Asset.deleted_at.is_(None)
    ).first()
    if asset is None:
        return False
    still_live = db.query(AssetVersion).filter(
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if still_live is not None:
        return False
    asset.deleted_at = datetime.now(timezone.utc)
    return True


def _dispose_version_files(db: Session, v: AssetVersion) -> None:
    """Throw one upload's bytes away and soft-delete the version row.

    Shared with `POST /upload/abort` when a user discards an upload: the two
    have to agree, or discarding by hand and being reclaimed a day later leave
    the asset in different states. Mutates `db` without committing.
    """
    # Abort this version's own multipart upload, if it has one still open.
    #
    # Driven off our own row rather than off a bucket listing. A listing pass
    # was wrong twice over: it aborted uploads that were still transferring,
    # because it aged them by when the multipart was initiated rather than by
    # whether anything was still happening; and on MinIO, then the default backend,
    # it found nothing at all after a restart, because ListMultipartUploads
    # there is served from a node-local in-memory cache -- measured 3 open
    # uploads before a restart and 0 after, with the parts still present.
    # AbortMultipartUpload on a known (key, upload id) works on every backend
    # regardless of what its listing does.
    for mf in db.query(MediaFile).filter(MediaFile.version_id == v.id).all():
        if v.upload_id:
            _safe(abort_multipart_upload, mf.s3_key_raw, v.upload_id)
        _safe(delete_object, mf.s3_key_raw)
        if mf.s3_key_processed:
            _safe(delete_prefix, mf.s3_key_processed)
        if mf.s3_key_download:
            _safe(delete_object, mf.s3_key_download)
        if mf.s3_key_thumbnail:
            _safe(delete_object, mf.s3_key_thumbnail)
        if mf.s3_key_thumbnail_custom:
            _safe(delete_object, mf.s3_key_thumbnail_custom)
    v.deleted_at = datetime.now(timezone.utc)


def _holds_a_master(db: Session, v: AssetVersion) -> bool:
    """Whether storage may still hold a `failed` version's uploaded master.

    `failed` means two things. /upload/abort writes it for an upload that never
    assembled an object, which is the reaper's to reclaim. The transcoder writes it
    for a master that uploaded completely and then failed to transcode on every
    attempt, and that master is the user's only copy of the original: nothing
    re-queues a failed version, so deleting it leaves nothing for a later fix to run
    against. The status cannot tell the two apart; storage can.

    Only a confirmed absence lets the reaper go ahead. Any object at the key is one
    CompleteMultipartUpload assembled, whatever size was declared for it, and a
    lookup that fails is not evidence that nothing is there.
    """
    for mf in db.query(MediaFile).filter(MediaFile.version_id == v.id).all():
        try:
            if head_object_size(mf.s3_key_raw) is not None:
                return True
        except Exception:  # noqa: BLE001 - an unanswered lookup must keep the master
            log.warning("reaper: could not check the master of failed version %s; keeping it",
                        v.id, exc_info=True)
            return True
    return False


def _reap_stale_uploads(db) -> int:
    """Reclaim upload orphans. Mutates `db` (soft-deletes versions) but does NOT commit —
    the caller owns the transaction. Returns the number of versions soft-deleted."""
    hours = settings.stale_upload_timeout_hours
    if hours <= 0:
        # 0 (or negative) DISABLES the reaper — matching the 0 = unlimited/disabled convention
        # of MAX_UPLOAD_BYTES / storage_limit_bytes. Without this guard, cutoff would be `now()`
        # and the sweep would destroy every in-progress upload on the next run.
        log.warning("reaper: disabled (stale_upload_timeout_hours=%s)", hours)
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    # 1. Reclaim stuck `uploading` / `failed` versions past the cutoff.
    # Age by last activity, falling back to creation for rows that predate it being
    # recorded. A large upload on a slow line can legitimately outlive the window
    # -- 90 GB at 8 Mbit/s takes longer than a day -- and reclaiming it by start
    # time destroys an upload that is still making progress.
    candidates = db.query(AssetVersion).filter(
        AssetVersion.processing_status.in_([ProcessingStatus.uploading, ProcessingStatus.failed]),
        AssetVersion.deleted_at.is_(None),
        func.coalesce(AssetVersion.last_activity_at, AssetVersion.created_at) < cutoff,
    ).all()
    # A `failed` version whose master is still in storage is kept: it stays until
    # someone deletes it, and then goes through the soft-delete retention like
    # anything else.
    versions = [
        v for v in candidates
        if v.processing_status != ProcessingStatus.failed or not _holds_a_master(db, v)
    ]
    for v in versions:
        _dispose_version_files(db, v)
    db.flush()

    # An asset whose last live version has just been reclaimed is not a usable
    # asset. Left alone it reappears in the project grid, because list_assets
    # deliberately shows assets with no versions yet (a just-created one), and a
    # stripped asset is indistinguishable from that -- so a failed upload comes
    # back a day later as a card that cannot be opened, streamed or re-versioned.
    stripped = sum(
        1 for asset_id in {v.asset_id for v in versions}
        if _strip_asset_with_no_versions(db, asset_id)
    )

    # 3. Best-effort second pass for multipart uploads that no row owns at all.
    #
    # Both initiate handlers call CreateMultipartUpload before committing the rows
    # that describe it, so a commit that fails leaves an upload nothing references
    # and nothing above can find. They abort it when that happens
    # (`commit_initiated_upload`), but only best-effort, and a process that dies
    # between the two calls never gets that far. Those are the only uploads this
    # listing is still needed for, and restricting it to keys with no MediaFile is
    # what keeps it from aborting something the database says is alive -- which is
    # exactly what it used to do.
    #
    # Best-effort by design: on MinIO this listing is a node-local in-memory cache
    # and returns nothing after a restart. That is survivable here because MinIO
    # expires its own incomplete uploads after ~24h, and because anything with a
    # row was already handled above.
    orphans = 0
    try:
        for key, upload_id in list_stale_multipart_uploads(cutoff):
            owned = db.query(MediaFile).filter(MediaFile.s3_key_raw == key).first()
            if owned is not None:
                continue
            _safe(abort_multipart_upload, key, upload_id)
            orphans += 1
    except Exception as exc:  # noqa: BLE001 - a listing this backend cannot do is not fatal
        log.warning("reaper: could not list in-progress uploads: %s", exc)

    # Each reclaimed version had its S3 objects deleted: WARNING when anything was
    # reclaimed, so it survives a quiet worker log level, as the GC result does.
    log.log(
        logging.WARNING if (versions or orphans) else logging.INFO,
        "reaper: soft-deleted %d stale version(s), %d asset(s) left with none, "
        "%d unreferenced upload(s) aborted, %d failed version(s) kept for their master",
        len(versions), stripped, orphans, len(candidates) - len(versions),
    )
    return len(versions)


def _expire_share_links(db, counts: PurgeCounts) -> None:
    """Soft-delete share links that expired BEYOND the retention window. Recently-expired links are
    left alone so owners can still re-enable them (expiry is already 410-enforced at read time);
    once aged past the window they flow into the normal purge. Mutates db; does NOT commit."""
    days = _retention_days()
    if days <= 0:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    links = db.query(ShareLink).filter(
        ShareLink.deleted_at.is_(None),
        ShareLink.expires_at.isnot(None),
        ShareLink.expires_at < cutoff,
    ).all()
    now = datetime.now(timezone.utc)
    for link in links:
        link.deleted_at = now
        counts.share_links_expired += 1
    if links:
        log.info("cleanup: soft-deleted %d long-expired share link(s)", len(links))


def _lock_if_still_purgeable(db, model, obj_id, cutoff):
    """Re-fetch a root row under SELECT ... FOR UPDATE, re-checking it is still soft-deleted and
    aged past the cutoff. Returns the locked row, or None if it was restored (deleted_at cleared),
    is no longer aged, or is already gone — in which case the caller must skip it. This closes the
    purge-vs-restore TOCTOU: a restore that commits before this runs is filtered out; a restore
    in-flight blocks on the lock and is then seen as deleted_at IS NULL; a restore after this locks
    the row blocks until the purge deletes+commits, and its guarded UPDATE then matches no row, so
    it answers 404."""
    return db.query(model).filter(
        model.id == obj_id,
        model.deleted_at.isnot(None),
        model.deleted_at < cutoff,
    ).with_for_update().first()


def _purge_soft_deleted(db, counts: PurgeCounts) -> None:
    """Hard-delete every root soft-deleted longer than the retention window, cascading its subtree.
    Roots are processed top-down so a parent removes its children before a later pass queries them;
    each pass re-queries the DB, and every helper guards against a row already removed. Each root is
    re-checked+locked (`_lock_if_still_purgeable`) right before cascading, so a restore that races
    the scan can never be purged (see #107)."""
    days = _retention_days()
    if days <= 0:
        # 0/negative DISABLES the purge — guard BEFORE computing a cutoff so a misconfigured 0
        # can never make cutoff == now() and hard-delete every soft-deleted row.
        # (The task reports "disabled" from `_run_cleanup`, which stops before this.)
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    for model, purge in (
        (Project, _purge_project),
        (Folder, _purge_folder),
        (Asset, _purge_asset),
        (AssetVersion, _purge_version),
        (Comment, _purge_comment),
        (ShareLink, _purge_share_link),
    ):
        # In id order, as every door that takes several assets (`services/asset_locks`).
        ids = [r.id for r in db.query(model.id).filter(
            model.deleted_at.isnot(None), model.deleted_at < cutoff,
        ).order_by(model.id).all()]
        for obj_id in ids:
            if _lock_if_still_purgeable(db, model, obj_id, cutoff) is None:
                continue  # restored or already removed since the scan
            purge(db, obj_id, counts)

    db.query(Approval).filter(Approval.deleted_at.isnot(None), Approval.deleted_at < cutoff).delete(synchronize_session=False)
    db.query(AssetShare).filter(AssetShare.deleted_at.isnot(None), AssetShare.deleted_at < cutoff).delete(synchronize_session=False)
    db.flush()


@celery_app.task(name="reap_stale_uploads")
def reap_stale_uploads():
    """Periodic beat task: reclaim storage from stuck/failed uploads."""
    db = SessionLocal()
    try:
        n = _reap_stale_uploads(db)
        db.commit()
        return n
    finally:
        db.close()


def _run_cleanup(db) -> PurgeCounts:
    """Full cleanup pass: expire long-dead share links, then hard-delete aged soft-deletes.
    Mutates db; the caller (task wrapper or admin endpoint) owns the commit. Guarded by a
    Postgres advisory xact lock so an overlapping purge (daily beat racing a manual
    `/admin/purge` enqueue) is skipped rather than double-cascading (see #107)."""
    days = _retention_days()
    counts = PurgeCounts(retention_days=days)  # report the clamped window actually used
    if days <= 0:
        # Disabled; skip the advisory lock and all work. WARNING so an operator
        # running the worker at a quiet level still learns the GC is off.
        log.warning("cleanup: disabled (soft_delete_retention_days=%s)", days)
        return counts
    got_lock = db.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _PURGE_ADVISORY_LOCK_KEY}).scalar()
    if not got_lock:
        log.info("cleanup: another purge holds the advisory lock; skipping this run")
        return counts
    _expire_share_links(db, counts)
    _purge_soft_deleted(db, counts)
    return counts


@celery_app.task(name="requeue_stuck_processing")
def requeue_stuck_processing():
    """Re-dispatch transcodes for versions claimed as `processing` that never ran.

    /upload/complete claims the version and *then* schedules the dispatch on a
    background thread whose failures are swallowed into a log line. A broker
    outage, or an API worker recycled between the two, leaves a version at
    `processing` with no task behind it. Nothing recovered that: the stale-upload
    reaper filters on `uploading` and `failed` only, so the bytes kept counting
    against the storage cap and the upload sat in the panel's Active tab forever.

    A live version is re-dispatched rather than condemned on its first misses.
    CompleteMultipartUpload has already run by then, so the raw object is fully
    assembled, and nothing ever re-queues a `failed` version -- marking it failed
    at once would leave that master untranscoded for good after a twenty-second
    broker restart.

    Re-dispatches of one version are capped by `stuck_processing_max_requeues`
    (default 3), because one that kills its worker every time (OOM, a segfault)
    would otherwise be re-sent forever. `recover_dead_transcodes` below finds
    those within minutes and counts towards the same cap. Here each re-dispatch
    stamps `last_activity_at`, and so do the start of every `process_asset`
    attempt and an encode that is getting on, so the version has to sit a full
    timeout window without either before it is counted again: with the defaults
    it is re-sent at 6, 12 and 18 hours and marked failed at 24.
    A cap of 0 disables that limit.

    A version whose asset or project is in the trash is not re-sent; it is marked
    failed once it is past the cutoff. Nothing has moved on it for a full
    timeout window, which is longer than the 4 hours an encode without progress
    gets, so nothing is still writing it, and leaving it at `processing` would keep Delete
    permanently and Empty trash refusing it.
    """
    hours = settings.stuck_processing_timeout_hours
    if hours <= 0:
        log.warning("requeue: disabled (stuck_processing_timeout_hours=%s)", hours)
        return 0

    db = SessionLocal()
    try:
        requeued, capped = _requeue_stuck_processing(db, hours)
        db.commit()
    finally:
        db.close()

    _announce_capped(capped)
    return requeued


def _announce_capped(capped) -> None:
    """Announce only what the commit made true, as `process_asset` does after its
    last retry. Only the cap path: a trashed asset has no page left to update."""
    from .transcode_tasks import _notify_webhook, _publish_event
    for project_id, asset_id, version_id in capped:
        _publish_event(str(project_id), "transcode_failed", {
            "asset_id": str(asset_id),
            "version_id": str(version_id),
            "error": "Transcode did not finish after repeated attempts",
        })
        _notify_webhook("transcode_failed", str(asset_id), str(version_id))


def _requeue_stuck_processing(db, hours: int, now: datetime | None = None):
    """The sweep's work on `db`, without the commit. Returns the number of
    re-dispatches and the (project_id, asset_id, version_id) of each version the
    cap marked failed. `now` is a parameter so a test can age rows between sweeps.
    """
    now = now or datetime.now(timezone.utc)
    # An encode that shows progress moves `last_activity_at` (`_record_activity`).
    # One of unknown length shows none and is stopped after 4 hours, which the
    # cutoff must clear, or it gets a second worker on top of the one running.
    cutoff = now - timedelta(hours=hours)
    stuck = (
        db.query(AssetVersion, Asset.project_id, _parent_trashed())
        .join(Asset, Asset.id == AssetVersion.asset_id)
        .join(Project, Project.id == Asset.project_id)
        .filter(
            AssetVersion.processing_status == ProcessingStatus.processing,
            AssetVersion.deleted_at.is_(None),
            # `<=`: a version stamped by the sweep one timeout ago is due now,
            # not an hour later.
            func.coalesce(AssetVersion.last_activity_at, AssetVersion.created_at) <= cutoff,
        )
        .all()
    )
    # Their assets' rows, all at once and in id order, before any version row
    # is written: the ready branch below takes an asset's row
    # (`newer_version_ready`), and taking it after this transaction already
    # wrote a version of that asset, or taking two assets in another order than
    # the Storage page does, deadlocks with a delete or restore, which take the
    # asset first. Held until the caller commits, one pass of short queries.
    if stuck:
        lock_assets(db, Asset.id.in_({v.asset_id for v, _, _ in stuck}))

    requeued, capped = _recover(db, stuck, hours, now)
    if stuck:
        log.info("requeue: %s stuck, %s re-dispatched", len(stuck), requeued)
    return requeued, capped


def _recover(db, stuck, hours: int, now: datetime):
    """Settle versions with no transcode behind them: `ready` if the output is
    there, `failed` under a trashed parent or past the cap, sent again otherwise.
    `stuck` holds (version, project_id, parent trashed), their assets locked.
    """
    from .celery_app import send_task_safe
    from .transcode_tasks import process_asset

    requeued = 0
    capped = []
    cap = settings.stuck_processing_max_requeues
    for v, project_id, trashed in stuck:
        # Before anything is sent, or it could be the new run's. Otherwise the
        # sweep for dead workers would send this version a second time.
        forget(v.id)
        # A version whose output is already written finished its transcode and
        # simply never had its status updated. Re-running it would redo hours
        # of work to reach the same bytes, so treat the output as the truth.
        done = db.query(MediaFile).filter(
            MediaFile.version_id == v.id,
            MediaFile.s3_key_processed.isnot(None),
        ).first()
        if done is not None:
            v.processing_status = ProcessingStatus.ready
            newer_version_ready(db, v)
            _clear_stuck_requeue_attempts(v.id)
            log.info("requeue: version %s already had output; marking ready", v.id)
            continue

        if trashed:
            if _fail_if_still_processing(db, v.id):
                log.warning("requeue: version %s is stuck under a trashed parent; marking failed", v.id)
            continue

        if cap > 0:
            attempts = _stuck_requeue_attempts(v.id, cap, hours)
            if attempts is not None and attempts > cap:
                if _fail_if_still_processing(db, v.id):
                    capped.append((project_id, v.asset_id, v.id))
                    log.warning(
                        "requeue: version %s reached the cap of %s re-dispatches; marking failed",
                        v.id, cap,
                    )
                continue

        # Restart the clock, so the next sweep counts this version again only
        # after a full timeout window with no attempt started.
        v.last_activity_at = now
        send_task_safe(process_asset, str(v.asset_id), str(v.id))
        log.info("requeue: re-dispatched transcode for version %s", v.id)
        requeued += 1
    return requeued, capped


@celery_app.task(name="recover_dead_transcodes", ignore_result=True)
def recover_dead_transcodes():
    """Every two minutes: send a transcode again when the worker running it died.

    Such a version has a heartbeat that stopped (see `transcode_heartbeat`), so
    it need not wait out the timeout of the hourly sweep above. A version still
    waiting in the queue never had one and is left to that sweep. Re-dispatches
    count towards the same cap, so a file that kills its worker every time ends
    as failed. Off together with the hourly sweep.
    """
    hours = settings.stuck_processing_timeout_hours
    if hours <= 0:
        return 0
    db = SessionLocal()
    try:
        requeued, capped = _recover_dead_transcodes(db, hours)
        db.commit()
    finally:
        db.close()
    _announce_capped(capped)
    return requeued


def _recover_dead_transcodes(db, hours: int):
    """The work of `recover_dead_transcodes` on `db`, without the commit."""
    dead = _dead(_processing_version_ids(db))
    if not dead:
        return 0, []

    # Assets first, then their versions: the order `_requeue_stuck_processing`
    # explains. Everything is read again under the lock, since another pass may
    # have dealt with a version meanwhile.
    lock_assets(db, Asset.id.in_(
        db.query(AssetVersion.asset_id).filter(AssetVersion.id.in_(dead))
    ))
    dead = _dead(dead)
    stuck = (
        db.query(AssetVersion, Asset.project_id, _parent_trashed())
        .join(Asset, Asset.id == AssetVersion.asset_id)
        .join(Project, Project.id == Asset.project_id)
        .filter(
            AssetVersion.id.in_(dead),
            AssetVersion.processing_status == ProcessingStatus.processing,
            AssetVersion.deleted_at.is_(None),
        )
        .populate_existing()
        .all()
    )
    requeued, capped = _recover(db, stuck, hours, datetime.now(timezone.utc))
    if stuck:
        log.warning("recover: %s transcode(s) lost their worker, %s re-dispatched", len(stuck), requeued)
    return requeued, capped


def _dead(version_ids) -> list:
    try:
        return [version_id for version_id in version_ids if is_dead(version_id)]
    except Exception as exc:
        log.warning("recover: could not read the heartbeats: %s", exc)
        return []


def _processing_version_ids(db) -> list:
    return [row[0] for row in db.query(AssetVersion.id).filter(
        AssetVersion.processing_status == ProcessingStatus.processing,
        AssetVersion.deleted_at.is_(None),
    )]


def _parent_trashed():
    return or_(Asset.deleted_at.isnot(None), Project.deleted_at.isnot(None))


def _fail_if_still_processing(db, version_id) -> bool:
    """Mark the version failed only if it is still `processing`, so a `ready`
    a worker commits while the sweep runs is never overwritten (the claim
    pattern /upload/complete uses)."""
    return bool(
        db.query(AssetVersion)
        .filter(
            AssetVersion.id == version_id,
            AssetVersion.processing_status == ProcessingStatus.processing,
        )
        .update(
            {AssetVersion.processing_status: ProcessingStatus.failed},
            synchronize_session=False,
        )
    )


_STUCK_REQUEUE_KEY_PREFIX = "stuck_processing_requeue:"
_STUCK_REQUEUE_TTL_FLOOR_SECONDS = 7 * 24 * 3600


def _stuck_requeue_attempts(version_id, cap: int, timeout_hours: int) -> int | None:
    """Increment the per-version re-dispatch counter and return the new total.

    The count lives in Redis so this needs no migration. A Redis failure
    returns None and the sweep re-dispatches anyway: a short outage should not
    leave a recoverable version stuck, and should not mark it failed. The key
    is kept at least as long as the timeout times (cap + 1), and not less
    than a week, so a later sweep can still see the count.
    """
    try:
        from ..services.redis_service import get_redis
        key = f"{_STUCK_REQUEUE_KEY_PREFIX}{version_id}"
        ttl_seconds = max(int(timeout_hours * 3600) * (cap + 1), _STUCK_REQUEUE_TTL_FLOOR_SECONDS)
        # One MULTI/EXEC, so the key cannot be left without a TTL. The expiry is
        # refreshed on every increment so a version close to the cap cannot lose
        # its count when the first TTL elapses.
        pipe = get_redis().pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, ttl_seconds)
        count, _ = pipe.execute()
        return int(count)
    except Exception as exc:
        log.warning(
            "requeue: could not count attempts for version %s: %s",
            version_id, exc,
        )
        return None


def _clear_stuck_requeue_attempts(version_id) -> None:
    """Drop the re-dispatch counter once the version is ready. Best effort:
    the key expires on its own."""
    try:
        from ..services.redis_service import get_redis
        get_redis().delete(f"{_STUCK_REQUEUE_KEY_PREFIX}{version_id}")
    except Exception as exc:
        log.warning("requeue: could not clear the count for version %s: %s", version_id, exc)


@celery_app.task(name="cleanup_soft_deleted")
def cleanup_soft_deleted():
    """Daily beat task: retention-window GC + expired-share sweep."""
    db = SessionLocal()
    try:
        counts = _run_cleanup(db)
        db.commit()
        result = asdict(counts)
        # The only record of what an irreversible purge removed: WARNING so it
        # survives a quiet worker log level. A run that removed nothing stays INFO.
        did_work = any(v for k, v in result.items() if k != "retention_days")
        log.log(logging.WARNING if did_work else logging.INFO, "cleanup: %s", result)
        return result
    finally:
        db.close()


_ORPHAN_SWEEP_PREFIXES = (
    "raw/", "processed/", "posters/", "avatars/", "comment-attachments/",
    "branding/", "watermarked/",
)

# `branding/{project_id}/watermark/` is written by an upload endpoint that returns
# the key and stores it nowhere: `WatermarkSettings` has no column for it and
# `WatermarkContent` has no image variant, so the feature is half-built and no row
# can vouch for these objects. Sweeping the prefix would delete them along with
# anything an instance uploaded by driving the API directly, and the sweep cannot
# tell those apart, so it is excluded until the feature is finished or removed.
_ORPHAN_SWEEP_EXCLUDED = ("branding/", "/watermark/")


@dataclass
class OrphanSweepCounts:
    grace_hours: int = 0
    delete_enabled: bool = False
    scanned: int = 0
    orphans: int = 0
    orphan_bytes: int = 0
    deleted: int = 0
    deleted_bytes: int = 0


def _sweep_orphan_s3(db) -> OrphanSweepCounts:
    """Report (and optionally delete) S3 keys under raw/ and processed/ that no MediaFile row owns.
    Report-only unless orphan_sweep_delete is True. Only keys older than orphan_sweep_grace_hours
    (0 disables) are considered. Read-only on the DB (no commit). A key is LIVE if it is a
    MediaFile.s3_key_raw / s3_key_thumbnail / s3_key_download / s3_key_thumbnail_custom, or lives under
    processed/{project_id}/{asset_id}/{version_id}/ (= the transcode output_prefix) for some MediaFile
    — derived from the raw key `raw/{project_id}/{asset_id}/{version_id}/...`. MediaFile is queried
    UNFILTERED on purpose: a soft-deleted-but-not-yet-purged asset still owns its S3 and belongs to
    the retention GC, not here. The download MP4 is written under the processed prefix and so is
    already covered by that rule; it is named as well so that a row whose raw key is missing or
    oddly shaped, and which therefore contributes no processed root, cannot have it swept."""
    grace = settings.orphan_sweep_grace_hours
    counts = OrphanSweepCounts(grace_hours=grace, delete_enabled=settings.orphan_sweep_delete)
    if grace <= 0:
        log.warning("orphan-sweep: disabled (orphan_sweep_grace_hours=%s)", grace)
        return counts
    cutoff = datetime.now(timezone.utc) - timedelta(hours=grace)

    exact_live: set = set()
    processed_roots: set = set()
    for raw, thumb, download, custom_thumb in db.query(
        MediaFile.s3_key_raw, MediaFile.s3_key_thumbnail, MediaFile.s3_key_download,
        MediaFile.s3_key_thumbnail_custom,
    ).all():
        if raw:
            exact_live.add(raw)
            parts = raw.split("/")  # raw/{project_id}/{asset_id}/{version_id}/original.ext
            if len(parts) >= 4 and parts[0] == "raw":
                processed_roots.add("processed/" + "/".join(parts[1:4]) + "/")
        if thumb:
            exact_live.add(thumb)
        if download:
            exact_live.add(download)
        if custom_thumb:
            exact_live.add(custom_thumb)

    # The prefixes outside raw/ and processed/ each have exactly one owning column,
    # and every one of them is queried UNFILTERED for the same reason MediaFile is:
    # a soft-deleted-but-not-yet-purged row still owns its object, and reclaiming it
    # belongs to the retention GC rather than here.
    #
    # `watermarked/` deliberately contributes nothing. `apply_watermark` writes
    # `watermarked/{asset_id}/output.*` and nothing in the codebase ever reads it
    # back, so every object under it is dead weight rather than something with a
    # missing owner (#247).
    for (poster,) in db.query(Project.poster_s3_key).filter(Project.poster_s3_key.isnot(None)):
        exact_live.add(poster)
    # Named `avatar_url`, holds an S3 key: `users.py` passes it straight to
    # `delete_object`. Trusting the name here would have swept every avatar.
    for (avatar,) in db.query(User.avatar_url).filter(User.avatar_url.isnot(None)):
        exact_live.add(avatar)
    for (att,) in db.query(CommentAttachment.s3_key).filter(CommentAttachment.s3_key.isnot(None)):
        exact_live.add(att)
    for (logo,) in db.query(ProjectBranding.logo_s3_key).filter(ProjectBranding.logo_s3_key.isnot(None)):
        exact_live.add(logo)
    for row in db.query(
        InstanceBranding.logo_light_key, InstanceBranding.logo_dark_key,
        InstanceBranding.favicon_key, InstanceBranding.apple_icon_key,
        InstanceBranding.login_logo_key,
    ).all():
        exact_live.update(k for k in row if k)

    def _excluded(key):
        head, tail = _ORPHAN_SWEEP_EXCLUDED
        return key.startswith(head) and tail in key

    def _is_live(key):
        return key in exact_live or any(key.startswith(root) for root in processed_roots)

    orphans = []
    for prefix in _ORPHAN_SWEEP_PREFIXES:
        for key, last_modified, size in list_keys(prefix):
            counts.scanned += 1
            if _excluded(key):
                continue  # see _ORPHAN_SWEEP_EXCLUDED
            if last_modified >= cutoff:
                continue  # too recent — may be an in-flight / just-committed upload
            if _is_live(key):
                continue
            orphans.append((key, size))

    counts.orphans = len(orphans)
    counts.orphan_bytes = sum(s for _, s in orphans)

    # Safety floor. The failure this guards against is a database that does not describe the bucket
    # it is pointed at -- wrong DATABASE_URL, an empty instance, a half-run migration -- because then
    # every key is unowned and the sweep reclassifies the whole bucket as garbage. That shape is a
    # HIGH ORPHAN RATIO, and an empty live-set is only its most extreme form: one surviving MediaFile
    # row against a full bucket is the same accident and passes an is-it-empty check.
    live_set_empty = not exact_live and not processed_roots
    ratio = (counts.orphans / counts.scanned) if counts.scanned else 0.0
    ceiling = settings.orphan_sweep_max_orphan_ratio
    over_ceiling = bool(orphans) and ratio > ceiling
    refuse = bool(orphans) and (live_set_empty or over_ceiling)

    if counts.delete_enabled and refuse:
        if live_set_empty:
            log.error("orphan-sweep: SAFETY ABORT — live-set is EMPTY (0 MediaFile rows) but %d key(s) scanned; "
                      "refusing to delete (likely a wrong/empty DATABASE_URL). Reporting only.", counts.orphans)
        else:
            log.error("orphan-sweep: SAFETY ABORT — %d of %d scanned key(s) look orphaned (%.0f%%), over the %.0f%% "
                      "ceiling; refusing to delete. Either the database does not describe this bucket, or the bucket "
                      "really is this dirty — read the sample below and raise ORPHAN_SWEEP_MAX_ORPHAN_RATIO if so.",
                      counts.orphans, counts.scanned, ratio * 100, ceiling * 100)
    if counts.delete_enabled and not refuse:
        for key, size in orphans:
            if _safe(delete_object, key):
                counts.deleted += 1
                # Bytes follow the deletes, not the findings. Printing the full
                # orphan total here would report storage as freed that is still
                # being paid for, which is the same defect as counting attempts.
                counts.deleted_bytes += size
        log.log(logging.WARNING if counts.deleted else logging.INFO,
                "orphan-sweep: deleted %d/%d orphan key(s), %d of %d bytes",
                counts.deleted, counts.orphans, counts.deleted_bytes, counts.orphan_bytes)
    else:
        log.info("orphan-sweep: REPORT-ONLY — %d orphan key(s) under %s, %d bytes "
                 "(set ORPHAN_SWEEP_DELETE=true to reclaim). sample=%s",
                 counts.orphans, list(_ORPHAN_SWEEP_PREFIXES), counts.orphan_bytes, [k for k, _ in orphans[:10]])
    return counts


@celery_app.task(name="sweep_orphan_s3")
def sweep_orphan_s3():
    """Periodic beat task: report (or delete) orphaned S3 objects. Off until ORPHAN_SWEEP_GRACE_HOURS>0."""
    db = SessionLocal()
    try:
        return asdict(_sweep_orphan_s3(db))
    finally:
        db.close()
