"""Controlled E2E worker process for Playwright cross-stack tests.

Creates a local polyglot Git fixture repository and runs the real IndexingWorkerRunner
connected to PostgreSQL and Redis without relying on external GitHub network access.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import subprocess
import tempfile
from pathlib import Path

from repolens_api.core.config import get_settings
from repolens_api.core.logging import configure_logging
from repolens_api.db.session import Database
from repolens_api.ingestion import GitCloner
from repolens_api.worker import IndexingWorkerRunner, RedisJobQueue


def _init_e2e_fixture(fixture_dir: Path) -> None:
    fixture_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=fixture_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "e2e@repolens.local"],
        cwd=fixture_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RepoLens E2E"],
        cwd=fixture_dir,
        check=True,
        capture_output=True,
    )
    (fixture_dir / "src").mkdir(exist_ok=True)
    (fixture_dir / "src" / "helper.py").write_text(
        "import os\n\n"
        "def normalize_path(path: str) -> str:\n"
        "    return os.path.normpath(path)\n",
        encoding="utf-8",
    )
    (fixture_dir / "src" / "engine.py").write_text(
        "from .helper import normalize_path\n\n"
        'class IndexEngine:\n    """Core engine."""\n\n'
        "    def run(self, path: str) -> int:\n"
        "        cleaned = normalize_path(path)\n"
        "        return len(cleaned)\n",
        encoding="utf-8",
    )
    (fixture_dir / "src" / "client.ts").write_text(
        "export interface RepoStatus { ready: boolean }\n"
        "export function checkStatus(): RepoStatus { return { ready: true }; }\n",
        encoding="utf-8",
    )
    (fixture_dir / "src" / "api.ts").write_text(
        'import { checkStatus, type RepoStatus } from "./client";\n\n'
        "export function pollStatus(): RepoStatus {\n"
        "  return checkStatus();\n"
        "}\n",
        encoding="utf-8",
    )
    (fixture_dir / "README.md").write_text("# RepoLens E2E Sample\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=fixture_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "E2E fixture baseline"],
        cwd=fixture_dir,
        check=True,
        capture_output=True,
    )


async def _run() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, log_format=settings.log_format)

    with tempfile.TemporaryDirectory(prefix="repolens-e2e-fixture-") as tmp_dir:
        fixture_dir = Path(tmp_dir) / "sample-polyglot"
        _init_e2e_fixture(fixture_dir)

        db = Database(
            settings.sqlalchemy_database_url(),
            connect_timeout_seconds=settings.db_connect_timeout_seconds,
        )
        queue = RedisJobQueue(
            settings.redis_url.get_secret_value(),
            connect_timeout_seconds=settings.redis_connect_timeout_seconds,
        )
        cloner = GitCloner(
            clone_timeout_seconds=settings.clone_timeout_seconds,
            max_repo_size_bytes=settings.max_repo_size_bytes,
        )

        def _clone_strategy(repo, workspace, branch_or_ref, cancel_check):  # type: ignore[no-untyped-def]
            if repo.canonical_url == "https://github.com/repolens-e2e/sample-polyglot":
                return cloner.clone_local_fixture(
                    fixture_dir,
                    workspace,
                    branch_or_ref=branch_or_ref,
                    cancel_check=cancel_check,
                )
            return cloner.clone_github_repo(
                repo,
                workspace,
                branch_or_ref=branch_or_ref,
                cancel_check=cancel_check,
            )

        runner = IndexingWorkerRunner(
            settings=settings,
            db=db,
            queue=queue,
            clone_strategy=_clone_strategy,
        )
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, runner.request_stop)

        async def _health_handler(
            _reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        health_server = await asyncio.start_server(_health_handler, "127.0.0.1", 8099)

        try:
            async with health_server:
                await runner.run_forever()
        finally:
            await queue.aclose()
            db.dispose()


if __name__ == "__main__":
    asyncio.run(_run())
