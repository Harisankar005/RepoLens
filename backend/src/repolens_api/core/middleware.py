"""Streaming ASGI request-body limits, header validation, and security headers."""

from __future__ import annotations

import logging
import time
from uuid import uuid4

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import RepoLensError
from repolens_api.core.logging import request_id_ctx

logger = logging.getLogger(__name__)

_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
)


def _apply_security_headers(
    headers: list[tuple[bytes, bytes]],
    *,
    request_id: str,
) -> list[tuple[bytes, bytes]]:
    """Return headers with required security headers and X-Request-ID attached."""
    req_id_bytes = request_id.encode("latin-1", errors="replace")
    preserved = [
        (k, v)
        for k, v in headers
        if k.lower()
        not in {
            b"x-request-id",
            b"x-content-type-options",
            b"x-frame-options",
            b"referrer-policy",
        }
    ]
    preserved.append((b"x-request-id", req_id_bytes))
    preserved.extend(_SECURITY_HEADERS)
    return preserved


def _parse_and_validate_framing_headers(
    raw_headers: list[tuple[bytes, bytes]],
) -> tuple[int | None, str | None, str | None]:
    """Validate Content-Length and Transfer-Encoding headers; return (length, err_code, err_msg)."""
    cl_values: list[int] = []
    has_chunked_te = False

    for name_bytes, value_bytes in raw_headers:
        name = name_bytes.lower()
        value = value_bytes.decode("latin-1").strip()
        if name == b"content-length":
            if not value or not value.isascii() or not value.isdigit():
                return None, "invalid_content_length", "Invalid Content-Length header."
            cl_values.append(int(value))
        elif name == b"transfer-encoding":
            tokens = [tok.strip().lower() for tok in value.split(",") if tok.strip()]
            if not tokens:
                return None, "invalid_transfer_encoding", "Invalid Transfer-Encoding header."
            if "chunked" in tokens:
                has_chunked_te = True

    if len(set(cl_values)) > 1:
        return (
            None,
            "invalid_content_length",
            "Conflicting Content-Length headers are not permitted.",
        )

    if cl_values and has_chunked_te:
        return (
            None,
            "invalid_transfer_encoding",
            "Conflicting Content-Length and Transfer-Encoding headers are not permitted.",
        )

    return (cl_values[0] if cl_values else None), None, None


class RequestHardeningMiddleware:
    """Pure ASGI middleware enforcing streaming byte caps, framing checks, and security headers."""

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self._app = app
        self._settings = settings

    def _resolve_body_limit(self, scope: Scope) -> int:
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        if method == "POST" and path == "/api/v1/webhooks/github":
            return min(
                self._settings.api_max_request_bytes,
                self._settings.webhook_max_payload_bytes,
            )
        return self._settings.api_max_request_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        raw_headers = list(scope.get("headers") or [])
        request_id = uuid4().hex
        for name_bytes, value_bytes in raw_headers:
            if name_bytes.lower() == b"x-request-id":
                candidate = value_bytes.decode("latin-1", errors="replace").strip()
                if candidate:
                    request_id = candidate[:128]
                break

        token = request_id_ctx.set(request_id)
        started = time.perf_counter()
        response_started = False
        suppress_downstream = False
        limit_exceeded = False
        bytes_received = 0
        preserved_cors_headers: list[tuple[bytes, bytes]] = []
        status_code_seen = 500

        async def _send_wrapper(message: Message) -> None:
            nonlocal response_started, status_code_seen, suppress_downstream
            if message["type"] == "http.response.start":
                msg_status = int(message.get("status", 200))
                if limit_exceeded and msg_status != 413:
                    suppress_downstream = True
                    preserved_cors_headers.extend(
                        (k, v)
                        for k, v in (message.get("headers") or [])
                        if k.lower().startswith(b"access-control-")
                    )
                    return
                response_started = True
                status_code_seen = msg_status
                message = {
                    **message,
                    "headers": _apply_security_headers(
                        list(message.get("headers") or []),
                        request_id=request_id,
                    ),
                }
            elif suppress_downstream:
                return
            await send(message)

        try:
            max_bytes = self._resolve_body_limit(scope)
            declared_len, err_code, err_msg = _parse_and_validate_framing_headers(raw_headers)
            if err_code is not None:
                resp = JSONResponse(
                    status_code=400,
                    content={
                        "error": {
                            "code": err_code,
                            "message": err_msg,
                            "request_id": request_id,
                        }
                    },
                )
                await resp(scope, receive, _send_wrapper)
                return

            if declared_len is not None and declared_len > max_bytes:
                resp = JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "code": "payload_too_large",
                            "message": "Request payload exceeds configured size limit.",
                            "request_id": request_id,
                        }
                    },
                )
                await resp(scope, receive, _send_wrapper)
                return

            async def _counting_receive() -> Message:
                nonlocal bytes_received, limit_exceeded
                message = await receive()
                if message["type"] == "http.request":
                    chunk = message.get("body", b"")
                    if chunk:
                        bytes_received += len(chunk)
                        if bytes_received > max_bytes:
                            limit_exceeded = True
                            raise RepoLensError(
                                "Request payload exceeds configured size limit.",
                                code="payload_too_large",
                                status_code=413,
                            )
                return message

            async def _send_413() -> None:
                nonlocal suppress_downstream
                suppress_downstream = False
                resp = JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "code": "payload_too_large",
                            "message": "Request payload exceeds configured size limit.",
                            "request_id": request_id,
                        }
                    },
                )
                if preserved_cors_headers:
                    for hk, hv in preserved_cors_headers:
                        resp.headers[hk.decode("latin-1")] = hv.decode("latin-1")
                await resp(scope, receive, _send_wrapper)

            try:
                await self._app(scope, _counting_receive, _send_wrapper)
                if suppress_downstream and not response_started:
                    await _send_413()
            except RepoLensError as exc:
                if not response_started:
                    if limit_exceeded:
                        await _send_413()
                        return
                    resp = JSONResponse(
                        status_code=exc.status_code,
                        content={
                            "error": {
                                "code": exc.code,
                                "message": exc.message,
                                "request_id": request_id,
                            }
                        },
                    )
                    await resp(scope, receive, _send_wrapper)
                    return
                raise
            except Exception:
                if limit_exceeded and not response_started:
                    await _send_413()
                    return
                raise
            finally:
                duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
                logger.info(
                    "HTTP request completed",
                    extra={
                        "method": scope.get("method", ""),
                        "path": scope.get("path", ""),
                        "status_code": status_code_seen,
                        "duration_ms": duration_ms,
                    },
                )
        finally:
            request_id_ctx.reset(token)
