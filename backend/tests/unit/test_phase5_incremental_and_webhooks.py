"""Unit tests for Phase 5 webhook security, Git diff parsing, cache keys, and hardening."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import uuid
from collections.abc import AsyncIterator, Mapping, MutableMapping
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from repolens_api.ai.embeddings import build_embedding_cache_key
from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.core.config import Settings
from repolens_api.db.webhook_store import WebhookIngestionResult, verify_github_signature
from repolens_api.ingestion import (
    CanonicalGitHubRepo,
    parse_git_diff_name_status_z,
    resolve_remote_branch_head,
)
from repolens_api.main import create_app
from repolens_api.worker.pipeline import build_indexing_compatibility_config


def _sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_verify_github_signature_constant_time_checks() -> None:
    secret = "whsec_test_secret_12345"
    body = b'{"ref":"refs/heads/main","after":"' + b"a" * 40 + b'"}'
    valid_sig = _sign_payload(secret, body)

    assert verify_github_signature(secret=secret, raw_body=body, signature_header=valid_sig)
    assert not verify_github_signature(
        secret=secret, raw_body=body + b" ", signature_header=valid_sig
    )
    assert not verify_github_signature(
        secret="wrong_secret", raw_body=body, signature_header=valid_sig
    )
    assert not verify_github_signature(secret=secret, raw_body=body, signature_header=None)
    assert not verify_github_signature(secret=secret, raw_body=body, signature_header="sha1=abc")
    assert not verify_github_signature(
        secret=secret, raw_body=body, signature_header="sha256=" + "z" * 64
    )


def test_parse_git_diff_name_status_z_handles_all_change_types() -> None:
    raw = "\0".join(
        [
            "A",
            "src/new_file.py",
            "M",
            "src/app.py",
            "D",
            "src/old_file.py",
            "R100",
            "src/before_name.py",
            "src/after_name.py",
            "T",
            "src/mode_changed.py",
            "",
        ]
    )
    entries = parse_git_diff_name_status_z(raw)
    assert [(e.status, e.path, e.old_path) for e in entries] == [
        ("A", "src/new_file.py", None),
        ("M", "src/app.py", None),
        ("D", "src/old_file.py", None),
        ("R", "src/after_name.py", "src/before_name.py"),
        ("T", "src/mode_changed.py", None),
    ]


def test_embedding_cache_key_separates_task_type_and_provider() -> None:
    base = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def f(): pass",
        task_type="RETRIEVAL_DOCUMENT",
        provider_name="gemini",
    )
    diff_task = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def f(): pass",
        task_type="CODE_RETRIEVAL_QUERY",
        provider_name="gemini",
    )
    diff_provider = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def f(): pass",
        task_type="RETRIEVAL_DOCUMENT",
        provider_name="deterministic_test",
    )
    diff_format = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def f(): pass",
        task_type="RETRIEVAL_DOCUMENT",
        provider_name="gemini",
        input_format_version="fmt-v2",
    )
    assert len({base, diff_task, diff_provider, diff_format}) == 4


def test_indexing_compatibility_config_tracks_all_relevant_settings() -> None:
    base_settings = Settings(_env_file=None, env="test")
    base_cfg = build_indexing_compatibility_config(base_settings)

    changed_file_size = build_indexing_compatibility_config(
        Settings(_env_file=None, env="test", max_file_size_bytes=1024 * 1024)
    )
    changed_file_count = build_indexing_compatibility_config(
        Settings(_env_file=None, env="test", max_file_count=200)
    )
    changed_total_bytes = build_indexing_compatibility_config(
        Settings(_env_file=None, env="test", max_total_indexed_bytes=10 * 1024 * 1024)
    )
    changed_parser = build_indexing_compatibility_config(
        Settings(_env_file=None, env="test", parser_config_version="ts-0.24-v2")
    )
    changed_chunk = build_indexing_compatibility_config(
        Settings(_env_file=None, env="test", chunk_max_chars=2400)
    )

    assert "language_rules_hash" in base_cfg
    assert "file_eligibility_hash" in base_cfg
    assert "dependency_extractor_version" in base_cfg
    assert "chunker_version" in base_cfg
    assert base_cfg != changed_file_size
    assert base_cfg != changed_file_count
    assert base_cfg != changed_total_bytes
    assert base_cfg != changed_parser
    assert base_cfg != changed_chunk


def test_resolve_remote_branch_head_parses_ls_remote_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = CanonicalGitHubRepo(
        owner="pallets",
        name="itsdangerous",
        canonical_url="https://github.com/pallets/itsdangerous",
        clone_url="https://github.com/pallets/itsdangerous.git",
    )
    monkeypatch.setattr(
        "repolens_api.ingestion.git_cloner.verify_public_github_destination",
        lambda _url: None,
    )
    expected_sha = "a" * 40
    monkeypatch.setattr(
        "repolens_api.ingestion.git_cloner.subprocess.run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=["git"],
            returncode=0,
            stdout=f"{expected_sha.upper()}\trefs/heads/main\n",
            stderr="",
        ),
    )
    assert resolve_remote_branch_head(repo, "main") == expected_sha

    monkeypatch.setattr(
        "repolens_api.ingestion.git_cloner.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd=["git"], timeout=3.0)
        ),
    )
    assert resolve_remote_branch_head(repo, "main") is None


@pytest.mark.asyncio
async def test_webhook_endpoint_security_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport

    # 1. Fail closed with 503 when webhook secret is unconfigured
    unconfigured_settings = Settings(
        _env_file=None,
        env="test",
        github_webhook_secret=None,
    )
    unconf_app: FastAPI = create_app(unconfigured_settings)
    async with AsyncClient(
        transport=ASGITransport(app=unconf_app), base_url="http://testserver"
    ) as c:
        r_unconf = await c.post("/api/v1/webhooks/github", content=b"{}")
        assert r_unconf.status_code == 503
        assert r_unconf.json()["error"]["code"] == "webhook_secret_not_configured"
        assert r_unconf.headers["x-content-type-options"] == "nosniff"
        assert r_unconf.headers["x-frame-options"] == "DENY"

    # 2. Configured webhook secret: verify signature, size limit, malformed JSON, and valid push
    secret = "test-webhook-secret-999"
    cfg_settings = Settings(
        _env_file=None,
        env="test",
        github_webhook_secret=SecretStr(secret),
        webhook_max_payload_bytes=2048,
        api_max_request_bytes=4096,
    )
    app = create_app(cfg_settings)
    fake_db = MagicMock()
    fake_queue = MagicMock()
    fake_queue.ensure_consumer_group = AsyncMock()
    fake_queue.enqueue_job = AsyncMock()
    app.dependency_overrides[get_database] = lambda: fake_db
    app.dependency_overrides[get_job_queue] = lambda: fake_queue

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        body = json.dumps(
            {
                "ref": "refs/heads/main",
                "before": "a" * 40,
                "after": "b" * 40,
                "repository": {
                    "full_name": "pallets/itsdangerous",
                    "clone_url": "https://evil.internal/hijack.git",
                },
            }
        ).encode("utf-8")

        # Invalid signature -> 401
        r_bad_sig = await c.post(
            "/api/v1/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "deliv-1",
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
            },
        )
        assert r_bad_sig.status_code == 401
        assert r_bad_sig.json()["error"]["code"] == "invalid_webhook_signature"

        # Oversized payload -> 413
        oversized = b'{"x":"' + b"a" * 2500 + b'"}'
        r_big = await c.post(
            "/api/v1/webhooks/github",
            content=oversized,
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "deliv-big",
                "X-Hub-Signature-256": _sign_payload(secret, oversized),
            },
        )
        assert r_big.status_code == 413

        # Malformed JSON with valid signature -> 422
        bad_json = b"{not-valid-json"
        r_bad_json = await c.post(
            "/api/v1/webhooks/github",
            content=bad_json,
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "deliv-badjson",
                "X-Hub-Signature-256": _sign_payload(secret, bad_json),
            },
        )
        assert r_bad_json.status_code == 422
        assert r_bad_json.json()["error"]["code"] == "malformed_webhook_payload"

        # Valid signed push -> 202 and enqueues job
        job_id = uuid.uuid4()
        repo_id = uuid.uuid4()

        async def _run_in_session(fn):  # type: ignore[no-untyped-def]
            return fn(MagicMock())

        fake_db.run_in_session = _run_in_session
        monkeypatch.setattr(
            "repolens_api.api.routes.webhooks.ingest_github_webhook_event",
            lambda _s, **_kw: WebhookIngestionResult(
                delivery_id="deliv-ok",
                event_type="push",
                status="accepted",
                status_reason="queued_incremental_sync",
                repository_id=repo_id,
                indexing_job_id=job_id,
                enqueue_job_id=job_id,
                coalesced=False,
            ),
        )
        r_ok = await c.post(
            "/api/v1/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "deliv-ok",
                "X-Hub-Signature-256": _sign_payload(secret, body),
            },
        )
        assert r_ok.status_code == 202
        res_json = r_ok.json()
        assert res_json["status"] == "accepted"
        assert res_json["indexing_job_id"] == str(job_id)
        assert res_json["queue_dispatched"] is True
        fake_queue.enqueue_job.assert_awaited_once_with(job_id)


@pytest.mark.asyncio
async def test_streaming_asgi_body_limits_malformed_headers_and_security_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-stream-secret"
    cfg = Settings(
        _env_file=None,
        env="test",
        github_webhook_secret=SecretStr(secret),
        webhook_max_payload_bytes=1200,
        api_max_request_bytes=4096,
    )
    app = create_app(cfg)
    fake_db = MagicMock()
    fake_queue = MagicMock()
    fake_queue.ensure_consumer_group = AsyncMock()
    fake_queue.enqueue_job = AsyncMock()

    async def _run_in_session(fn):  # type: ignore[no-untyped-def]
        return fn(MagicMock())

    fake_db.run_in_session = _run_in_session
    app.dependency_overrides[get_database] = lambda: fake_db
    app.dependency_overrides[get_job_queue] = lambda: fake_queue

    monkeypatch.setattr(
        "repolens_api.api.routes.webhooks.resolve_remote_branch_head_for_webhook",
        lambda _r, _b: None,
    )
    monkeypatch.setattr(
        "repolens_api.api.routes.webhooks.ingest_github_webhook_event",
        lambda _s, **_kw: WebhookIngestionResult(
            delivery_id="deliv-stream-ok",
            event_type="push",
            status="accepted",
            status_reason="queued_incremental_sync",
            repository_id=uuid.uuid4(),
            indexing_job_id=uuid.uuid4(),
            enqueue_job_id=uuid.uuid4(),
            coalesced=False,
        ),
    )

    def _assert_security_headers(headers: Mapping[str, str]) -> None:
        h = {k.lower(): v for k, v in headers.items()}
        assert h.get("x-content-type-options") == "nosniff"
        assert h.get("x-frame-options") == "DENY"
        assert h.get("referrer-policy") == "no-referrer"
        assert bool(h.get("x-request-id"))

    async def _chunk_gen(parts: list[bytes]) -> AsyncIterator[bytes]:
        for part in parts:
            yield part

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        # 1. Chunked request (no Content-Length) within webhook limit preserves exact raw bytes
        valid_body = json.dumps(
            {
                "ref": "refs/heads/main",
                "before": "a" * 40,
                "after": "b" * 40,
                "repository": {"full_name": "pallets/itsdangerous"},
            }
        ).encode("utf-8")
        r_chunked_ok = await c.post(
            "/api/v1/webhooks/github",
            content=_chunk_gen([valid_body[:40], valid_body[40:90], valid_body[90:]]),
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "deliv-stream-ok",
                "X-Hub-Signature-256": _sign_payload(secret, valid_body),
            },
        )
        assert r_chunked_ok.status_code == 202
        _assert_security_headers(r_chunked_ok.headers)

        # 2. Chunked request (no Content-Length) exceeding webhook limit -> 413 + headers
        oversized_chunked = b'{"x":"' + b"z" * 1500 + b'"}'
        r_chunked_big = await c.post(
            "/api/v1/webhooks/github",
            content=_chunk_gen(
                [oversized_chunked[:500], oversized_chunked[500:1000], oversized_chunked[1000:]]
            ),
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "deliv-stream-big",
                "X-Hub-Signature-256": _sign_payload(secret, oversized_chunked),
            },
        )
        assert r_chunked_big.status_code == 413
        assert r_chunked_big.json()["error"]["code"] == "payload_too_large"
        _assert_security_headers(r_chunked_big.headers)

        # 3. Chunked request exceeding global api_max_request_bytes on /api/v1/repositories -> 413
        global_big = b'{"url":"https://github.com/pallets/' + b"a" * 5000 + b'"}'
        r_global_big = await c.post(
            "/api/v1/repositories",
            content=_chunk_gen([global_big[:2048], global_big[2048:]]),
            headers={"Content-Type": "application/json"},
        )
        assert r_global_big.status_code == 413
        assert r_global_big.json()["error"]["code"] == "payload_too_large"
        _assert_security_headers(r_global_big.headers)

        # 4. Early Content-Length > limit returns 413 WITH security headers
        r_early_cl = await c.post(
            "/api/v1/repositories",
            content=b"{}",
            headers={"Content-Length": "999999", "Content-Type": "application/json"},
        )
        assert r_early_cl.status_code == 413
        _assert_security_headers(r_early_cl.headers)

        # 5. Malformed Content-Length headers -> 400 WITH security headers
        for bad_cl in ("not-a-number", "-5", "12.5"):
            r_bad_cl = await c.post(
                "/api/v1/repositories",
                content=b"{}",
                headers={"Content-Length": bad_cl, "Content-Type": "application/json"},
            )
            assert r_bad_cl.status_code == 400
            assert r_bad_cl.json()["error"]["code"] == "invalid_content_length"
            _assert_security_headers(r_bad_cl.headers)

    # 6. Direct ASGI test proving streaming counter aborts BEFORE consuming tail chunks
    chunks_consumed = 0
    incoming_chunks = [b"a" * 700, b"b" * 700, b"c" * 5000]

    async def _raw_receive() -> dict[str, object]:
        nonlocal chunks_consumed
        if chunks_consumed < len(incoming_chunks):
            body = incoming_chunks[chunks_consumed]
            chunks_consumed += 1
            return {
                "type": "http.request",
                "body": body,
                "more_body": chunks_consumed < len(incoming_chunks),
            }
        return {"type": "http.request", "body": b"", "more_body": False}

    sent_messages: list[MutableMapping[str, Any]] = []

    async def _raw_send(msg: MutableMapping[str, Any]) -> None:
        sent_messages.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/webhooks/github",
        "raw_path": b"/api/v1/webhooks/github",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"transfer-encoding", b"chunked"),
            (b"x-github-event", b"push"),
            (b"x-github-delivery", b"raw-asgi-1"),
        ],
    }
    await app(scope, _raw_receive, _raw_send)
    assert chunks_consumed == 2  # Aborted at 1400 > 1200 without reading 5000-byte 3rd chunk!
    start_msg = next(m for m in sent_messages if m["type"] == "http.response.start")
    assert start_msg["status"] == 413
    raw_resp_headers = {k.decode().lower(): v.decode() for k, v in start_msg["headers"]}
    assert raw_resp_headers["x-content-type-options"] == "nosniff"
    assert raw_resp_headers["x-frame-options"] == "DENY"
    assert raw_resp_headers["referrer-policy"] == "no-referrer"

    # 7. Conflicting Content-Length + Transfer-Encoding: chunked -> 400 with security headers
    sent_smuggle: list[MutableMapping[str, Any]] = []

    async def _raw_send_smuggle(msg: MutableMapping[str, Any]) -> None:
        sent_smuggle.append(msg)

    smuggle_scope = {
        **scope,
        "headers": [
            (b"host", b"testserver"),
            (b"content-length", b"10"),
            (b"transfer-encoding", b"chunked"),
        ],
    }
    await app(smuggle_scope, _raw_receive, _raw_send_smuggle)
    smuggle_start = next(m for m in sent_smuggle if m["type"] == "http.response.start")
    assert smuggle_start["status"] == 400
    smuggle_headers = {k.decode().lower(): v.decode() for k, v in smuggle_start["headers"]}
    assert smuggle_headers["x-content-type-options"] == "nosniff"
