"""The engine survives a dropped connection, and forked workers don't share one.

- pool_pre_ping: a pooled connection the server has closed (database restart,
  idle timeout on a proxy) is replaced at checkout instead of failing the
  request that draws it.
- worker_process_init: each Celery prefork child drops the connections it
  inherited from the parent, without closing them, so no two processes write
  to the same socket.
"""
from unittest.mock import patch

from celery.signals import worker_process_init

from apps.api.database import engine
from apps.api.tasks import celery_app as celery_app_module


def test_the_engine_pings_a_pooled_connection_before_using_it():
    assert engine.pool._pre_ping is True


def test_a_forked_worker_drops_the_inherited_pool_without_closing_it():
    handler = celery_app_module._reset_db_pool_after_fork
    assert handler in [ref() for _, ref in worker_process_init.receivers]

    with patch.object(engine, "dispose") as dispose:
        worker_process_init.send(sender=None)

    dispose.assert_called_once_with(close=False)
