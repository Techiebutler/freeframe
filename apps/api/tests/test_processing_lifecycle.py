"""The `processing` status lifecycle: no oscillation (#271), no stranding (#270).

Both were attempted before and reverted. #271's revert was caused by the retry
path: writing `failed` only once retries are spent is right, but `self.retry()`
raises Reject when the broker will not take the message, and nothing was written
on that path -- so the version sat at `processing` forever instead.

These exercise the branches directly, including the Reject path, rather than
asserting on a stubbed `self`.
"""
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import Reject, Retry

from apps.api.models.asset import ProcessingStatus
from apps.api.tasks import transcode_tasks



def _fake_redis():
    """In-memory stand-in for the requeue attempt counter."""
    store = {}

    def incr(key):
        store[key] = store.get(key, 0) + 1
        return store[key]

    redis = MagicMock()
    redis.incr.side_effect = incr
    redis.ttl.return_value = 10
    redis.expire.return_value = True
    redis.store = store
    return redis


def _stuck_db(stuck, output=None):
    """Mock session for requeue_stuck_processing: query/join/filter chain plus MediaFile lookup."""
    if not isinstance(stuck, list):
        stuck = [stuck]
    db = MagicMock()
    db.query.return_value = db
    db.join.return_value = db
    db.filter.return_value = db
    db.all.return_value = stuck
    db.first.return_value = output
    return db


def _drive_process_asset(retries: int, retry_raises: BaseException):
    """Run the REAL process_asset body and force its transcode to fail.

    Deliberately not a re-implementation of the except-branch. The previous
    attempt at #271 was reverted partly because its coverage asserted on a
    stubbed `self` rather than on the code that ships, so a test that mirrors
    the branch would repeat that mistake. This patches only the edges -- the
    session, the processor, and retry() -- and lets the real control flow run.
    """
    asset = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(),
                            asset_type=transcode_tasks.AssetType.video)
    version = SimpleNamespace(id=uuid.uuid4(),
                              processing_status=ProcessingStatus.uploading)
    media_file = SimpleNamespace(version_id=version.id, s3_key_raw="raw/x")

    db = MagicMock()
    db.query.return_value = db
    db.filter.return_value = db
    db.first.side_effect = [version, asset, media_file]

    published = []
    payloads = []
    # process_asset is a PromiseProxy until it is resolved; patch the real Task.
    task = transcode_tasks.process_asset
    task = getattr(task, "_get_current_object", lambda: task)()

    # push_request is Celery's own way to set self.request for a direct call.
    # self.request.retries is what the ceiling check reads.
    task.push_request(retries=retries, called_directly=False)
    try:
        with patch.object(transcode_tasks, "SessionLocal", return_value=db), \
             patch.object(transcode_tasks, "get_s3_client", return_value=MagicMock()), \
             patch.object(transcode_tasks, "_process_video",
                          side_effect=RuntimeError("ffmpeg blew up")), \
             patch.object(transcode_tasks, "_publish_event",
                          side_effect=lambda p, t, pl: (published.append(t), payloads.append(pl))), \
             patch.object(task, "retry", side_effect=retry_raises) as retry_mock:
            try:
                task.run(str(asset.id), str(version.id))
                outcome = "returned"
            except Retry:
                outcome = "retry_scheduled"
            except Exception:
                outcome = "raised"
            retry_calls = retry_mock.call_count
    finally:
        task.pop_request()

    return SimpleNamespace(version=version, published=published, payloads=payloads,
                           outcome=outcome, retry_calls=retry_calls)


# ── #271: the status must not oscillate ───────────────────────────────────────

def test_a_scheduled_retry_leaves_the_version_processing():
    """Writing `failed` here made it flap failed -> processing -> failed for the
    whole ladder, while the raw object sat there intact and every reader
    disagreed about the state."""
    r = _drive_process_asset(retries=0, retry_raises=Retry())

    assert r.outcome == "retry_scheduled"
    assert r.version.processing_status == ProcessingStatus.processing
    assert r.published == [], "no failure event while an attempt is still coming"


def test_failed_is_written_once_retries_are_spent():
    r = _drive_process_asset(retries=3, retry_raises=Retry())

    assert r.outcome == "raised"
    assert r.version.processing_status == ProcessingStatus.failed
    assert r.published == ["transcode_failed"]
    assert r.retry_calls == 0, "retrying past the ceiling would raise MaxRetriesExceeded"


def test_a_retry_that_cannot_be_enqueued_records_the_failure():
    """The regression that caused the previous revert.

    self.retry() raises Reject when the broker will not take the message, so no
    further attempt will ever run. Leaving the version at `processing` there is
    what stranded uploads.
    """
    r = _drive_process_asset(retries=0, retry_raises=Reject("broker down", requeue=False))

    assert r.outcome == "raised"
    assert r.version.processing_status == ProcessingStatus.failed
    assert r.published == ["transcode_failed"]


def test_the_failure_event_names_the_version():
    """Two uploads of one asset can be in Processing at once (v1 transcoding, v2
    uploaded on top). An event naming only the asset is applied to both rows, so
    v1 failing marked v2 failed too (#273)."""
    r = _drive_process_asset(retries=3, retry_raises=Retry())

    assert r.published == ["transcode_failed"]
    assert r.payloads[0]["version_id"] == str(r.version.id)


