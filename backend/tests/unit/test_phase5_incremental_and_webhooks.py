"""Unit tests for Phase 5 webhook security, Git diff parsing, cache keys, and hardening."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import SecretStr

from repolens_api.ai.embeddings import build_embedding_cache_key
from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.core.config import Settings
from repolens_api.db.webhook_store import WebhookIngestionResult, verify_github_signature
from repolens_api.ingestion.git_cloner import parse_git_diff_name_status_z
from repolens_api.main import create_app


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
    assert len({base, diff_task, diff_provider}) == 3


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
