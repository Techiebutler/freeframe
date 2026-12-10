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

Assets come before their versions, as in the sweep and the Storage page.

The rule is id order, and this helper is one way to keep it. Where assets are
taken one at a time instead, each with a check of its own under the lock,
the loop goes in id order: *Empty trash* and *Delete permanently* sort their
roots by id (`admin_panel.purge_from_trash`), and the retention collector's
scans are ordered by id (`tasks/cleanup_tasks`). Those take `FOR UPDATE`,
which conflicts with this lock as much as with itself, so only the order
keeps them apart. Postgres orders a `uuid` byte by byte, as Python does.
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
    meanwhile) is locked in the write's order too. Nothing pending is flushed first, so no row is written
    ahead of these locks. Returns the ids locked.
    """
    with db.no_autoflush:
        return [
            asset_id for (asset_id,) in db.query(Asset.id)
            .filter(*criteria)
            .order_by(Asset.id)
            .with_for_update(key_share=True)
            .all()
        ]
