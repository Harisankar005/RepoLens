"""Redis readiness probe."""

from __future__ import annotations

import asyncio
import logging
import time

import redis.asyncio as redis_async
from redis.exceptions import RedisError

from repolens_api.infrastructure.postgres import DependencyCheckResult

logger = logging.getLogger(__name__)


async def check_redis_readiness(
    redis_url: str,
    timeout_seconds: float = 2.0,
) -> DependencyCheckResult:
    """Verify Redis connectivity with an async PING command."""
    started = time.perf_counter()
    client = redis_async.Redis.from_url(
        redis_url,
        socket_connect_timeout=timeout_seconds,
        socket_timeout=timeout_seconds,
    )
    try:
        pong = await asyncio.wait_for(client.ping(), timeout=timeout_seconds)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        if not pong:
            return DependencyCheckResult(
                name="redis",
                status="error",
                latency_ms=latency_ms,
                detail="Redis PING returned an unexpected falsy response.",
            )
        return DependencyCheckResult(
            name="redis",
            status="ok",
            latency_ms=latency_ms,
            detail="Connected and PING succeeded.",
        )
    except TimeoutError:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        logger.warning("Redis readiness probe timed out", extra={"latency_ms": latency_ms})
        return DependencyCheckResult(
            name="redis",
            status="error",
            latency_ms=latency_ms,
            detail=f"Redis readiness check timed out after {timeout_seconds:.1f}s.",
        )
    except (RedisError, OSError) as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        logger.warning(
            "Redis readiness probe failed",
            extra={"error_type": type(exc).__name__, "latency_ms": latency_ms},
        )
        return DependencyCheckResult(
            name="redis",
            status="error",
            latency_ms=latency_ms,
            detail=f"Redis connection failed ({type(exc).__name__}).",
        )
    finally:
        await client.aclose()
