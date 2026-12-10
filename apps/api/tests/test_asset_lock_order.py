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


# ── the admin trash restore first, Empty trash second ────────────────────────
#
# The other way round from the cases above. The restore locks both assets in
# one statement (`lock_assets`), so it holds A while it waits for the holder on
# B, and the purge, which takes its roots in id order, queues behind it for A
# instead of taking A and then wanting B. This is the case that depends on the
# helper's own ORDER BY: without it the statement takes the rows in its plan's
# order, which `_layout` makes B first, and with it reversed B comes first too.

def test_the_admin_trash_restore_and_then_emptying_the_trash_do_not_deadlock(ready_race):
    outcome, state = _race(ready_race, _admin_restore_higher_first, _hold_with_ready,
                           _trash_both_done, then=("purge", _empty_trash_higher_first))
    # The restore came first: both back in use, and the purge skipped them.
    assert outcome == {"door": 2, "purge": 0}
    assert state == [("ready", False), ("ready", False)]


# ── what the admin trash restore leaves alone ────────────────────────────────
#
# The restore refuses a row whose parent is in the trash (`blocked_by_parent`)
# and writes nothing to it, so it has no reason to lock it. Locking it anyway
# puts it in the restore's id order while *Empty trash* reaches it later, in a
# trashed project's cascade, after its own roots: the purge holds a root and
# wants that row while the restore holds the row and wants the root.

def _waits_or_finishes(engine, pid, thread, timeout=5.0):
    """Whether `thread`, on backend `pid`, comes to wait on a lock or ends."""
    import time

    with engine.connect() as conn:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not thread.is_alive():
                return True
            if conn.execute(text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :p"),
                            {"p": pid}).scalar() == "Lock":
                return True
            time.sleep(0.02)
    return False


def _locked(engine, table, row_id):
    """Whether another transaction holds `row_id` of `table` (a NOWAIT lock
    attempt fails)."""
    from sqlalchemy.exc import OperationalError

    with engine.connect() as conn:
        try:
            conn.execute(text(f"SELECT id FROM {table} WHERE id = :i FOR UPDATE NOWAIT"),
                         {"i": row_id})
            return False
        except OperationalError as exc:
            assert type(exc.orig).__name__ == "LockNotAvailable", exc
            return True
        finally:
            conn.rollback()


def _in_a_trashed_project(race, moved):
    """A trashed project, with the asset `moved` taken into it. Returns its
    id and a function that puts the asset back and removes the project."""
    from apps.api.models.asset import Asset
    from apps.api.models.project import Project, ProjectType

    with _SASession(bind=race.engine) as s:
        home = s.get(Asset, moved.asset).project_id
        project_id = uuid.uuid4()
        s.add(Project(id=project_id, name="trashed", project_type=ProjectType.team,
                      created_by=moved.user))
        s.flush()
        s.execute(update(Asset).where(Asset.id == moved.asset).values(project_id=project_id))
        s.execute(update(Project).where(Project.id == project_id)
                  .values(deleted_at=datetime.now(timezone.utc)))
        s.commit()

    def undo():
        with _SASession(bind=race.engine) as s:
            s.execute(update(Asset).where(Asset.id == moved.asset).values(project_id=home))
            s.execute(text("DELETE FROM activity_logs WHERE project_id = :p"), {"p": project_id})
            s.execute(text("DELETE FROM projects WHERE id = :p"), {"p": project_id})
            s.commit()
    return project_id, undo


def _trash_assets(race, *assets):
    from apps.api.models.asset import Asset

    with _SASession(bind=race.engine) as s:
        s.execute(update(Asset).where(Asset.id.in_([a.asset for a in assets]))
                  .values(deleted_at=datetime.now(timezone.utc)))
        s.commit()


def _trash_versions(race, *version_ids):
    from apps.api.models.asset import AssetVersion

    with _SASession(bind=race.engine) as s:
        s.execute(update(AssetVersion).where(AssetVersion.id.in_(version_ids))
                  .values(deleted_at=datetime.now(timezone.utc)))
        s.commit()


def _two_assets(race):
    a, b = race.add_asset(), race.add_asset()
    return sorted((a, b), key=lambda x: x.asset)


def _restore_then_purge(race, hold, restore, purge):
    """Hold a row with `hold`, start `restore` and let it wait or finish,
    start `purge` and see it wait, release the row. Returns what each
    answered, a database error included."""
    holder = Session(bind=race.engine, autoflush=False)
    restorer = Session(bind=race.engine, autoflush=False)
    purger = Session(bind=race.engine, autoflush=False)
    outcome = {}

    def run(key, party, session):
        try:
            outcome[key] = party(session)
            session.commit()
        except Exception as exc:  # what a deadlock does to a request
            session.rollback()
            outcome[key] = type(getattr(exc, "orig", exc)).__name__

    try:
        hold(holder)
        restore_pid = restorer.execute(text("SELECT pg_backend_pid()")).scalar()
        purge_pid = purger.execute(text("SELECT pg_backend_pid()")).scalar()
        first = threading.Thread(target=run, args=("restore", restore, restorer))
        first.start()
        assert _waits_or_finishes(race.engine, restore_pid, first), outcome
        second = threading.Thread(target=run, args=("purge", purge, purger))
        second.start()
        assert _waits_on_a_lock(race.engine, purge_pid), f"the purge did not wait: {outcome}"
        holder.rollback()
        first.join(30); second.join(30)
        assert not first.is_alive() and not second.is_alive()
        return outcome
    finally:
        for s in (holder, restorer, purger):
            s.rollback()
            s.close()


