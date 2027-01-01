"""Taking several assets' rows at once, in the one order every door uses.

Two transactions that each lock two assets deadlock when they take them in
opposite orders: each holds the row the other wants next. Postgres then
cancels one of them, which is a 500 for a request and a rolled-back pass for
the hourly stuck-processing sweep. An `UPDATE assets ... WHERE folder_id IN`
locks rows in whatever order its plan meets them (an index on `folder_id`,
or the heap), which is not the order of their ids and changes with the
table's size.

So any statement that writes more than one asset takes their rows here
first, in id order, in one statement. Two doors that both do can only queue
behind each other. The lock is FOR NO KEY UPDATE (`key_share`), the one an
UPDATE of a column that is not a key takes anyway, so it adds no wait the
write would not have had: inserts naming the asset (a comment, a new
version) take only FOR KEY SHARE and pass.

The convention, as the code keeps it:

* Projects, then assets, then versions. Where one statement or one loop
  takes several rows of one table, it takes them in id order. Postgres
  orders a `uuid` byte by byte, as Python does. A purge's cascades are the
  exception, below.
* Doors that write several assets take them here, in one statement: trashing
  and restoring a folder (`routers/folders`), the Storage page's delete
  (`admin_panel.check_gate`), the admin trash restore (`admin_panel.restore`)
  and the sweeps for stuck and for dead transcodes (`tasks/cleanup_tasks`).
  The sweeps and the Storage page then write versions, after the assets.
* The admin trash restore locks nothing it refuses (a trashed project, or
  for a version a trashed asset). Its projects in id order; then its assets
  whose project is live as the transaction sees it (the projects it just
  restored included); then, after writing those, its versions whose asset
  and project are live, in id order, FOR NO KEY UPDATE of the versions
  alone. The restore rule (`services/restore_rules`) may still leave a
  locked row in the trash.
* *Empty trash* and *Delete permanently* (`admin_panel.purge_from_trash`)
  lock their roots one at a time, `FOR UPDATE`: the projects in id order,
  then the assets, then the versions, each in id order, and then cascade.
  The retention collector goes table by table (projects, folders, assets,
  versions, ...), its scans ordered by id, and cascades each root as soon as
  it has locked it. `FOR UPDATE` conflicts with the lock here as much as
  with itself, so only the order keeps them apart.
* A cascade deletes an asset's versions before the asset's row, and
  deleting its current version writes that row too (`ON DELETE SET NULL`).
  A folder's cascade locks each asset, in id order, before that asset's
  versions (`_purge_folder`), and an asset root is already locked. A
  version root writes no asset row: a trashed version is not its asset's
  current version, since only a ready version can be set as current and the
  doors that trash one clear it (`end_current_version`).
* The exception: a project's cascade takes its assets in id order but does
  not lock them first (`_purge_project`), so it deletes a version before it
  writes, or locks, the version's asset row. That is the order of the upload
  reaper (`_reap_stale_uploads`), which soft-deletes stale versions, flushes,
  and writes their asset only at its commit, when it strips one left with no
  live version (`_strip_asset_with_no_versions`). It strips only an asset
  not itself in the trash, and under a trashed parent that means one in a
  trashed project: trashing an asset or a folder stamps the asset, trashing
  a project stamps only the project. Locking the project's assets first
  deadlocked with the reaper (reproduced): the cascade held the asset and
  wanted a version the reaper had written, and the reaper wanted the asset.
  For one asset, the cascade now queues behind the reaper. With several, the
  orders still differ (see the third case below).

A purge is not one id order across the whole pass. *Empty trash* locks
every root before any cascade, so an asset it reaches in a trashed project's
cascade is locked after its asset roots, whatever the ids; the collector
cascades each project before it scans the next table. What keeps the other
doors out of a cycle there: the restore locks nothing it refuses (a trashed
project, or for a version a trashed asset), and a project it brings back it
locks first, at the project level, where the purge waits for it. The folder
doors work in live projects only. The sweep takes only assets with a version
stuck in processing, and *Empty trash* refuses a selection with a version
still being written (`_still_being_written`), a check made before its locks.

Three cases are not fixed, all as they are on main (each reproduced there):

* The retention collector against the stuck-processing sweep, across two
  trashed projects: the collector holds an asset in one project's cascade
  and reaches the other project's assets later, while the sweep has locked
  assets of both in id order. Barely reachable: the sweep marks a version
  stuck under a trashed parent failed within `STUCK_PROCESSING_TIMEOUT_HOURS`
  (6 by default), after which it no longer takes that asset, and the
  collector reaches only projects trashed longer than the retention window
  (30 days by default).
* The Storage page deleting a version of a live asset in a trashed project
  while *Empty trash* or the collector cascades that project. The Storage
  page holds no purge root, but it locks the asset and then writes the
  version, while the cascade deletes the version and then writes the asset.
  Locking the project's assets first would close this one and open the cycle
  with the reaper above. Barely reachable: the Storage page lists the files
  of live projects only, so this takes a page opened before the project was
  trashed, or a direct API call.
* The upload reaper against a purge that reaches two or more assets with a
  stale upload each (*Empty trash* or *Delete permanently* on a trashed
  project or on several trashed files, or the collector). The reaper writes
  all its versions first, in version id order, and their assets at its
  commit; the purge goes asset by asset, in asset id order here and in plan
  order on main, so either can deadlock depending on how the ids fall.
  Barely reachable: it needs two uploads abandoned past the reaper's window
  inside the purged set, purged during an hourly reaper pass. In our runs the
  reaper was the one cancelled, and its pass runs again at the next beat.
"""
import uuid

from sqlalchemy.orm import Session

from ..models.asset import Asset


def lock_assets(db: Session, *criteria) -> list[uuid.UUID]:
    """Lock the assets matching `criteria` in id order, until the caller commits.

    Give the criteria of the write that follows, or wider ones: a row the
    write reaches that was not locked here is locked in the write's own
    order. Wider criteria do not close that entirely: this is one statement
    and the write another, each with its own snapshot under READ COMMITTED,
    so a row that comes to match in between (an asset moved into the folder
    meanwhile) is locked in the write's order too. Nothing pending is
    flushed first, so no row is written ahead of these locks. Returns the
    ids locked.
    """
    with db.no_autoflush:
        return [
            asset_id for (asset_id,) in db.query(Asset.id)
            .filter(*criteria)
            .order_by(Asset.id)
            .with_for_update(key_share=True)
            .all()
        ]
