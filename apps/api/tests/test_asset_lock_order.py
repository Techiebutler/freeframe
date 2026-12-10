"""Doors that write several assets at once take them in id order.

The hourly stuck-processing sweep locks the assets of every stuck version in
one statement, in id order, before it writes anything (#616). The Storage page
does the same when it deletes versions. Id order only protects against doors
that also go in id order. Trashing or restoring a folder wrote its assets with
one `UPDATE ... WHERE folder_id IN`, which locks rows in the order its plan
meets them (an index scan of `ix_assets_folder_id`, or the heap), and the
Storage page's whole-file delete and the admin trash restore did the same in
heap order and in request order. With the higher id met first, each deadlocked
with the sweep: the request failed with a 500, or the sweep's whole pass rolled
back and every stuck version stayed `processing` until the next hour.

Each case runs, against a real Postgres and each in its own session: a third
party holding the higher-id asset B (an editor's `PUT current-version`, or a
transcode finishing), the door under test, which waits for it, and then the
sweep. Before the fix the door held nothing yet and wanted B, the sweep took
A and queued behind the door for B, and releasing the holder closed the
cycle. Both parties have to finish: at the race engine's 200 ms
`deadlock_timeout` the sweep is usually the one Postgres cancels, so a test
that only checked the door would pass without the fix.

*Empty trash* and *Delete permanently* lock each root on its own, `FOR UPDATE`,
and so does the retention collector's cascade. They take them in id order too,
so a restore of the same trashed assets queues behind them instead of closing
a cycle.
"""
import threading
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text, update
from sqlalchemy.orm import Session
from sqlalchemy.orm import Session as _SASession

from apps.api.tests.test_current_version import (  # noqa: F401  (ready_race is a fixture)
    _put_on, _ready_step, _waits_on_a_lock, ready_race,
)


def _heap_order(engine, ids):
    """The assets in the order a seq scan of `assets` meets them."""
    with _SASession(bind=engine) as s:
        return [i for (i,) in s.execute(
            text("SELECT id FROM assets WHERE id = ANY(:ids) ORDER BY ctid"), {"ids": list(ids)})]


_FOLDER_INDEXES = ("ix_assets_folder_id", "ix_assets_project_folder_deleted")


def _index_orders(engine, folder_id):
    """The order an index scan of each index on `folder_id` meets the
    folder's assets. Not the same as the heap's: a rewrite that leaves the
    indexed columns alone (HOT) moves the tuple and keeps the index entry.
    Which of the two the planner picks depends on the table's statistics, so
    each is read with the other dropped, in a transaction rolled back."""
    orders = []
    for index in _FOLDER_INDEXES:
        with engine.connect() as c:
            c.execute(text("SET LOCAL enable_seqscan = off"))
            c.execute(text("SET LOCAL enable_bitmapscan = off"))
            for other in _FOLDER_INDEXES:
                if other != index:
                    c.execute(text(f"DROP INDEX {other}"))
            plan = " ".join(r[0] for r in c.execute(
                text("EXPLAIN SELECT id FROM assets WHERE folder_id = :f"), {"f": folder_id}))
            assert index in plan, plan
            orders.append([i for (i,) in c.execute(
                text("SELECT id FROM assets WHERE folder_id = :f"), {"f": folder_id})])
            c.rollback()
    return orders


def _make_folder(race, user_id, project_id):
    from apps.api.models.folder import Folder

    with _SASession(bind=race.engine) as s:
        folder = Folder(id=uuid.uuid4(), project_id=project_id,
                        name=f"f-{uuid.uuid4().hex[:6]}", created_by=user_id)
        s.add(folder)
        s.commit()
        return folder.id


def _drop_folder(race, folder_id):
    from apps.api.models.asset import Asset
    from apps.api.models.folder import Folder

    with _SASession(bind=race.engine) as s:
        s.execute(update(Asset).where(Asset.folder_id == folder_id).values(folder_id=None))
        s.query(Folder).filter(Folder.id == folder_id).delete()
        s.commit()