def test_the_admin_trash_restore_does_not_lock_an_asset_in_a_trashed_project(ready_race):
    """X, the lower id, is in the trash inside a trashed project P; Y is in
    the trash in a live one. The restore names both and can bring back Y
    only. It locks Y and not X."""
    from apps.api.services import admin_panel

    race = ready_race
    x, y = _two_assets(race)
    project_id, undo = _in_a_trashed_project(race, x)
    try:
        _trash_assets(race, x, y)
        with Session(bind=race.engine, autoflush=False) as s:
            try:
                result = admin_panel.restore(s, [], [y.asset, x.asset], [])
                assert (result["restored_assets"], result["blocked_by_parent"]) == (1, [str(x.asset)])
                assert not _locked(race.engine, "assets", x.asset)
                assert _locked(race.engine, "assets", y.asset)
            finally:
                s.rollback()
    finally:
        undo()
        race.drop_assets([x.asset, y.asset])


def test_the_admin_trash_restore_and_emptying_a_trashed_project_do_not_deadlock(ready_race):
    """*Empty trash* on P and on Y, the restore on X and Y, X held by a
    transcode finishing. The purge locks P, then Y as a root, then reaches X
    in P's cascade. Before the fix the restore held X, in id order, and
    wanted Y."""
    from apps.api.models.user import User
    from apps.api.services import admin_panel

    race = ready_race
    x, y = _two_assets(race)
    project_id, undo = _in_a_trashed_project(race, x)
    try:
        _trash_assets(race, x, y)
        _ready_v3(race, x, y)

        def restore(session):
            result = admin_panel.restore(session, [], [y.asset, x.asset], [])
            return result["restored_assets"], result["blocked_by_parent"]

        def purge(session):
            targets = admin_panel.trash_purge_targets(session, [project_id], [y.asset], [], False)
            result = admin_panel.purge_from_trash(session, targets, session.get(User, x.user))
            return result["purged_projects"], result["purged_assets"]

        outcome = _restore_then_purge(race, lambda h: _hold_with_ready(h, x), restore, purge)
        # The restore brought Y back and left X; the purge removed P with X
        # and found Y back in use.
        assert outcome == {"restore": (1, [str(x.asset)]), "purge": (1, 1)}
    finally:
        undo()
        race.drop_assets([x.asset, y.asset])


def _versions_across_a_trashed_project(race):
    """Two assets, one moved into a trashed project, and a trashed version
    of each: VX in the trashed project and VY in a live one, VX the lower
    id. Returns (VX, VY, the trashed project's id, the user, undo)."""
    a, b = race.add_asset(), race.add_asset()
    # Some version of one asset is lower than some version of the other.
    if min(a.v1, a.v2) > max(b.v1, b.v2):
        a, b = b, a
    vx = min(a.v1, a.v2)
    vy = next(v for v in (b.v1, b.v2) if v > vx)
    project_id, undo_project = _in_a_trashed_project(race, a)
    _trash_versions(race, vx, vy)

    def undo():
        undo_project()
        race.drop_assets([a.asset, b.asset])
    return vx, vy, project_id, a.user, undo


def test_the_admin_trash_restore_does_not_lock_a_version_in_a_trashed_project(ready_race):
    """Nor, for the version it does lock, that version's asset or project:
    the assets were taken before, in their own order, and a version's asset
    taken in the versions' order closes a cycle with any door that takes
    assets in id order."""
    from apps.api.models.asset import Asset, AssetVersion
    from apps.api.services import admin_panel

    race = ready_race
    vx, vy, project_id, user_id, undo = _versions_across_a_trashed_project(race)
    try:
        with _SASession(bind=race.engine) as s:
            vy_asset = s.get(AssetVersion, vy).asset_id
            vy_project = s.get(Asset, vy_asset).project_id
        with Session(bind=race.engine, autoflush=False) as s:
            try:
                result = admin_panel.restore(s, [], [], [vy, vx])
                assert (result["restored_versions"], result["blocked_by_parent"]) == (1, [str(vx)])
                assert not _locked(race.engine, "asset_versions", vx)
                assert _locked(race.engine, "asset_versions", vy)
                assert not _locked(race.engine, "assets", vy_asset)
                assert not _locked(race.engine, "projects", vy_project)
            finally:
                s.rollback()
    finally:
        undo()


