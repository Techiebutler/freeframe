"""The Celery task behind watched folders: one scan-and-import pass for every project.

`scan_watched_folders` is scheduled by beat on the `maintenance` queue, so it runs in the
`maintenance_worker` container, the one that has the media root mounted next to the API. It does
nothing, and costs next to nothing, while no media root is mounted or the feature is off.
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import text

from .celery_app import celery_app
from ..config import settings
from ..database import engine
from ..services import media_import, media_source

log = logging.getLogger("celery.media_import")

#: Serializes the passes (pg advisory lock space; 5477651 is the retention purge and 5477652
#: the storage backfill). Beat can queue a run while the previous one is still going, and two
#: passes would scan the same folders and send the same files.
IMPORT_ADVISORY_LOCK_KEY = 5477653

# A pass is bounded by `MEDIA_IMPORT_SLICE_SECONDS` between files, and then has the scan it was
# in, the part it was sending and the assembling of the object left to finish, so the limits
# leave room for all of that. They are there for a call that hangs, which would otherwise take
# the one slot of the maintenance worker for good.
SOFT_TIME_LIMIT_SECONDS = int(settings.media_import_slice_seconds) * 2 + 2400
HARD_TIME_LIMIT_SECONDS = SOFT_TIME_LIMIT_SECONDS + 300


@celery_app.task(
    name="scan_watched_folders",
    soft_time_limit=SOFT_TIME_LIMIT_SECONDS,
    time_limit=HARD_TIME_LIMIT_SECONDS,
)
def scan_watched_folders() -> dict:
    """Scan the due watched folders and import what they hold, then stop at the slice.

    Idempotent and resumable: the import ledger is the memory, so a pass that is killed, or
    that runs out of time in the middle of a large file, is continued by the next one from
    what is stored. One pass at a time: a run that finds another holding the lock returns.
    """
    if not settings.media_import_enabled:
        return {"skipped": "disabled"}
    if not media_source.root_available():
        return {"skipped": "not_mounted"}

    # The lock lives on a connection of its own, in autocommit so that it holds no transaction
    # open for the length of the pass. A session-scoped lock belongs to the Postgres backend
    # that took it, and the pass's sessions come and go from the pool.
    lock_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    got_lock = False
    try:
        got_lock = bool(lock_conn.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": IMPORT_ADVISORY_LOCK_KEY},
        ).scalar())
        if not got_lock:
            log.info("watched folder import: another pass holds the advisory lock; skipping")
            return {"skipped": "busy"}
        try:
            stats = media_import.run_pass()
        except SoftTimeLimitExceeded:
            log.warning("watched folder import: the pass hit its time limit; the next one "
                        "carries on from what is stored")
            return {"stopped": "time_limit"}
        result = stats.as_dict()
        if any(result.values()):
            log.info("watched folder import: %s", result)
        return result
    finally:
        if got_lock:
            try:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:k)"), {"k": IMPORT_ADVISORY_LOCK_KEY},
                )
            except Exception as exc:  # pragma: no cover - the connection is ours alone
                # A backend that could not unlock is closed rather than pooled, which frees it.
                log.warning("watched folder import: could not release the advisory lock: %s", exc)
                lock_conn.invalidate()
        lock_conn.close()