@pytest.mark.parametrize("retries", [0, 1, 2])
def test_attempts_below_the_ceiling_still_retry(retries):
    """Off-by-one guard: one initial attempt plus max_retries."""
    r = _drive_process_asset(retries=retries, retry_raises=Retry())
    assert r.outcome == "retry_scheduled"
    assert r.version.processing_status == ProcessingStatus.processing


# ── #270: a version claimed but never dispatched must be recovered ────────────

def test_the_sweep_is_off_when_the_timeout_is_zero():
    from apps.api.tasks import cleanup_tasks

    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 0):
        assert cleanup_tasks.requeue_stuck_processing() == 0


def test_the_sweep_re_dispatches_rather_than_condemning():
    """Marking a stuck version `failed` would be worse than leaving it.

    CompleteMultipartUpload has already run by then, so the raw object is fully
    assembled, and nothing ever re-queues a `failed` version. A short broker
    outage after a large upload would leave that master untranscoded for good.
    That is why the previous attempt at this was reverted.
    """
    from apps.api.tasks import cleanup_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck)

    sent = []
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe",
               side_effect=lambda task, *a, **k: sent.append(a)):
        requeued = cleanup_tasks.requeue_stuck_processing()

    assert requeued == 1
    assert sent == [(str(stuck.asset_id), str(stuck.id))]
    # never condemned: the raw object must survive for the retry to use
    assert stuck.processing_status == ProcessingStatus.processing


def test_a_version_whose_output_already_exists_is_marked_ready_not_re_transcoded():
    """Its transcode finished and only the status write was lost. Re-running it
    would redo hours of work to produce the same bytes."""
    from apps.api.tasks import cleanup_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck, output=SimpleNamespace(s3_key_processed="processed/p/a/v"))

    sent = []
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe",
               side_effect=lambda task, *a, **k: sent.append(a)):
        requeued = cleanup_tasks.requeue_stuck_processing()

    assert requeued == 0
    assert sent == []
    assert stuck.processing_status == ProcessingStatus.ready


def test_the_sweep_announces_nothing():
    from apps.api.tasks import cleanup_tasks, transcode_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck)

    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe"), \
         patch.object(transcode_tasks, "_notify_webhook") as notify:
        cleanup_tasks.requeue_stuck_processing()

    notify.assert_not_called()


# ── #633: do not re-send trashed parents, and stop after a cap of attempts ────

def test_the_sweep_skips_versions_whose_asset_or_project_is_trashed():
    """fixes #633. A version under a soft-deleted asset or project must not be
    re-dispatched. The query joins Asset and Project and requires both
    deleted_at columns to be null.
    """
    from apps.api.models.asset import Asset
    from apps.api.models.project import Project
    from apps.api.tasks import cleanup_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck)
    sent = []
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe",
               side_effect=lambda task, *a, **k: sent.append(a)):
        cleanup_tasks.requeue_stuck_processing()

    joined = [c.args[0] for c in db.join.call_args_list]
    assert Asset in joined
    assert Project in joined
    filter_sql = " ".join(
        str(expr) for call in db.filter.call_args_list for expr in call.args
    )
    assert "assets.deleted_at" in filter_sql
    assert "projects.deleted_at" in filter_sql


def test_the_sweep_stops_at_the_cap_and_marks_the_version_failed():
    """fixes #633. A version whose worker is killed outright must not be
    re-sent forever. After STUCK_PROCESSING_MAX_REQUEUES re-dispatches the
    version is marked failed and is not sent again.
    """
    from apps.api.tasks import cleanup_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck)
    redis = _fake_redis()
    sent = []
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=redis), \
         patch("apps.api.tasks.celery_app.send_task_safe",
               side_effect=lambda task, *a, **k: sent.append(a)):
        counts = [cleanup_tasks.requeue_stuck_processing() for _ in range(4)]

    assert counts == [1, 1, 1, 0]
    assert len(sent) == 3
    assert stuck.processing_status == ProcessingStatus.failed


def test_a_zero_cap_keeps_re_dispatching():
    """A cap of 0 turns the limit off, matching the other sweep settings
    where 0 means the safeguard is disabled.
    """
    from apps.api.tasks import cleanup_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck)
    sent = []
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 0), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe",
               side_effect=lambda task, *a, **k: sent.append(a)):
        counts = [cleanup_tasks.requeue_stuck_processing() for _ in range(4)]

    assert counts == [1, 1, 1, 1]
    assert len(sent) == 4
    assert stuck.processing_status == ProcessingStatus.processing


def test_the_ready_branch_is_kept_and_does_not_consume_the_cap():
    """A version whose output is already written is marked ready and must not
    count against the re-dispatch cap.
    """
    from apps.api.tasks import cleanup_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck, output=SimpleNamespace(s3_key_processed="processed/p/a/v"))
    redis = _fake_redis()
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=redis), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send:
        requeued = cleanup_tasks.requeue_stuck_processing()

    assert requeued == 0
    send.assert_not_called()
    assert stuck.processing_status == ProcessingStatus.ready
    assert redis.incr.call_count == 0