def _layout(race, setup):
    """A folder holding two assets, A (lower id) and B (higher id), each with
    v3 stuck in processing with its output written, laid out so that every
    plan a door can take meets B first: B's tuple ahead of A's in the heap
    and in both indexes on `folder_id`, after `setup` has run. Their project
    is the same, so an index on `project_id` meets them in heap order too.

    `folder_id` is indexed, so setting it writes a new tuple and a new index
    entry: B's is set first. A pair that does not come out that way, because
    earlier tests left free space on another page, is replaced."""
    from apps.api.models.asset import Asset

    seed = race.add_asset()
    with _SASession(bind=race.engine) as s:
        project_id = s.get(Asset, seed.asset).project_id
    race.drop_assets([seed.asset])
    for _ in range(30):
        folder_id = _make_folder(race, seed.user, project_id)
        a, b = race.add_asset(), race.add_asset()
        lo, hi = sorted((a, b), key=lambda x: x.asset)
        for x in (hi, lo):
            with _SASession(bind=race.engine) as s:
                s.execute(update(Asset).where(Asset.id == x.asset).values(folder_id=folder_id))
                s.commit()
        if setup:
            setup(race, lo, hi, folder_id)
        want = [hi.asset, lo.asset]
        if _heap_order(race.engine, want) == want and all(
                o == want for o in _index_orders(race.engine, folder_id)):
            return folder_id, lo, hi
        _drop_folder(race, folder_id)
        race.drop_assets([a.asset, b.asset])
    pytest.fail("no layout met the higher id first in the heap and in the folder index")


def _sweep(session, lo, hi, folder_id):
    return _ready_step("sweep", session, lo)


def _race(race, door, hold, setup=None, then=("sweep", _sweep)):
    """Hold B, start `door` and see it wait, start the second party `then`
    (the sweep unless named) and see it wait, release B. Returns what each
    answered, a database error included, and the state afterwards."""
    folder_id, lo, hi = _layout(race, setup)
    then_name, then_run = then
    holder = Session(bind=race.engine, autoflush=False)
    # As SessionLocal. Each keeps one connection until it commits, so the
    # pids read here are the ones that wait.
    doer = Session(bind=race.engine, autoflush=False)
    second = Session(bind=race.engine, autoflush=False)
    outcome = {}

    def run(key, party, session):
        try:
            outcome[key] = party(session, lo, hi, folder_id)
        except Exception as exc:  # what a deadlock does to a request
            session.rollback()
            outcome[key] = type(getattr(exc, "orig", exc)).__name__

    try:
        release = hold(holder, hi)
        door_pid = doer.execute(text("SELECT pg_backend_pid()")).scalar()
        second_pid = second.execute(text("SELECT pg_backend_pid()")).scalar()
        door_thread = threading.Thread(target=run, args=("door", door, doer))
        door_thread.start()
        assert _waits_on_a_lock(race.engine, door_pid), f"the door did not wait: {outcome}"
        second_thread = threading.Thread(target=run, args=(then_name, then_run, second))
        second_thread.start()
        assert _waits_on_a_lock(race.engine, second_pid), f"the {then_name} did not wait: {outcome}"
        release()
        door_thread.join(30); second_thread.join(30)
        assert not door_thread.is_alive() and not second_thread.is_alive()
        return outcome, _state(race, lo, hi)
    finally:
        for s in (holder, doer, second):
            s.rollback()
            s.close()
        _drop_folder(race, folder_id)
        race.drop_assets([lo.asset, hi.asset])


def _state(race, lo, hi):
    """For A and B: v3's status and whether the asset is in the trash, or
    None for an asset purged for good."""
    from apps.api.models.asset import Asset, AssetVersion

    with _SASession(bind=race.engine) as s:
        return [None if s.get(Asset, x.asset) is None else
                (s.get(AssetVersion, x.v3).processing_status.value,
                 s.get(Asset, x.asset).deleted_at is not None) for x in (lo, hi)]


# ── who holds B ──────────────────────────────────────────────────────────────

def _hold_with_put(holder, hi):
    """An editor's `PUT /assets/{B}/current-version`, not committed yet."""
    release = holder.commit
    holder.commit = lambda: holder.flush()
    assert _put_on(holder, {"asset": hi.asset, "user": hi.user}, hi.v1) == 200
    return release


def _hold_with_ready(holder, hi):
    """A transcode of B's v2 finishing and not committed yet: it has taken B's
    row (`newer_version_ready`). A transcode does this on a trashed asset
    too, where a `PUT` answers 404."""
    from apps.api.models.asset import AssetVersion
    from apps.api.services.versions import newer_version_ready

    newer_version_ready(holder, holder.get(AssetVersion, hi.v2))
    return holder.commit