def test_the_admin_trash_restore_and_emptying_a_trashed_project_do_not_deadlock_on_versions(ready_race):
    """The same with versions: *Empty trash* on P and on VY, the restore on
    VX and VY, VX held. The purge locks P and VY as roots and reaches VX in
    P's cascade."""
    from apps.api.models.user import User
    from apps.api.services import admin_panel

    race = ready_race
    vx, vy, project_id, user_id, undo = _versions_across_a_trashed_project(race)
    try:
        def restore(session):
            result = admin_panel.restore(session, [], [], [vy, vx])
            return result["restored_versions"], result["blocked_by_parent"]

        def purge(session):
            targets = admin_panel.trash_purge_targets(session, [project_id], [], [vy], False)
            result = admin_panel.purge_from_trash(session, targets, session.get(User, user_id))
            return result["purged_projects"], result["purged_versions"]

        def hold(holder):
            holder.execute(text("SELECT id FROM asset_versions WHERE id = :i FOR NO KEY UPDATE"),
                           {"i": vx})

        outcome = _restore_then_purge(race, hold, restore, purge)
        # P's cascade removed its asset's three versions, VX among them.
        assert outcome == {"restore": (1, [str(vx)]), "purge": (1, 3)}
    finally:
        undo()


def test_the_admin_trash_restore_takes_versions_in_id_order(ready_race):
    """Two trashed versions of one live asset, V_lo held by a third party
    writing it. *Empty trash* on both goes first and waits for V_lo; the
    restore of both, named higher first, comes second. The restore wrote
    them one by one in the request's order: it took V_hi and waited for
    V_lo, and the purge, given V_lo, wanted V_hi."""
    from apps.api.models.user import User
    from apps.api.services import admin_panel

    race = ready_race
    a = race.add_asset()
    lo, hi = sorted((a.v1, a.v2))
    try:
        _trash_versions(race, lo, hi)
        holder = Session(bind=race.engine, autoflush=False)
        purger = Session(bind=race.engine, autoflush=False)
        restorer = Session(bind=race.engine, autoflush=False)
        outcome = {}

        def run(key, party, session):
            try:
                outcome[key] = party(session)
                session.commit()
            except Exception as exc:  # what a deadlock does to a request
                session.rollback()
                outcome[key] = type(getattr(exc, "orig", exc)).__name__

        def purge(session):
            targets = admin_panel.trash_purge_targets(session, [], [], [lo, hi], False)
            return admin_panel.purge_from_trash(
                session, targets, session.get(User, a.user))["purged_versions"]

        def restore(session):
            return admin_panel.restore(session, [], [], [hi, lo])["restored_versions"]

        try:
            holder.execute(text("SELECT id FROM asset_versions WHERE id = :i FOR NO KEY UPDATE"),
                           {"i": lo})
            purge_pid = purger.execute(text("SELECT pg_backend_pid()")).scalar()
            restore_pid = restorer.execute(text("SELECT pg_backend_pid()")).scalar()
            first = threading.Thread(target=run, args=("purge", purge, purger))
            first.start()
            assert _waits_on_a_lock(race.engine, purge_pid), f"the purge did not wait: {outcome}"
            second = threading.Thread(target=run, args=("restore", restore, restorer))
            second.start()
            assert _waits_on_a_lock(race.engine, restore_pid), f"the restore did not wait: {outcome}"
            holder.rollback()
            first.join(30); second.join(30)
            assert not first.is_alive() and not second.is_alive()
        finally:
            for s in (holder, purger, restorer):
                s.rollback()
                s.close()
        # The purge came first and removed both; the restore found nothing.
        assert outcome == {"purge": 2, "restore": 0}
    finally:
        race.drop_assets([a.asset])


# ── a purged project's assets before their versions ──────────────────────────

def test_purging_a_project_locks_its_assets_before_any_version(ready_race):
    """The cascade deletes an asset's versions before the asset itself, and
    deleting the asset's current version writes the asset's row (`ON DELETE
    SET NULL`). So the project's assets are all locked, in id order, before
    the first version is touched, as every other door takes assets before
    their versions."""
    from apps.api.models.asset import Asset
    from apps.api.tasks import cleanup_tasks

    race = ready_race
    lo, hi = _two_assets(race)
    with _SASession(bind=race.engine) as s:
        home = s.get(Asset, hi.asset).project_id
    project_id, undo = _in_a_trashed_project(race, lo)
    try:
        with _SASession(bind=race.engine) as s:
            s.execute(update(Asset).where(Asset.id == hi.asset).values(project_id=project_id))
            s.commit()
        seen = []
        purge_version = cleanup_tasks._purge_version

        def first_version(db, version_id, counts):
            if not seen:
                seen.append([_locked(race.engine, "assets", x.asset) for x in (lo, hi)])
            purge_version(db, version_id, counts)

        with Session(bind=race.engine, autoflush=False) as s, \
                patch.object(cleanup_tasks, "_purge_version", first_version):
            try:
                cleanup_tasks._purge_project(
                    s, project_id, cleanup_tasks.PurgeCounts(retention_days=30, deferred=[]))
            finally:
                s.rollback()
        assert seen == [[True, True]]
    finally:
        with _SASession(bind=race.engine) as s:
            s.execute(update(Asset).where(Asset.id == hi.asset).values(project_id=home))
            s.commit()
        undo()
        race.drop_assets([lo.asset, hi.asset])
