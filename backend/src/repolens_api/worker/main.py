"""Standalone CLI entrypoint for the RepoLens asynchronous indexing worker."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys

from repolens_api.core.config import get_settings
from repolens_api.core.logging import configure_logging
from repolens_api.db.session import Database
from repolens_api.worker.queue import RedisJobQueue
from repolens_api.worker.runner import IndexingWorkerRunner


async def _run_worker() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, log_format=settings.log_format)

    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    queue = RedisJobQueue(
        settings.redis_url.get_secret_value(),
        connect_timeout_seconds=settings.redis_connect_timeout_seconds,
    )
    runner = IndexingWorkerRunner(settings=settings, db=db, queue=queue)

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, runner.request_stop)

    try:
        await runner.run_forever()
    finally:
        await queue.aclose()
        db.dispose()


def main() -> None:
    """Entrypoint invoked by `repolens-worker` or `python -m repolens_api.worker.main`."""
    try:
        asyncio.run(_run_worker())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
