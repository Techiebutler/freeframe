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
"""
import threading
import uuid
from datetime import datetime, timezone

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


def _index_order(engine, folder_id):
    """The order an index scan of `ix_assets_folder_id` meets the folder's
    assets. Not the same as the heap's: a rewrite that leaves the indexed
    columns alone (HOT) moves the tuple and keeps the index entry."""
    with engine.connect() as c:
        c.execute(text("SET enable_seqscan = off"))
        c.execute(text("SET enable_bitmapscan = off"))
        plan = " ".join(r[0] for r in c.execute(
            text("EXPLAIN SELECT id FROM assets WHERE folder_id = :f"), {"f": folder_id}))
        assert "ix_assets_folder_id" in plan, plan
        ids = [i for (i,) in c.execute(
            text("SELECT id FROM assets WHERE folder_id = :f"), {"f": folder_id})]
        c.rollback()
        return ids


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
    and in `ix_assets_folder_id`, after `setup` has run.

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
        if _heap_order(race.engine, want) == want and _index_order(race.engine, folder_id) == want:
            return folder_id, lo, hi
        _drop_folder(race, folder_id)
        race.drop_assets([a.asset, b.asset])
    pytest.fail("no layout met the higher id first in the heap and in the folder index")


def _race(race, door, hold, setup=None):
    """Hold B, start `door` and see it wait, start the sweep and see it wait,
    release B. Returns what each answered, a database error included, and
    the state afterwards."""
    folder_id, lo, hi = _layout(race, setup)
    holder = Session(bind=race.engine, autoflush=False)
    # As SessionLocal. Each keeps one connection until it commits, so the
    # pids read here are the ones that wait.
    doer = Session(bind=race.engine, autoflush=False)
    sweeper = Session(bind=race.engine, autoflush=False)
    outcome = {}

    def run_door():
        try:
            outcome["door"] = door(doer, lo, hi, folder_id)
        except Exception as exc:  # what a deadlock does to the request
            doer.rollback()
            outcome["door"] = type(getattr(exc, "orig", exc)).__name__

    try:
        release = hold(holder, hi)
        door_pid = doer.execute(text("SELECT pg_backend_pid()")).scalar()
        sweep_pid = sweeper.execute(text("SELECT pg_backend_pid()")).scalar()
        door_thread = threading.Thread(target=run_door)
        door_thread.start()
        assert _waits_on_a_lock(race.engine, door_pid), f"the door did not wait: {outcome}"
        sweep_thread = threading.Thread(target=lambda: outcome.setdefault(
            "sweep", _ready_step("sweep", sweeper, lo)))
        sweep_thread.start()
        assert _waits_on_a_lock(race.engine, sweep_pid), f"the sweep did not wait: {outcome}"
        release()
        door_thread.join(30); sweep_thread.join(30)
        assert not door_thread.is_alive() and not sweep_thread.is_alive()
        return outcome, _state(race, lo, hi)
    finally:
        for s in (holder, doer, sweeper):
            s.rollback()
            s.close()
        _drop_folder(race, folder_id)
        race.drop_assets([lo.asset, hi.asset])


def _state(race, lo, hi):
    """For A and B: v3's status and whether the asset is in the trash."""
    from apps.api.models.asset import Asset, AssetVersion

    with _SASession(bind=race.engine) as s:
        return [(s.get(AssetVersion, x.v3).processing_status.value,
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