# ── setups ───────────────────────────────────────────────────────────────────

def _trash_the_folder(race, lo, hi, folder_id):
    from apps.api.models.user import User
    from apps.api.routers.folders import delete_folder

    with Session(bind=race.engine, autoflush=False) as s:
        delete_folder(folder_id, db=s, current_user=s.get(User, lo.user))


def _trash_both(race, lo, hi, folder_id):
    from apps.api.models.asset import Asset

    with _SASession(bind=race.engine) as s:
        s.execute(update(Asset).where(Asset.id.in_([lo.asset, hi.asset]))
                  .values(deleted_at=datetime.now(timezone.utc)))
        s.commit()


def _ready_v3(race, lo, hi):
    """v3 done for both, so *Empty trash* has nothing still being written to
    refuse."""
    from apps.api.models.asset import AssetVersion, ProcessingStatus

    with _SASession(bind=race.engine) as s:
        s.execute(update(AssetVersion).where(AssetVersion.id.in_([lo.v3, hi.v3]))
                  .values(processing_status=ProcessingStatus.ready))
        s.commit()


def _trash_the_folder_done(race, lo, hi, folder_id):
    _trash_the_folder(race, lo, hi, folder_id)
    _ready_v3(race, lo, hi)


def _trash_both_done(race, lo, hi, folder_id):
    _trash_both(race, lo, hi, folder_id)
    _ready_v3(race, lo, hi)


def _age_both(race, lo, hi, folder_id):
    """Both in the trash past the retention window, their folder not."""
    from apps.api.models.asset import Asset

    with _SASession(bind=race.engine) as s:
        s.execute(update(Asset).where(Asset.id.in_([lo.asset, hi.asset]))
                  .values(deleted_at=datetime.now(timezone.utc) - timedelta(days=40)))
        s.commit()


# ── the doors ────────────────────────────────────────────────────────────────

def _delete_folder(doer, lo, hi, folder_id):
    from apps.api.models.user import User
    from apps.api.routers.folders import delete_folder

    delete_folder(folder_id, db=doer, current_user=doer.get(User, lo.user))
    return 204


def _restore_folder(doer, lo, hi, folder_id):
    from apps.api.models.user import User
    from apps.api.routers.folders import restore_folder

    return restore_folder(folder_id, db=doer, current_user=doer.get(User, lo.user))


def _storage_page_whole_files(doer, lo, hi, folder_id):
    from apps.api.models.user import User
    from apps.api.services import admin_panel

    targets = admin_panel.resolve_targets(doer, [], [lo.asset, hi.asset], [])
    admin_panel.check_gate(doer, targets, 2, None)
    admin_panel.bulk_soft_delete(doer, targets, doer.get(User, lo.user))
    doer.commit()
    return 200


def _admin_restore_higher_first(doer, lo, hi, folder_id):
    from apps.api.services import admin_panel

    result = admin_panel.restore(doer, [], [hi.asset, lo.asset], [])
    doer.commit()
    return result["restored_assets"]


def _empty_trash_higher_first(doer, lo, hi, folder_id):
    """*Delete permanently* on both, through the gate, as the admin route
    runs it (the object store left out). The roots are handed over higher id
    first, the order a seq scan of `assets` gives them here: the purge used
    to lock them one at a time in that order, whatever the planner chose."""
    from apps.api.models.user import User
    from apps.api.services import admin_panel

    targets = admin_panel.trash_purge_targets(doer, [], [lo.asset, hi.asset], [], False)
    targets["assets"].sort(key=lambda a: a["id"], reverse=True)
    admin_panel.check_purge_gate(targets, 2, targets["bytes"], admin_panel.CONFIRM_WORD)
    result = admin_panel.purge_from_trash(doer, targets, doer.get(User, lo.user))
    doer.commit()
    return result["purged_assets"]


def test_trashing_a_folder_and_the_sweep_do_not_deadlock(ready_race):
    outcome, state = _race(ready_race, _delete_folder, _hold_with_put)
    assert outcome == {"door": 204, "sweep": "ready"}
    # The sweep came second: both in the trash, and v3 marked ready from its
    # output there, as for any trashed asset.
    assert state == [("ready", True), ("ready", True)]


