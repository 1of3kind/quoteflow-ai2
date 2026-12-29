"""The background worker must be able to load its Redis transport.

An unpinned kombu once resolved to a release that rejects our redis client,
so the worker crashed at startup while the API and test suite stayed green.
"""
from unittest.mock import patch


def test_worker_can_open_a_redis_channel():
    import redis
    from workers.celery_tasks import celery_app

    # Opening a channel runs kombu's redis version check. The ping is stubbed,
    # so no server is needed.
    with patch.object(redis.Redis, "ping", return_value=True), \
            celery_app.connection_for_read(url="redis://localhost:6379/0") as conn:
        assert conn.channel() is not None
