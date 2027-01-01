"""Which transcodes are running right now, so one whose worker died is found.

A worker that is killed (a restart, an out-of-memory kill, a power cut) leaves
its version at `processing` with nothing behind it. From the database that looks
the same as a long transcode, so the hourly sweep has to wait longer than the
longest one can take. A run therefore keeps two keys in Redis, next to the
sweep's attempt counter, so this needs no migration:

- `alive`, which expires by itself unless the run renews it, and
- `run`, which the run removes when it finishes or fails.

`run` without `alive` is a run that died. A version still waiting in the queue
has neither, and one whose run ended has neither.

Everything here is best effort: without Redis a transcode still runs, and the
hourly sweep still finds a stuck one.
"""
import logging
import threading
import uuid

from .redis_service import get_redis

log = logging.getLogger("celery.transcode")

BEAT_SECONDS = 30
# Three beats missed. One slow moment of Redis is not a death.
ALIVE_SECONDS = 90
# A run has to look dead twice, this far apart. A host that was frozen (a
# suspended VM, a snapshot) wakes with every `alive` expired, and its runs need
# a moment to beat again.
CONFIRM_SECONDS = 60
# Long enough to outlast an outage, short enough not to pile up.
_KEEP_SECONDS = 7 * 24 * 3600
_SUSPECT_SECONDS = 3600

_ALIVE = "transcode_alive:"
_RUN = "transcode_run:"
_SUSPECT = "transcode_suspect:"


class Heartbeat:
    """Keeps one run of one version marked as alive until `stop`."""

    def __init__(self, version_id, run: str):
        self._version_id = version_id
        self._run = run
        self._ended = threading.Event()
        self._thread = threading.Thread(
            target=self._beat, name="transcode-heartbeat", daemon=True,
        )
        self._thread.start()

    def _beat(self) -> None:
        while not self._ended.wait(BEAT_SECONDS):
            try:
                self._renew()
            except Exception as exc:
                log.warning("heartbeat: missed one for version %s: %s", self._version_id, exc)

    def _renew(self) -> None:
        r = get_redis()
        # Another run's, once this one was silent for so long that it was
        # replaced: that run is the one to watch now.
        if r.get(f"{_ALIVE}{self._version_id}") in (None, self._run):
            # `run` as well: `start` may not have reached Redis, or Redis may
            # have come back without its data.
            r.set(f"{_RUN}{self._version_id}", self._run, ex=_KEEP_SECONDS)
            r.set(f"{_ALIVE}{self._version_id}", self._run, ex=ALIVE_SECONDS)

    def abandon(self) -> None:
        """Stop beating but leave the keys: the run did not end, its worker did."""
        self._ended.set()

    def stop(self) -> None:
        self._ended.set()
        # So a beat already on its way cannot land after the removal below.
        self._thread.join(timeout=10)
        try:
            r = get_redis()
            keys = (f"{_RUN}{self._version_id}", f"{_ALIVE}{self._version_id}")
            ours = [key for key in keys if r.get(key) == self._run]
            if ours:
                # In one command: `run` left alone would read as a death, and
                # `alive` left alone would turn the next attempt away.
                r.delete(*ours)
        except Exception as exc:
            log.warning("heartbeat: could not clear version %s: %s", self._version_id, exc)


def start(version_id) -> Heartbeat | None:
    """Begin a heartbeat for a run of `version_id`. None if another run of it is
    alive: the caller should leave the work to that one."""
    run = uuid.uuid4().hex
    try:
        r = get_redis()
        if not r.set(f"{_ALIVE}{version_id}", run, nx=True, ex=ALIVE_SECONDS):
            return None
        r.set(f"{_RUN}{version_id}", run, ex=_KEEP_SECONDS)
    except Exception as exc:
        # Not a reason to refuse the work.
        log.warning("heartbeat: could not start for version %s: %s", version_id, exc)
    return Heartbeat(version_id, run)


def is_dead(version_id) -> bool:
    """Whether the last run of this version died without ending. True from the
    second look on, until `forget`."""
    r = get_redis()
    suspect = f"{_SUSPECT}{version_id}"
    run = r.get(f"{_RUN}{version_id}")
    if run is None or r.exists(f"{_ALIVE}{version_id}"):
        r.delete(suspect)
        return False
    if r.get(suspect) != run:
        r.set(suspect, run, ex=_SUSPECT_SECONDS)
        return False
    return r.ttl(suspect) <= _SUSPECT_SECONDS - CONFIRM_SECONDS


def forget(version_id) -> None:
    """Drop what a dead run left, once a sweep has dealt with its version."""
    try:
        get_redis().delete(f"{_RUN}{version_id}", f"{_SUSPECT}{version_id}")
    except Exception as exc:
        log.warning("heartbeat: could not clear version %s: %s", version_id, exc)
