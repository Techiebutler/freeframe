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
  and the stuck-processing sweep (`tasks/cleanup_tasks`). The sweep and the
  Storage page then write versions, after the assets.
* The admin trash restore locks nothing under a trashed parent, which it
  refuses anyway. Its projects in id order; then its assets whose project is
  live as the transaction sees it (the projects it just restored included);
  then, after writing those, its versions whose asset and project are live,
  in id order, FOR NO KEY UPDATE of the versions alone. The restore rule
  (`services/restore_rules`) may still leave a locked row in the trash.
* *Empty trash* and *Delete permanently* (`admin_panel.purge_from_trash`)
  lock their roots one at a time, `FOR UPDATE`: the projects in id order,
  then the assets, then the versions, each in id order, and then cascade.
  The retention collector goes table by table (projects, folders, assets,
  versions, ...), its scans ordered by id, and cascades each root as soon as
  it has locked it. `FOR UPDATE` conflicts with the lock here as much as
  with itself, so only the order keeps them apart.
* In a cascade an asset is locked before its versions. A project's cascade
  locks all of its assets in id order before it touches a version
  (`_purge_project`); a folder's locks each asset, in id order, before that
  asset's versions (`_purge_folder`); an asset root is already locked. This
  matters because the cascade deletes an asset's versions before the asset,
  and deleting its current version writes the asset's row (`ON DELETE SET
  NULL`). A version root writes no asset row: a trashed version is not its
  asset's current version, since only a ready version can be set as current
  and the doors that trash one clear it (`end_current_version`).

A purge is not one id order across the whole pass. *Empty trash* locks
every root before any cascade, so an asset it reaches in a trashed project's
cascade is locked after its asset roots, whatever the ids; the collector
cascades each project before it scans the next table. What keeps the other
doors out of a cycle there: the restore locks nothing under a trashed
parent, and a project it brings back it locks first, at the project level,
where the purge waits for it. The folder doors work in live projects only.
The Storage page can take a live asset in a trashed project, but it takes
and writes live rows only, none of which is a purge's root, so it holds
nothing the purge has locked before the cascade. The sweep takes only
assets with a version stuck in processing, and *Empty trash* refuses a
selection with a version still being written (`_still_being_written`), a
check made before its locks.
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
