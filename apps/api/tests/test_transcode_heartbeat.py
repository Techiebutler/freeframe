"""A transcode whose worker died is found by its stopped heartbeat, within
minutes rather than after the six hours of the stuck-processing sweep (#725).

Redis is a stand-in with a clock the tests move, so nothing here waits and CI
needs no Redis. The sweep runs on Postgres.
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from celery.exceptions import Retry

from apps.api.models.asset import ProcessingStatus
from apps.api.services import transcode_heartbeat as hb
from apps.api.tests.test_processing_lifecycle import (
    _drive_process_asset, _fake_redis, _seed_stuck, _status,
)


class _Redis:
    """SET (NX, EX), GET, EXISTS, TTL and DEL, with keys that expire."""

    def __init__(self):
        self.now = 0.0
        self._keys = {}

    def _live(self, key):
        value, until = self._keys.get(key, (None, 0))
        return value if until > self.now else None

    def set(self, key, value, nx=False, ex=None):
        if nx and self._live(key) is not None:
            return None
        self._keys[key] = (value, self.now + ex)
        return True

    def get(self, key):
        return self._live(key)

    def exists(self, key):
        return int(self._live(key) is not None)

    def ttl(self, key):
        return -2 if self._live(key) is None else round(self._keys[key][1] - self.now)

    def delete(self, *keys):
        live = sum(self.exists(key) for key in keys)
        for key in keys:
            self._keys.pop(key, None)
        return live

    def keys(self):
        return [k for k in self._keys if self._live(k) is not None]


@pytest.fixture
def redis(monkeypatch):
    r = _Redis()
    monkeypatch.setattr(hb, "get_redis", lambda: r)
    return r


def _die(beat):
    """The worker is killed: the thread is gone and nothing is cleared."""
    beat._ended.set()
    beat._thread.join()


# ── The heartbeat ────────────────────────────────────────────────────────────

def test_a_second_run_is_refused_while_the_first_is_alive(redis):
    v = uuid.uuid4()
    first = hb.start(v)
    assert hb.start(v) is None
    first.stop()
    again = hb.start(v)
    assert again is not None
    again.stop()
    assert redis.keys() == []


def test_a_run_keeps_its_claim_only_while_it_beats(redis):
    v = uuid.uuid4()
    first = hb.start(v)
    for _ in range(10):
        redis.now += hb.BEAT_SECONDS
        first._renew()
    assert hb.start(v) is None
    _die(first)
    redis.now += hb.ALIVE_SECONDS + 1
    second = hb.start(v)
    assert second is not None
    # A replaced run that wakes up again neither beats for the new one nor
    # clears it.
    first._renew()
    first.stop()
    assert hb.start(v) is None
    second.stop()


def test_the_thread_beats_and_survives_a_redis_error(monkeypatch):
    beats = []
    monkeypatch.setattr(hb, "BEAT_SECONDS", 0.01)

    def renew(self):
        beats.append(1)
        if len(beats) == 1:
            raise ConnectionError("down")

    monkeypatch.setattr(hb, "get_redis", lambda: _Redis())
    monkeypatch.setattr(hb.Heartbeat, "_renew", renew)
    beat = hb.start(uuid.uuid4())
    for _ in range(500):
        if len(beats) >= 3:
            break
        beat._ended.wait(0.01)
    beat.stop()
    assert len(beats) >= 3
    assert not beat._thread.is_alive()


def test_a_dead_run_has_to_be_seen_twice(redis):
    v = uuid.uuid4()
    assert hb.is_dead(v) is False  # never started: it waits in the queue
    _die(hb.start(v))
    assert hb.is_dead(v) is False  # still counts as alive
    redis.now += hb.ALIVE_SECONDS + 1
    assert hb.is_dead(v) is False  # first sighting
    assert hb.is_dead(v) is False  # too soon after it
    redis.now += hb.CONFIRM_SECONDS
    assert hb.is_dead(v) is True
    assert hb.is_dead(v) is True   # until a sweep has dealt with it
    hb.forget(v)
    assert hb.is_dead(v) is False
    assert redis.keys() == []


def test_a_beat_restores_what_redis_lost(redis):
    """Redis was down when the run began, or came back without its data."""
    v = uuid.uuid4()
    beat = hb.start(v)
    redis.delete(*redis.keys())
    beat._renew()
    _die(beat)
    redis.now += hb.ALIVE_SECONDS + 1
    assert hb.is_dead(v) is False
    redis.now += hb.CONFIRM_SECONDS
    assert hb.is_dead(v) is True


def test_a_host_that_was_frozen_is_not_taken_for_dead(redis):
    """Every `alive` has expired when it wakes. The run beats again before the
    second sighting, and a later silence starts the count over."""
    v = uuid.uuid4()
    beat = hb.start(v)
    redis.now += 3000
    assert hb.is_dead(v) is False
    beat._renew()
    redis.now += hb.CONFIRM_SECONDS + 1
    assert hb.is_dead(v) is False
    redis.now += 3000
    assert hb.is_dead(v) is False
    beat.stop()


# ── process_asset ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("retries", [0, 3])
def test_an_attempt_that_fails_leaves_nothing_behind(redis, retries):
    """Between two attempts nothing runs, so nothing may look dead."""
    held = []
    real = hb.start

    def spy(version_id):
        beat = real(version_id)
        held.extend(redis.keys())
        return beat

    with patch.object(hb, "start", side_effect=spy):
        _drive_process_asset(retries, Retry())
    assert len(held) == 2
    assert redis.keys() == []


def test_a_worker_told_to_stop_leaves_a_run_the_sweep_finds(redis):
    """SIGTERM to the worker process raises SystemExit inside the task. It is
    not retried and nothing sends it again, so it must not look finished."""
    run = _drive_process_asset(0, Retry(), fails_with=SystemExit(-241))
    v = run.version.id
    assert run.outcome == "stopped" and run.retry_calls == 0
    assert redis.get(f"transcode_run:{v}")
    redis.now += hb.ALIVE_SECONDS + 1
    assert hb.is_dead(v) is False
    redis.now += hb.CONFIRM_SECONDS
    assert hb.is_dead(v) is True


def test_a_second_message_for_a_running_version_does_nothing():
    with patch.object(hb, "start", return_value=None):
        run = _drive_process_asset(0, Retry())
    assert run.outcome == "returned"
    assert run.retry_calls == 0 and run.published == []
    assert run.version.processing_status == ProcessingStatus.uploading


def test_without_redis_the_transcode_still_runs():
    with patch.object(hb, "get_redis", side_effect=ConnectionError("down")):
        run = _drive_process_asset(0, Retry())
    assert run.outcome == "retry_scheduled"  # it ran: the helper makes it fail


@pytest.mark.parametrize("retries", [0, 3])
def test_a_replaced_run_that_fails_does_not_undo_the_one_that_finished(seed, live_db, redis, retries):
    """It was silent for minutes, a second run finished, and then it woke and
    failed. The video is ready and stays so, and is not encoded again."""
    from apps.api.models.asset import AssetVersion
    from apps.api.tasks import transcode_tasks

    version = _seed_stuck(seed, datetime.now(timezone.utc))

    def finished_by_the_other_run(*_args, **_kwargs):
        live_db.query(AssetVersion).filter(AssetVersion.id == version.id).update(
            {"processing_status": ProcessingStatus.ready}, synchronize_session=False)
        raise RuntimeError("the connection was lost")

    task = transcode_tasks.process_asset
    task = getattr(task, "_get_current_object", lambda: task)()
    task.push_request(retries=retries, called_directly=False)
    try:
        with patch.object(transcode_tasks, "SessionLocal", return_value=live_db), \
             patch.object(live_db, "close"), \
             patch.object(transcode_tasks, "get_s3_client"), \
             patch.object(transcode_tasks, "_process_video", side_effect=finished_by_the_other_run), \
             patch.object(transcode_tasks, "_publish_event") as publish, \
             patch.object(transcode_tasks, "_notify_webhook") as webhook, \
             patch.object(task, "retry", side_effect=Retry()) as retry:
            task.run(str(version.asset_id), str(version.id))
    finally:
        task.pop_request()
    assert _status(live_db, version) == ProcessingStatus.ready
    retry.assert_not_called()
    publish.assert_not_called()
    webhook.assert_not_called()
    assert redis.keys() == []


def test_a_status_that_cannot_be_read_does_not_lose_the_retry(redis):
    from apps.api.tasks import transcode_tasks

    with patch.object(transcode_tasks, "SessionLocal", side_effect=ConnectionError("down")):
        assert transcode_tasks._is_ready(str(uuid.uuid4())) is False


# ── The sweep ────────────────────────────────────────────────────────────────

@pytest.fixture
def sweep(redis, live_db):
    """Two passes of the sweep, far enough apart to be sure. Returns what was
    sent again and what the cap marked failed."""
    from apps.api.tasks import cleanup_tasks

    counter = _fake_redis()

    def _sweep(cap=3):
        sent = []
        with patch.object(cleanup_tasks.settings, "stuck_processing_max_requeues", cap), \
             patch("apps.api.services.redis_service.get_redis", return_value=counter), \
             patch("apps.api.tasks.celery_app.send_task_safe",
                   side_effect=lambda task, *a, **k: sent.append(a)):
            assert cleanup_tasks._recover_dead_transcodes(live_db, 6) == (0, [])
            redis.now += hb.CONFIRM_SECONDS
            requeued, capped = cleanup_tasks._recover_dead_transcodes(live_db, 6)
        assert requeued == len(sent)
        return sent, [version_id for _, _, version_id in capped]

    return _sweep


def _dead_run(redis, version):
    _die(hb.start(version.id))
    redis.now += hb.ALIVE_SECONDS + 1


def test_only_the_version_whose_worker_died_is_sent_again(seed, live_db, redis, sweep):
    began = datetime.now(timezone.utc) - timedelta(minutes=10)
    dead, alive, waiting = (_seed_stuck(seed, began) for _ in range(3))
    _dead_run(redis, dead)
    beat = hb.start(alive.id)
    assert sweep() == ([(str(dead.asset_id), str(dead.id))], [])
    beat._renew()
    assert _status(live_db, dead) == ProcessingStatus.processing
    # The six hours start over, for the time it now waits in the queue.
    assert dead.last_activity_at > began + timedelta(minutes=9)
    assert waiting.last_activity_at == began
    assert sweep() == ([], [])
    beat.stop()


def test_a_file_that_kills_its_worker_every_time_ends_as_failed(seed, live_db, redis, sweep):
    version = _seed_stuck(seed, datetime.now(timezone.utc))
    for _ in range(2):
        _dead_run(redis, version)
        assert len(sweep(cap=2)[0]) == 1
    _dead_run(redis, version)
    assert sweep(cap=2) == ([], [version.id])
    assert _status(live_db, version) == ProcessingStatus.failed


def test_a_run_the_hourly_sweep_sent_again_is_not_sent_twice(seed, live_db, redis, sweep):
    """After a long outage both sweeps are due, and the first message can wait
    behind a backlog while the second sweep looks."""
    from apps.api.tasks import cleanup_tasks

    version = _seed_stuck(seed, datetime.now(timezone.utc) - timedelta(hours=7))
    _dead_run(redis, version)
    with patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send:
        assert cleanup_tasks._requeue_stuck_processing(live_db, 6) == (1, [])
    send.assert_called_once()
    assert sweep() == ([], [])


def test_a_pass_that_fails_leaves_the_run_for_the_next_one(seed, live_db, redis, sweep):
    from apps.api.tasks import cleanup_tasks

    version = _seed_stuck(seed, datetime.now(timezone.utc))
    _dead_run(redis, version)
    assert hb.is_dead(version.id) is False
    redis.now += hb.CONFIRM_SECONDS
    with patch.object(cleanup_tasks, "lock_assets", side_effect=RuntimeError("deadlock")):
        with pytest.raises(RuntimeError):
            cleanup_tasks._recover_dead_transcodes(live_db, 6)
    with patch("apps.api.services.redis_service.get_redis", return_value=_fake_redis()), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send:
        assert cleanup_tasks._recover_dead_transcodes(live_db, 6) == (1, [])
    send.assert_called_once()


@pytest.mark.parametrize("meanwhile", ["another sweep dealt with it", "it became ready"])
def test_what_changed_while_waiting_for_the_lock_counts(seed, live_db, redis, sweep, meanwhile):
    """Both are read again once the assets are locked. Without that, two sweeps at
    once send a version twice, or a finished one is encoded again."""
    from apps.api.tasks import cleanup_tasks

    version = _seed_stuck(seed, datetime.now(timezone.utc))
    _dead_run(redis, version)
    lock_assets = cleanup_tasks.lock_assets

    def change_then_lock(db, *criteria):
        if meanwhile == "it became ready":
            version.processing_status = ProcessingStatus.ready
            db.flush()
        else:
            hb.forget(version.id)
        return lock_assets(db, *criteria)

    with patch.object(cleanup_tasks, "lock_assets", side_effect=change_then_lock) as lock:
        assert sweep() == ([], [])
    lock.assert_called_once()


def test_a_dead_run_in_the_trash_is_marked_failed(seed, live_db, redis, sweep):
    version = _seed_stuck(seed, datetime.now(timezone.utc), trash_asset=True)
    _dead_run(redis, version)
    assert sweep() == ([], [])
    assert _status(live_db, version) == ProcessingStatus.failed


def test_a_timeout_of_zero_turns_this_off_too():
    from apps.api.tasks import cleanup_tasks

    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 0), \
         patch.object(cleanup_tasks, "SessionLocal") as session:
        assert cleanup_tasks.recover_dead_transcodes() == 0
    session.assert_not_called()


def test_the_sweep_runs_every_two_minutes_and_does_not_pile_up():
    from apps.api.tasks.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["recover-dead-transcodes"]
    assert entry["schedule"].minute == set(range(0, 60, 2))
    assert entry["options"]["expires"] < 120
