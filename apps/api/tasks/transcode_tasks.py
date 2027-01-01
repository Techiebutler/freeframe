import uuid
import sys
import os
import asyncio
import json
import logging
import time
from datetime import datetime, timezone

# Ensure the workspace root is on the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from celery.exceptions import Retry

from .celery_app import celery_app
from ..database import SessionLocal
from ..models.asset import AssetVersion, MediaFile, ProcessingStatus, AssetType
from ..models.asset import Asset
from ..services.s3_service import get_s3_client
from ..services import transcode_heartbeat
from ..services.versions import newer_version_ready
from ..config import settings

log = logging.getLogger("celery.transcode")


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def process_asset(self, asset_id: str, version_id: str):
    """Main processing task dispatched after upload completes."""
    db = SessionLocal()
    heartbeat = None
    try:
        version = db.query(AssetVersion).filter(AssetVersion.id == uuid.UUID(version_id)).first()
        if not version:
            return  # version already cleaned up

        asset = db.query(Asset).filter(Asset.id == uuid.UUID(asset_id)).first()
        if not asset:
            if version:
                version.processing_status = ProcessingStatus.failed
                db.commit()
            return

        media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
        if not media_file:
            version.processing_status = ProcessingStatus.failed
            db.commit()
            _notify_webhook("transcode_failed", asset_id, version_id)
            return

        if asset.asset_type == AssetType.file:
            # A file that is not media is never transcoded: /upload/complete
            # marks it ready and does not dispatch it. One that arrives here
            # anyway (a stray redispatch, or a non-discard /upload/abort after
            # the object was assembled) is finished the same way, without a
            # read of the source and without an output prefix: no derived
            # files, the requeue counter cleared, and the event pages refresh
            # on. No webhook, as from /upload/complete: nothing was transcoded.
            if media_file.derived_size_bytes is None:
                media_file.derived_size_bytes = 0
            version.processing_status = ProcessingStatus.ready
            db.commit()
            from .cleanup_tasks import _clear_stuck_requeue_attempts
            _clear_stuck_requeue_attempts(version.id)
            _publish_event(str(asset.project_id), "transcode_complete", {
                "asset_id": asset_id,
                "version_id": version_id,
            })
            return

        # One run per version. A message can arrive twice (the broker hands out
        # an unacknowledged one again), and the sweep that replaces a run whose
        # heartbeat stopped can only be nearly sure that it is gone.
        heartbeat = transcode_heartbeat.start(version.id)
        if heartbeat is None:
            log.info("version %s is already being processed; leaving it to that run", version.id)
            return

        # Reset to processing status before each attempt, and mark when the
        # attempt started: the stuck-processing sweep ages the version from
        # this, so a retry chain still running is not taken for a stuck one.
        version.processing_status = ProcessingStatus.processing
        version.last_activity_at = datetime.now(timezone.utc)
        db.commit()

        output_prefix = f"processed/{asset.project_id}/{asset_id}/{version_id}"
        s3 = get_s3_client()

        # Whether this read of the source is the last one there will be. The
        # handler below reads this same flag to decide `failed` -- but that
        # happens after the transcode has already returned, and the transcoder
        # needs to know beforehand: a check that cannot be certain has to give
        # way on the last attempt rather than spend the master. One flag for
        # both is deliberate, so they cannot drift apart. See TranscodeJob.
        final_attempt = self.request.retries >= self.max_retries

        try:
            if asset.asset_type in (AssetType.video,):
                _process_video(
                    db, asset, version, media_file, s3, output_prefix,
                    final_attempt=final_attempt,
                )
            elif asset.asset_type == AssetType.audio:
                _process_audio(db, asset, version, media_file, s3, output_prefix)
            elif asset.asset_type in (AssetType.image, AssetType.image_carousel):
                _process_image(db, asset, version, media_file, s3, output_prefix)

            _record_derived_size(db, media_file, output_prefix)
            version.processing_status = ProcessingStatus.ready
            newer_version_ready(db, version)
            db.commit()
            from .cleanup_tasks import _clear_stuck_requeue_attempts
            _clear_stuck_requeue_attempts(version.id)

            # Publish SSE event (best-effort)
            _publish_event(str(asset.project_id), "transcode_complete", {
                "asset_id": asset_id,
                "version_id": version_id,
            })
            _notify_webhook("transcode_complete", asset_id, version_id)

        except Exception as exc:
            def _record_failure() -> None:
                from packages.transcoder.redact import redact_presigned_urls

                version.processing_status = ProcessingStatus.failed
                db.commit()
                # Every subscriber to the project's stream receives this, not
                # only the uploader, so never let a presigned URL through.
                _publish_event(str(asset.project_id), "transcode_failed", {
                    "asset_id": asset_id,
                    "version_id": version_id,
                    "error": redact_presigned_urls(str(exc)),
                })
                _notify_webhook("transcode_failed", asset_id, version_id)

            # `failed` is written only when nothing more is coming. Writing it
            # before every retry made the version oscillate
            # failed -> processing -> failed for the whole ladder (three retries
            # a minute apart) while its raw object sat there intact, so
            # /upload/complete's retry guard, the reaper and the client each got
            # a different answer depending on when they asked.
            if final_attempt:
                _record_failure()
                raise

            try:
                raise self.retry(exc=exc)
            except Retry:
                # Scheduled. Leave the version at `processing`: that is true, and
                # the next attempt will move it on.
                raise
            except Exception:
                # self.retry() raises Reject when the broker will not take the
                # message, so the retry never gets queued and nothing else will
                # run for this version. Leaving it at `processing` here is what
                # stranded uploads before -- record the failure we already know
                # about rather than leaving it for the sweep to find.
                _record_failure()
                raise

    except SystemExit:
        # SIGTERM to this process (systemd stopping a native install, a cold
        # shutdown) unwinds the task like any exception, but nothing will run it
        # again. Leave the heartbeat to go stale, so the sweep does.
        if heartbeat is not None:
            heartbeat.abandon()
            heartbeat = None
        raise

    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()