def test_restoring_a_folder_and_the_sweep_do_not_deadlock(ready_race):
    outcome, state = _race(ready_race, _restore_folder, _hold_with_ready, _trash_the_folder)
    assert outcome == {"door": {"ok": True}, "sweep": "ready"}
    assert state == [("ready", False), ("ready", False)]


def test_the_storage_pages_whole_file_delete_and_the_sweep_do_not_deadlock(ready_race):
    """Only whole files selected, so no version: the gate used to lock the
    assets only for a selection with versions in it, and the delete then
    took them in heap order."""
    outcome, state = _race(ready_race, _storage_page_whole_files, _hold_with_put)
    assert outcome == {"door": 200, "sweep": "ready"}
    assert state == [("ready", True), ("ready", True)]


def test_the_admin_trash_restore_and_the_sweep_do_not_deadlock(ready_race):
    """The ids sent higher first: the restore wrote them one by one in the
    order the request named them."""
    outcome, state = _race(ready_race, _admin_restore_higher_first, _hold_with_ready, _trash_both)
    assert outcome == {"door": 2, "sweep": "ready"}
    assert state == [("ready", False), ("ready", False)]


# ── Empty trash against the restores ─────────────────────────────────────────
#
# The purge holds a door of its own: it locks every root `FOR UPDATE` before it
# cascades. Here it goes first and waits for the holder on B, and a restore of
# the same trashed assets comes second. Before the fix the purge wanted B
# first, the restore took A in id order and queued for B, and releasing the
# holder closed the cycle.

def test_emptying_the_trash_and_restoring_a_folder_do_not_deadlock(ready_race):
    outcome, state = _race(ready_race, _empty_trash_higher_first, _hold_with_ready,
                           _trash_the_folder_done, then=("restore", _restore_folder))
    # The purge came first and both are gone; the restore found nothing left
    # to bring back and still answered.
    assert outcome == {"door": 2, "restore": {"ok": True}}
    assert state == [None, None]


def test_emptying_the_trash_and_the_admin_trash_restore_do_not_deadlock(ready_race):
    outcome, state = _race(ready_race, _empty_trash_higher_first, _hold_with_ready,
                           _trash_both_done, then=("restore", _admin_restore_higher_first))
    assert outcome == {"door": 2, "restore": 0}
    assert state == [None, None]


# ── the retention collector ──────────────────────────────────────────────────
#
# The collector's cascade takes assets one at a time, `FOR UPDATE`, from a
# scan. Each scan is ordered by id, so it meets any door above in the same
# order. Checked here by the order the cascade reaches the assets, with B
# ahead of A in the heap and in every index the scan can use.

def _purge_order(race, purge):
    """The assets `purge` cascades into, in order, on a session rolled back
    afterwards."""
    from apps.api.tasks import cleanup_tasks

    reached = []
    cascade = cleanup_tasks._purge_asset

    def record(db, asset_id, counts):
        reached.append(asset_id)
        cascade(db, asset_id, counts)

    with Session(bind=race.engine, autoflush=False) as s, \
            patch.object(cleanup_tasks, "_purge_asset", record):
        try:
            purge(s, cleanup_tasks.PurgeCounts(retention_days=30, deferred=[]))
        finally:
            s.rollback()
    return reached


def _collector_case(race, setup, purge):
    from apps.api.models.asset import Asset

    folder_id, lo, hi = _layout(race, setup)
    try:
        with _SASession(bind=race.engine) as s:
            project_id = s.get(Asset, lo.asset).project_id
        reached = _purge_order(race, lambda db, counts: purge(db, counts, project_id, folder_id))
        return [i for i in reached if i in (lo.asset, hi.asset)], [lo.asset, hi.asset]
    finally:
        _drop_folder(race, folder_id)
        race.drop_assets([lo.asset, hi.asset])


def test_purging_a_project_takes_its_assets_in_id_order(ready_race):
    from apps.api.tasks import cleanup_tasks

    reached, in_id_order = _collector_case(
        ready_race, None,
        lambda db, counts, project_id, folder_id: cleanup_tasks._purge_project(db, project_id, counts))
    assert reached == in_id_order


def test_purging_a_folder_takes_its_assets_in_id_order(ready_race):
    from apps.api.tasks import cleanup_tasks

    reached, in_id_order = _collector_case(
        ready_race, None,
        lambda db, counts, project_id, folder_id: cleanup_tasks._purge_folder(db, folder_id, counts))
    assert reached == in_id_order


