from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_process_init
from kombu import Queue
from kombu.exceptions import OperationalError


@worker_process_init.connect
def _reset_db_pool_after_fork(**_kwargs):
    """Give each prefork child its own database connections.

    The pool is created in the parent, and any connection it already holds is
    copied into every forked child, where two processes would then share one
    socket. dispose(close=False) drops the inherited connections without closing
    them (closing would tear down the parent's) so the child opens fresh ones.
    This is SQLAlchemy's documented pattern for multiprocessing.
    """
    try:
        from ..database import engine
    except ImportError:
        from database import engine
    engine.dispose(close=False)

try:
    from ..config import settings
except ImportError:
    from config import settings

celery_app = Celery(
    "freeframe",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=[
        "apps.api.tasks.transcode_tasks",
        "apps.api.tasks.watermark_tasks",
        "apps.api.tasks.reminder_tasks",
        "apps.api.tasks.email_tasks",
        "apps.api.tasks.cleanup_tasks",
        "apps.api.tasks.storage_tasks",
        "apps.api.tasks.webhook_tasks",
        "apps.api.tasks.media_import_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
    broker_connection_retry=True,
    broker_connection_max_retries=5,
    broker_pool_limit=0,  # Disable connection pooling in web process to avoid stale connections
    # Bound every broker socket call. Without this, a Redis that accepts the
    # connection but never answers (paused, network blackhole) hangs a publish
    # forever and holds one of the four dispatch threads below. A publish is one
    # LPUSH and a worker's BRPOP waits 1s, so 5s never fires on a live Redis.
    broker_transport_options={"socket_timeout": 5, "socket_connect_timeout": 5},
    # Define queues
    task_queues=(
        Queue("default"),
        Queue("transcoding"),
        Queue("email_high"),   # Magic codes, invites - immediate
        Queue("email_low"),    # Mentions, comments - can be delayed
        Queue("maintenance"),  # Housekeeping - long, I/O heavy, latency-insensitive
        Queue("webhooks"),     # Outgoing webhook deliveries - retried, can wait
    ),
    task_default_queue="default",
    # Route tasks to queues.
    #
    # NOTE: the housekeeping tasks below register under bare names
    # (@celery_app.task(name="reap_stale_uploads")), not dotted module paths,
    # so a glob like "apps.api.tasks.cleanup_tasks.*" would never match them.
    # Route them by their bare name. See test_celery_queue_topology.py.
    task_routes={
        "apps.api.tasks.transcode_tasks.*": {"queue": "transcoding"},
        "reap_stale_uploads": {"queue": "maintenance"},
        "send_due_date_reminders": {"queue": "maintenance"},
        "cleanup_soft_deleted": {"queue": "maintenance"},
        "requeue_stuck_processing": {"queue": "maintenance"},
        "sweep_orphan_s3": {"queue": "maintenance"},
        # A listing per unmeasured version: long, I/O heavy, latency-insensitive.
        "backfill_media_derived_size": {"queue": "maintenance"},
        # Reads the media root, which only the API and the maintenance worker mount.
        "scan_watched_folders": {"queue": "maintenance"},
        # Not housekeeping: this one is dispatched from a request handler and
        # is a full FFmpeg re-encode, so it belongs with the other transcoding
        # work rather than behind an hour-long bucket sweep.
        "apply_watermark": {"queue": "transcoding"},
        # Its own queue, consumed by the `webhook_worker` service alone, so a slow
        # or dead endpoint never holds a transcode, an email, or a housekeeping
        # slot and the queue can be scaled apart.
        "apps.api.tasks.webhook_tasks.*": {"queue": "webhooks"},
        "apps.api.tasks.email_tasks.send_magic_code_email": {"queue": "email_high"},
        "apps.api.tasks.email_tasks.send_invite_email": {"queue": "email_high"},
        "apps.api.tasks.email_tasks.send_mention_email": {"queue": "email_low"},
        "apps.api.tasks.email_tasks.send_comment_email": {"queue": "email_low"},
        "apps.api.tasks.email_tasks.send_assignment_email": {"queue": "email_low"},
        "apps.api.tasks.email_tasks.send_share_email": {"queue": "email_low"},
        "apps.api.tasks.email_tasks.send_approval_email": {"queue": "email_low"},
        "apps.api.tasks.email_tasks.send_project_added_email": {"queue": "email_low"},
    },
    # Rate limiting for email queues (SES limits)
    task_annotations={
        "apps.api.tasks.email_tasks.*": {"rate_limit": "10/s"},  # 10 emails per second
    },
)

celery_app.conf.beat_schedule = {
    "due-date-reminders": {
        "task": "send_due_date_reminders",
        "schedule": crontab(minute="0"),  # every hour
    },
    "reap-stale-uploads": {
        "task": "reap_stale_uploads",
        "schedule": crontab(minute="0"),  # every hour
    },
    "requeue-stuck-processing": {
        "task": "requeue_stuck_processing",
        "schedule": crontab(minute="30"),  # every hour, offset from the reaper
    },
    "cleanup-soft-deleted": {
        "task": "cleanup_soft_deleted",
        "schedule": crontab(minute=0, hour=3),  # daily at 03:00 UTC
    },
    "sweep-orphan-s3": {
        "task": "sweep_orphan_s3",
        "schedule": crontab(minute=0, hour=4, day_of_week=0),  # weekly, Sunday 04:00 UTC
    },
}

if settings.media_import_enabled:
    # Every few seconds, not hourly like the rest. A run that waits in the queue behind a
    # long one is dropped once it is stale, so a slow pass never leaves a backlog of them.
    celery_app.conf.beat_schedule["scan-watched-folders"] = {
        "task": "scan_watched_folders",
        "schedule": float(settings.media_import_scan_interval_seconds),
        "options": {"expires": max(60, 4 * settings.media_import_scan_interval_seconds)},
    }


import logging
from concurrent.futures import ThreadPoolExecutor

_task_logger = logging.getLogger("celery.dispatch")

# Bounded so a burst of dispatches doesn't open one thread (and, with
# broker_pool_limit=0, one broker connection) per call. concurrent.futures joins
# its workers at interpreter exit (even ones that inherited the daemon flag from
# a daemon caller thread), so a queued or in-flight dispatch is sent instead of
# being killed mid-send. The broker socket timeouts above bound each dispatch,
# so a hung Redis delays exit by those timeouts per queued dispatch rather than
# blocking it. The queue is unbounded on purpose; a caller on the request path
# must never block waiting for a slot.
_dispatch_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="celery-dispatch")


def _dispatch_task(task, args, kwargs):
    """Actually send the task to Celery broker (runs in background thread)."""
    # ignore_result: send_task_safe discards the AsyncResult, so nothing can read
    # the result. Without it Celery first SUBSCRIBEs to the result backend in case
    # the caller waits on one, and on an unresponsive Redis that call retries for
    # minutes (20 reconnects) before the publish is even attempted.
    try:
        task.apply_async(args=args, kwargs=kwargs, ignore_result=True)
    except (OperationalError, ConnectionError, OSError):
        try:
            with celery_app.producer_or_acquire() as producer:
                task.apply_async(args=args, kwargs=kwargs, producer=producer, ignore_result=True)
        except Exception:
            _task_logger.warning("Failed to dispatch task %s after retry", task.name)
    except Exception:
        _task_logger.warning("Failed to dispatch task %s", task.name)


def send_task_safe(task, *args, **kwargs):
    """Send a Celery task from a background thread so it never blocks the API response.

    Broker connections can take seconds (especially with pool_limit=0).
    This ensures the API returns immediately while the task is dispatched async
    on the shared, bounded dispatch pool.
    """
    _dispatch_executor.submit(_dispatch_task, task, args, kwargs)