def _record_derived_size(db, media_file, output_prefix: str) -> None:
    """Measure what this job wrote under `output_prefix` and store it on the
    media file. Best effort.

    Once per job, so the storage overview is a grouped SUM over existing rows
    instead of a bucket listing on every page view. The listing is the only
    thing that can fail here, and failing it must not fail a transcode that
    already produced its output: the column stays NULL and the overview reports
    the file as unmeasured.

    **Nothing re-measures it on its own.** The row stays unmeasured until
    somebody runs `backfill_media_derived_size` (`POST /admin/storage/backfill`,
    or the command in the upgrade notes); no schedule and no screen picks it up,
    and `unmeasured_files` in `GET /admin/storage` is where it shows.

    A re-transcode of the same version overwrites the value, which is correct —
    the old objects were replaced under the same prefix.
    """
    from ..services.s3_service import prefix_size_bytes
    from packages.transcoder.redact import redact_presigned_urls

    try:
        total = prefix_size_bytes(output_prefix)
    except Exception as exc:
        # The prefix, not the row: this runs on whatever `media_file` the job
        # was handed, and reaching for another of its attributes here would
        # turn a logged warning into a second exception.
        log.warning(
            "could not measure derived size under %s: %s",
            output_prefix, redact_presigned_urls(str(exc)),
        )
        return
    media_file.derived_size_bytes = total
    db.flush()


def _instance_compression_level(db):
    """The compression level this instance has chosen, or None if it has not.

    Read-only on purpose: a row created here would turn "nobody has chosen"
    into a stored level the next reader cannot tell apart. And a settings
    problem never fails an upload: the quality shift is a preference, and the
    environment's answer is a perfectly good one.
    """
    from ..models.instance_settings import InstanceSettings

    try:
        row = db.query(InstanceSettings).first()
    except Exception:
        # Roll back before returning, or swallowing the error makes things
        # worse than not catching it: a failed statement leaves the session's
        # transaction aborted, Postgres then refuses every further statement on
        # that connection, and the next db.flush() in _process_video fails the
        # upload. Exactly the case this branch exists for is a new worker
        # against a database the migration has not reached yet. The rollback is
        # itself guarded, because a dead connection can raise here too.
        try:
            db.rollback()
        except Exception:
            log.warning(
                "could not roll back the session after a failed compression-level read",
                exc_info=True,
            )
        log.warning("could not read the instance compression level; "
                    "using TRANSCODER_CRF_OFFSET", exc_info=True)
        return None
    return row.compression_level if row else None


# How often a transcode that is getting on says so. Far below the shortest
# useful STUCK_PROCESSING_TIMEOUT_HOURS, and rare enough to cost nothing.
_ACTIVITY_SECONDS = 300


