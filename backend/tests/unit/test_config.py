"""Unit tests for configuration and secret redaction."""

from __future__ import annotations

from pydantic import SecretStr

from repolens_api.core.config import Settings


def test_settings_redacts_credentials_in_target_labels() -> None:
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql://alice:s3cr3t_password@pg.example.com:5433/appdb"),
        redis_url=SecretStr("redis://:redis_secret@cache.example.com:6380/2"),
    )
    assert settings.database_target_label() == "pg.example.com:5433/appdb"
    assert "s3cr3t_password" not in settings.database_target_label()
    assert "alice" not in settings.database_target_label()

    assert settings.redis_target_label() == "cache.example.com:6380/2"
    assert "redis_secret" not in settings.redis_target_label()


def test_empty_api_keys_normalize_to_none() -> None:
    settings = Settings.model_validate(
        {
            "gemini_api_key": "   ",
            "github_token": "",
        }
    )
    assert settings.gemini_api_key is None
    assert settings.github_token is None
    assert settings.has_gemini_key() is False
    assert settings.has_github_token() is False


def test_non_empty_api_keys_report_configured() -> None:
    settings = Settings(
        _env_file=None,
        gemini_api_key=SecretStr("gm-test-value"),
        github_token=SecretStr("ghp-test-value"),
    )
    assert settings.has_gemini_key() is True
    assert settings.has_github_token() is True
