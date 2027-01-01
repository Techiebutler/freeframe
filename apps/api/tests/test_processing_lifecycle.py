"""The `processing` status lifecycle: no oscillation (#271), no stranding (#270).

Both were attempted before and reverted. #271's revert was caused by the retry
path: writing `failed` only once retries are spent is right, but `self.retry()`
raises Reject when the broker will not take the message, and nothing was written
on that path -- so the version sat at `processing` forever instead.

These exercise the branches directly, including the Reject path, rather than
asserting on a stubbed `self`.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import Reject, Retry

from apps.api.models.asset import ProcessingStatus
from apps.api.tasks import transcode_tasks



def _fake_redis():
    """In-memory stand-in for the requeue attempt counter (MULTI/INCR/EXPIRE)."""
    store = {}

    def pipeline(transaction=True):
        ops = []
        pipe = MagicMock()
        pipe.incr.side_effect = lambda key: ops.append(("incr", key))
        pipe.expire.side_effect = lambda key, ttl: ops.append(("expire", key))

        def execute():
            out = []
            for op, key in ops:
                if op == "incr":
                    store[key] = store.get(key, 0) + 1
                    out.append(store[key])
                else:
                    out.append(key in store)
            return out

        pipe.execute.side_effect = execute
        return pipe

    redis = MagicMock()
    redis.pipeline.side_effect = pipeline
    redis.delete.side_effect = lambda key: store.pop(key, None)
    redis.store = store
    return redis


def _stuck_db(stuck, output=None, trashed=False):
    """Mock session for requeue_stuck_processing: query/join/filter chain plus
    MediaFile lookup. The guarded `failed` update applies to the one version."""
    db = MagicMock()
    db.query.return_value = db
    db.join.return_value = db
    db.filter.return_value = db
    db.all.return_value = [(stuck, uuid.uuid4(), trashed)]
    db.first.return_value = output

    def update(values, synchronize_session=None):
        if stuck.processing_status != ProcessingStatus.processing:
            return 0
        stuck.processing_status = next(iter(values.values()))
        return 1

    db.update.side_effect = update
    return db


def _drive_process_asset(retries: int, retry_raises: BaseException,
                         fails_with: BaseException | None = None):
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
                          side_effect=fails_with or RuntimeError("ffmpeg blew up")), \
             patch.object(transcode_tasks, "_publish_event",
                          side_effect=lambda p, t, pl: (published.append(t), payloads.append(pl))), \
             patch.object(task, "retry", side_effect=retry_raises) as retry_mock:
            try:
                task.run(str(asset.id), str(version.id))
                outcome = "returned"
            except Retry:
                outcome = "retry_scheduled"
            except SystemExit:
                outcome = "stopped"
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


@pytest.mark.parametrize("retries", [0, 3])
def test_every_attempt_stamps_its_start(retries):
    """The stuck-processing sweep ages a version from `last_activity_at`. A
    retry chain that is still running must not look stuck, so each attempt,
    Celery retries included, stamps it next to the reset to `processing`."""
    r = _drive_process_asset(retries=retries, retry_raises=Retry())
    assert r.version.last_activity_at is not None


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

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(), version_number=2, deleted_at=None,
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

def _seed_stuck(seed, at, trash_asset=False, trash_project=False, trash_version=False):
    """A `processing` version whose last activity was at `at`."""
    owner = seed.user()
    project = seed.project(owner, deleted=trash_project)
    asset = seed.asset(project, owner, deleted=trash_asset)
    version, _ = seed.version(asset, owner, status=ProcessingStatus.processing,
                              deleted=trash_version)
    version.last_activity_at = at
    seed.db.flush()
    return version


def _status(db, version):
    from apps.api.models.asset import AssetVersion
    return db.query(AssetVersion.processing_status).filter(AssetVersion.id == version.id).scalar()


def test_only_live_stuck_versions_are_re_sent_and_trashed_parents_fail(seed, live_db):
    """fixes #633, on Postgres. A stuck version under a trashed asset or project
    is not re-sent; once past the cutoff it is marked failed, so Empty trash is
    not refused by it forever. A version with its own deleted_at is left alone.
    """
    from apps.api.tasks import cleanup_tasks

    now = datetime.now(timezone.utc)
    stale = now - timedelta(hours=7)
    live = _seed_stuck(seed, stale)
    in_trashed_asset = _seed_stuck(seed, stale, trash_asset=True)
    in_trashed_project = _seed_stuck(seed, stale, trash_project=True)
    self_deleted = _seed_stuck(seed, stale, trash_version=True)
    recent_in_trash = _seed_stuck(seed, now - timedelta(hours=1), trash_asset=True)

    sent = []
    with patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe",
               side_effect=lambda task, *a, **k: sent.append(a[1])):
        requeued, capped = cleanup_tasks._requeue_stuck_processing(live_db, 6, now=now)

    assert sent == [str(live.id)]
    assert requeued == 1 and capped == []
    assert _status(live_db, live) == ProcessingStatus.processing
    assert _status(live_db, in_trashed_asset) == ProcessingStatus.failed
    assert _status(live_db, in_trashed_project) == ProcessingStatus.failed
    assert _status(live_db, self_deleted) == ProcessingStatus.processing
    assert _status(live_db, recent_in_trash) == ProcessingStatus.processing


def test_re_dispatches_are_spaced_by_the_timeout(seed, live_db):
    """Each re-dispatch restarts the clock, so the cap counts timeout windows
    and not hourly sweeps: with the defaults (6h, cap 3) the version is re-sent
    at 6, 12 and 18 hours and marked failed at 24. Runs the hourly sweep over
    30 hours against Postgres."""
    from apps.api.tasks import cleanup_tasks

    start = datetime.now(timezone.utc)
    version = _seed_stuck(seed, start)

    sent_at, failed_at = [], None
    redis = _fake_redis()
    with patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch("apps.api.services.redis_service.get_redis", return_value=redis):
        for hour in range(0, 31):
            with patch("apps.api.tasks.celery_app.send_task_safe",
                       side_effect=lambda task, *a, **k: sent_at.append(hour)):
                cleanup_tasks._requeue_stuck_processing(
                    live_db, 6, now=start + timedelta(hours=hour, minutes=1))
            if failed_at is None and _status(live_db, version) == ProcessingStatus.failed:
                failed_at = hour

    assert sent_at == [6, 12, 18]
    assert failed_at == 24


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
    # INCR and EXPIRE go in one MULTI/EXEC, so the key cannot lose its TTL
    assert all(c.kwargs == {"transaction": True} for c in redis.pipeline.call_args_list)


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

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(), version_number=2, deleted_at=None,
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck, output=SimpleNamespace(s3_key_processed="processed/p/a/v"))
    redis = _fake_redis()
    key = f"{cleanup_tasks._STUCK_REQUEUE_KEY_PREFIX}{stuck.id}"
    redis.store[key] = 2  # re-sent twice before the output landed
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=redis), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send:
        requeued = cleanup_tasks.requeue_stuck_processing()

    assert requeued == 0
    send.assert_not_called()
    assert stuck.processing_status == ProcessingStatus.ready
    redis.pipeline.assert_not_called()
    assert key not in redis.store, "the counter is cleared once the version is ready"


def test_the_cap_announces_the_failure_after_the_commit():
    """Like process_asset after its last retry: transcode_failed over SSE and
    the webhook, once, and only after the `failed` write is committed."""
    from apps.api.tasks import cleanup_tasks, transcode_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck)
    order = []
    db.commit.side_effect = lambda: order.append("commit")
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe"), \
         patch.object(transcode_tasks, "_publish_event",
                      side_effect=lambda p, t, pl: order.append((t, pl["version_id"]))), \
         patch.object(transcode_tasks, "_notify_webhook",
                      side_effect=lambda e, a, v: order.append(("webhook", e, v))):
        for _ in range(4):
            cleanup_tasks.requeue_stuck_processing()

    vid = str(stuck.id)
    assert order == ["commit"] * 4 + [("transcode_failed", vid), ("webhook", "transcode_failed", vid)]


def test_a_trashed_parent_failure_is_not_announced():
    from apps.api.tasks import cleanup_tasks, transcode_tasks

    stuck = SimpleNamespace(id=uuid.uuid4(), asset_id=uuid.uuid4(),
                            processing_status=ProcessingStatus.processing)
    db = _stuck_db(stuck, trashed=True)
    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send, \
         patch.object(transcode_tasks, "_publish_event") as publish, \
         patch.object(transcode_tasks, "_notify_webhook") as notify:
        assert cleanup_tasks.requeue_stuck_processing() == 0

    send.assert_not_called()
    publish.assert_not_called()
    notify.assert_not_called()
    assert stuck.processing_status == ProcessingStatus.failed


def test_a_failed_write_never_overwrites_a_ready_the_worker_committed(seed, live_db):
    """The cap's `failed` is a guarded UPDATE ... WHERE status = processing, so
    a worker that commits `ready` while the sweep runs wins. On Postgres."""
    from apps.api.models.asset import AssetVersion
    from apps.api.tasks import cleanup_tasks

    now = datetime.now(timezone.utc)
    version = _seed_stuck(seed, now - timedelta(hours=7))

    def worker_finishes_meanwhile(version_id, cap, hours):
        live_db.execute(
            AssetVersion.__table__.update()
            .where(AssetVersion.id == version_id)
            .values(processing_status=ProcessingStatus.ready)
        )
        return cap + 1

    with patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", 3), \
         patch.object(cleanup_tasks, "_stuck_requeue_attempts",
                      side_effect=worker_finishes_meanwhile), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send:
        requeued, capped = cleanup_tasks._requeue_stuck_processing(live_db, 6, now=now)

    send.assert_not_called()
    assert (requeued, capped) == (0, [])
    assert _status(live_db, version) == ProcessingStatus.ready