def _record_activity(version_id) -> None:
    """Move `last_activity_at` of a version whose transcode is getting on.

    The sweep for stuck versions and the storage page take a version that was
    quiet for STUCK_PROCESSING_TIMEOUT_HOURS for abandoned, and the encode of a
    long master can take longer than that.

    In a session of its own: the task's is in the middle of its work. Best
    effort, like the progress it comes with.
    """
    db = SessionLocal()
    try:
        db.query(AssetVersion).filter(
            AssetVersion.id == version_id,
            AssetVersion.processing_status == ProcessingStatus.processing,
        ).update(
            {AssetVersion.last_activity_at: datetime.now(timezone.utc)},
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        log.warning("could not record activity for version %s: %s", version_id, exc)
    finally:
        db.close()


def _process_video(
    db, asset, version, media_file, s3, output_prefix, *,
    final_attempt: bool = False,
):
    from packages.transcoder.ffmpeg_transcoder import FFmpegTranscoder, parse_qualities
    from packages.transcoder.base import TranscodeJob, crf_offset_for_level

    transcoder = FFmpegTranscoder(
        s3, settings.s3_bucket, settings.s3_endpoint, storage_class=settings.s3_storage_class,
    )
    # Progress is cosmetic; the transcode is not. If the broker stops answering,
    # every publish costs the socket timeout, and this runs inside the loop
    # draining ffmpeg's stdout -- so paying it ~100 times would stall the encode
    # behind a full pipe. One failure is enough to stop trying for this job.
    progress_ok = {"enabled": True, "high_water": -1}
    # The attempt stamped the version when it started.
    activity = {"version_id": version.id, "at": time.monotonic()}

    def _on_progress(percent: int) -> None:
        # Before anything that returns: this is the encode moving, whether or
        # not there is someone to tell and how far an earlier attempt came.
        if time.monotonic() - activity["at"] >= _ACTIVITY_SECONDS:
            activity["at"] = time.monotonic()
            _record_activity(activity["version_id"])
        if not progress_ok["enabled"]:
            return
        # A hardware attempt that fails at runtime is retried on the software
        # backend, and the second ffmpeg starts counting from zero. Clamp so the
        # bar never runs backwards from the viewer's point of view.
        if percent <= progress_ok["high_water"]:
            return
        progress_ok["high_water"] = percent
        # The version as well as the asset: two versions of one asset can be
        # transcoding at once, and the uploads panel shows a row for each.
        delivered = _publish_event(str(asset.project_id), "transcode_progress", {
            "asset_id": str(asset.id),
            "version_id": str(version.id),
            "percent": percent,
        })
        if delivered is False:
            progress_ok["enabled"] = False

    job = TranscodeJob(
        media_id=str(asset.id),
        version_id=str(version.id),
        input_s3_key=media_file.s3_key_raw,
        output_s3_prefix=output_prefix,
        qualities=parse_qualities(settings.transcoder_qualities),
        progress_cb=_on_progress,
        final_attempt=final_attempt,
        # Read per job, not once per worker process: an admin who moves the
        # slider expects the next upload to follow, not the next deploy. None
        # when no level is chosen, leaving TRANSCODER_CRF_OFFSET in charge.
        crf_offset=crf_offset_for_level(_instance_compression_level(db)),
    )
    result = _run_async(transcoder.transcode(job))

    if result.no_video_stream:
        # The browser types a .mpg or .mp4 carrying only audio as video/*, so
        # mime_to_asset_type routed it here. The file is perfectly good, it just
        # is not video. Correct the asset and run it through the audio pipeline
        # rather than failing an upload the user had no reason to think was
        # wrong (#82).
        log.info(
            "asset %s has no video stream; re-routing to the audio pipeline",
            asset.id,
        )
        asset.asset_type = AssetType.audio
        db.flush()
        _process_audio(db, asset, version, media_file, s3, output_prefix)
        return

    if not result.success:
        raise RuntimeError(f"Transcode failed: {result.error}")

    media_file.s3_key_processed = result.hls_prefix
    # None when the remux failed. Recorded either way so a re-run of a version
    # that once had a download rung and now does not stops advertising it.
    media_file.s3_key_download = result.mp4_key
    if result.thumbnail_keys:
        media_file.s3_key_thumbnail = result.thumbnail_keys[0]
    if result.duration_seconds:
        media_file.duration_seconds = result.duration_seconds
    if result.width:
        media_file.width = result.width
    if result.height:
        media_file.height = result.height
    if result.fps:
        media_file.fps = result.fps
    db.flush()


def _process_audio(db, asset, version, media_file, s3, output_prefix):
    from packages.transcoder.image_processor import process_audio
    result = process_audio(
        s3, settings.s3_bucket, media_file.s3_key_raw, output_prefix,
        storage_class=settings.s3_storage_class,
    )
    media_file.s3_key_processed = result.get("mp3_key")
    if result.get("waveform_key"):
        media_file.s3_key_thumbnail = result["waveform_key"]
    if result.get("duration_seconds"):
        media_file.duration_seconds = result["duration_seconds"]
    db.flush()


def _process_image(db, asset, version, media_file, s3, output_prefix):
    from packages.transcoder.image_processor import process_image
    result = process_image(
        s3, settings.s3_bucket, media_file.s3_key_raw, output_prefix,
        storage_class=settings.s3_storage_class,
    )
    media_file.s3_key_processed = result.get("webp_key")
    media_file.s3_key_thumbnail = result.get("thumbnail_key")
    db.flush()


def _publish_event(project_id: str, event_type: str, payload: dict):
    """Publish an SSE event from Celery worker context.

    Delegates to event_service so there is a single emit path; it is pooled and
    already best-effort, which is what this needs.
    """
    from ..services import event_service
    return event_service.publish_sync(project_id, event_type, payload)


def _notify_webhook(event: str, asset_id: str, version_id: str) -> None:
    """Hand the event to the webhook queue. Best effort, like the SSE publish:
    nothing here may fail or hold a transcode that has already finished."""
    try:
        from .webhook_tasks import enqueue_webhook
        enqueue_webhook(event, asset_id, version_id)
    except Exception:
        log.warning("Could not queue the %s webhook for version %s", event, version_id, exc_info=True)


def _eligible_media_rows(db):
    """Rows the #124 backfill still needs: (MediaFile, asset_type) pairs."""
    return (
        db.query(MediaFile, Asset.asset_type)
        .join(AssetVersion, MediaFile.version_id == AssetVersion.id)
        .join(Asset, AssetVersion.asset_id == Asset.id)
        .filter(
            AssetVersion.processing_status == ProcessingStatus.ready,
            AssetVersion.deleted_at.is_(None),
            Asset.deleted_at.is_(None),
            MediaFile.duration_seconds.is_(None),
            Asset.asset_type.in_([AssetType.video, AssetType.audio]),
        )
        .all()
    )


@celery_app.task(bind=True)
def backfill_media_metadata(self):
    """One-off backfill for #124: probe raw S3 files to populate missing
    duration/width/height/fps on already-processed media. Idempotent —
    only touches rows where duration_seconds IS NULL."""
    import subprocess
    from packages.transcoder.ffmpeg_transcoder import (
        _PRIMARY_VIDEO_STREAM,
        parse_probe_metadata,
    )
    from packages.transcoder.input_policy import upload_input_args
    from packages.transcoder.redact import redact_presigned_urls

    db = SessionLocal()
    updated = skipped = 0
    try:
        rows = _eligible_media_rows(db)
        s3 = get_s3_client()
        for media_file, asset_type in rows:
            row_id = media_file.id
            try:
                url = s3.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": settings.s3_bucket, "Key": media_file.s3_key_raw},
                    ExpiresIn=3600,
                )
                cmd = [
                    "ffprobe", "-v", "error", "-print_format", "json",
                    *upload_input_args(), "-show_format",
                ]
                if asset_type == AssetType.video:
                    cmd += ["-show_streams", "-select_streams", _PRIMARY_VIDEO_STREAM]
                probe = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=300)
                if probe.returncode != 0:
                    skipped += 1
                    continue
                try:
                    data = json.loads(probe.stdout)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if asset_type == AssetType.video:
                    meta = parse_probe_metadata(data)
                    if meta is None:
                        skipped += 1
                        continue
                    media_file.duration_seconds = meta.duration_seconds or None
                    media_file.width = meta.width or None
                    media_file.height = meta.height or None
                    media_file.fps = meta.fps or None
                else:
                    duration = float((data.get("format") or {}).get("duration") or 0)
                    media_file.duration_seconds = duration or None
                db.commit()
                updated += 1
            except Exception as exc:
                db.rollback()
                skipped += 1
                # A timeout quotes the probe's argv, presigned URL included.
                log.warning(
                    "backfill: skipping media_file %s: %s",
                    row_id, redact_presigned_urls(str(exc)),
                )
                continue
        return {"updated": updated, "skipped": skipped}
    finally:
        db.close()