def test_the_collector_takes_aged_assets_in_id_order(ready_race):
    """Assets past the window as roots of their own. Other aged rows in the
    database are purged too, on a session that is rolled back."""
    from apps.api.tasks import cleanup_tasks

    with patch.object(cleanup_tasks, "_retention_days", return_value=30):
        reached, in_id_order = _collector_case(
            ready_race, _age_both,
            lambda db, counts, project_id, folder_id: cleanup_tasks._purge_soft_deleted(db, counts))
    assert reached == in_id_order


# ── projects: the admin trash restore against Empty trash ────────────────────
#
# *Empty trash* takes its project roots in id order as well. The admin trash
# restore wrote its projects with one `UPDATE ... WHERE id IN`, in its plan's
# order (the heap's here), so the two met them in opposite orders.

def test_the_admin_trash_restore_and_emptying_the_trash_take_projects_in_id_order():
    from apps.api.models.project import Project, ProjectType
    from apps.api.models.user import User
    from apps.api.services import admin_panel
    from apps.api.tests.test_current_version import _race_engine

    eng = _race_engine()
    with _SASession(bind=eng) as s:
        user = User(id=uuid.uuid4(), email=f"race-{uuid.uuid4().hex[:8]}@example.test", name="Race")
        s.add(user)
        s.commit()
        user_id = user.id
    made = []
    try:
        # Two trashed projects, the higher id ahead in the heap.
        for _ in range(30):
            lo, hi = sorted((uuid.uuid4(), uuid.uuid4()))
            for pid in (hi, lo):
                with _SASession(bind=eng) as s:
                    s.add(Project(id=pid, name="race", project_type=ProjectType.team,
                                  created_by=user_id, deleted_at=datetime.now(timezone.utc)))
                    s.commit()
            made += [lo, hi]
            with _SASession(bind=eng) as s:
                if [i for (i,) in s.execute(
                        text("SELECT id FROM projects WHERE id = ANY(:ids) ORDER BY ctid"),
                        {"ids": [lo, hi]})] == [hi, lo]:
                    break
        else:
            pytest.fail("no pair of projects came out with the higher id first in the heap")

        holder, restorer, purger = (Session(bind=eng, autoflush=False) for _ in range(3))
        outcome = {}

        def run(key, party, session):
            try:
                outcome[key] = party(session)
                session.commit()
            except Exception as exc:  # what a deadlock does to a request
                session.rollback()
                outcome[key] = type(getattr(exc, "orig", exc)).__name__

        def restore(session):
            return admin_panel.restore(session, [lo, hi], [], [])["restored_projects"]

        def empty_trash(session):
            targets = admin_panel.trash_purge_targets(session, [lo, hi], [], [], False)
            return admin_panel.purge_from_trash(
                session, targets, session.get(User, user_id))["purged_projects"]

        try:
            # A third party writing P_hi's row, not committed yet.
            holder.execute(text("SELECT id FROM projects WHERE id = :i FOR NO KEY UPDATE"), {"i": hi})
            restore_pid = restorer.execute(text("SELECT pg_backend_pid()")).scalar()
            purge_pid = purger.execute(text("SELECT pg_backend_pid()")).scalar()
            first = threading.Thread(target=run, args=("restore", restore, restorer))
            first.start()
            assert _waits_on_a_lock(eng, restore_pid), f"the restore did not wait: {outcome}"
            second = threading.Thread(target=run, args=("purge", empty_trash, purger))
            second.start()
            assert _waits_on_a_lock(eng, purge_pid), f"the purge did not wait: {outcome}"
            holder.rollback()
            first.join(30); second.join(30)
            assert not first.is_alive() and not second.is_alive()
        finally:
            for s in (holder, restorer, purger):
                s.rollback()
                s.close()
        # The restore came first; the purge found both back in use and skipped them.
        assert outcome == {"restore": 2, "purge": 0}
    finally:
        with _SASession(bind=eng) as s:
            s.execute(text("DELETE FROM activity_logs WHERE user_id = :u"), {"u": user_id})
            s.execute(text("DELETE FROM projects WHERE id = ANY(:ids)"), {"ids": made})
            s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
            s.commit()
        eng.dispose()
