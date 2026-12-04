"""Configuration, validation and secret-handling tests."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from vaultsync.config import (
    DEFAULT_EXCLUDES,
    Config,
    ConfigError,
    deep_merge,
    default_config,
    default_config_path,
    default_sources,
)


def test_default_config_is_complete() -> None:
    data = default_config()
    assert data["branch"] == "main"
    assert data["encryption"]["format"] == "zip-aes256"
    assert data["encryption"]["enabled"] is True
    assert data["auto_commit"] is True
    assert data["exclude"] == DEFAULT_EXCLUDES
    assert all(source["enabled"] is False for source in data["sources"])
    assert {source["type"] for source in default_sources()} == {
        "telegram",
        "github",
        "git",
        "s3",
        "bale",
    }


def test_deep_merge_preserves_defaults() -> None:
    merged = deep_merge({"a": {"b": 1, "c": 2}, "d": 3}, {"a": {"b": 9}})
    assert merged == {"a": {"b": 9, "c": 2}, "d": 3}


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "private" / "config.json"
    config = Config(path)
    config.data["vault"] = str(tmp_path / "vault")
    config.data["repository_id"] = "11111111-2222-3333-4444-555555555555"
    config.save()
    assert path.exists()
    loaded = Config.load(path)
    assert loaded.data["vault"] == str(tmp_path / "vault")
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_load_missing_and_invalid(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        Config.load(tmp_path / "missing.json")
    missing = Config.load(tmp_path / "missing.json", allow_missing=True)
    assert missing.path.name == "missing.json"

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        Config.load(bad)

    array = tmp_path / "array.json"
    array.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigError):
        Config.load(array)


def test_environment_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(tmp_path / "config.json")
    monkeypatch.setenv("VAULTSYNC_VAULT", str(tmp_path / "env-vault"))
    monkeypatch.setenv("VAULTSYNC_DEVICE_ID", "My Phone!")
    monkeypatch.setenv("VAULTSYNC_BRANCH", "sync")
    monkeypatch.setenv("VAULTSYNC_REPOSITORY_ID", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    monkeypatch.setenv("VAULTSYNC_PASSWORD", "env-password")
    assert config.vault == tmp_path / "env-vault"
    assert config.device_id == "My-Phone"
    assert config.branch == "sync"
    assert config.repository_id == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert config.archive_password == "env-password"


def test_config_path_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "custom" / "config.json"
    monkeypatch.setenv("VAULTSYNC_CONFIG", str(target))
    assert default_config_path() == target


def test_accessors_and_repository_id(tmp_path: Path) -> None:
    config = Config(tmp_path / "config.json")
    config.set("author.name", "Ada")
    config.set("author.email", "ada@example.com")
    assert config.author_name == "Ada"
    assert config.author_email == "ada@example.com"
    assert config.repository_short == "unknown"
    value = config.ensure_repository_id()
    assert config.repository_id == value
    assert config.repository_short == value.replace("-", "")[:6]
    assert config.connect_timeout == 15
    assert config.retries == 3


def test_source_management(tmp_path: Path) -> None:
    config = Config(tmp_path / "config.json")
    config.data["sources"] = []
    config.add_source({"name": "one", "type": "s3", "enabled": True})
    assert config.source("ONE") is not None
    assert config.sources_of_type("s3")[0]["name"] == "one"
    assert len(config.enabled_sources()) == 1
    with pytest.raises(ConfigError):
        config.add_source({"name": "one", "type": "s3"})
    with pytest.raises(ConfigError):
        config.add_source({"name": "", "type": "s3"})
    assert config.update_source("one", {"enabled": False})
    assert config.enabled_sources() == []
    assert config.remove_source("one")
    assert not config.remove_source("one")


def test_account_lookup_and_active_fallback(tmp_path: Path) -> None:
    config = Config(tmp_path / "config.json")
    config.data["telegram"]["accounts"] = {
        "work": {"phone": "+10000000000"},
        "personal": {"phone": "+20000000000"},
    }
    config.data["telegram"]["active_account"] = "missing"
    assert config.telegram_active_account() == "work"
    config.data["telegram"]["active_account"] = "personal"
    assert config.telegram_active_account() == "personal"
    config.data["bale"]["accounts"] = {"b": {"phone": "+30000000000"}}
    assert config.bale_active_account() == "b"
    assert config.telegram_account("nope") is None
    assert config.bale_account("nope") is None


def test_session_paths_must_stay_private(tmp_path: Path) -> None:
    private = tmp_path / "private"
    config = Config(private / "config.json")
    config.data["vault"] = str(private / "vault")
    config.data["telegram"]["accounts"] = {
        "outside": {"phone": "+10000000000", "session": "../escape.session"},
        "inside": {"phone": "+10000000000", "session": "sessions/ok.session"},
        "in_vault": {"phone": "+10000000000", "session": "vault/leak.session"},
    }
    with pytest.raises(ConfigError):
        config.telegram_session_path("outside")
    inside = config.telegram_session_path("inside")
    assert inside == (private / "sessions" / "ok.session").resolve()
    with pytest.raises(ConfigError):
        config.telegram_session_path("in_vault")
    with pytest.raises(ConfigError):
        config.telegram_session_path("missing")


def test_bale_session_name(tmp_path: Path) -> None:
    config = Config(tmp_path / "config.json")
    config.data["bale"]["accounts"] = {"personal": {"phone": "+10000000000"}}
    assert config.bale_session_name("personal") == "bale-personal"
    with pytest.raises(ConfigError):
        config.bale_session_name("missing")


def test_validation_reports_problems(tmp_path: Path) -> None:
    config = Config(tmp_path / "config.json")
    config.data["vault"] = str(tmp_path / "missing-vault")
    config.data["branch"] = "-bad branch"
    config.data["device_id"] = ""
    config.data["repository_id"] = "not-a-uuid"
    config.set("encryption.enabled", True)
    config.set("encryption.format", "zip")
    config.data["sources"] = [
        {"name": "dup", "type": "unknown"},
        {"name": "dup", "type": "git", "mode": "weird"},
    ]
    issues = config.validate()
    text = " | ".join(issues)
    assert "vault directory does not exist" in text
    assert "invalid branch name" in text
    assert "repository_id must be a UUID" in text
    assert "encryption.format" in text
    assert "duplicate source name" in text
    assert "unknown type" in text
    assert "invalid mode" in text


def test_validation_accepts_a_good_configuration(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    config = Config(tmp_path / "config.json")
    config.data["vault"] = str(vault)
    config.data["repository_id"] = "11111111-2222-3333-4444-555555555555"
    config.data["sources"] = [
        {"name": "tg", "type": "telegram"},
        {"name": "gh", "type": "github", "mode": "encrypted"},
    ]
    assert config.validate() == []


def test_secret_values_and_redaction(tmp_path: Path) -> None:
    config = Config(tmp_path / "config.json")
    config.set("encryption.password", "archive-secret")
    config.set("proxy.password", "proxy-secret")
    config.data["telegram"]["api_profiles"]["personal"]["api_hash"] = "telegram-hash"
    config.data["sources"] = [
        {
            "name": "s3",
            "type": "s3",
            "access_key_id": "AKIAEXAMPLE",
            "secret_access_key": "s3-secret",
            "session_token": "s3-token",
        }
    ]
    secrets = config.secret_values()
    assert {"archive-secret", "proxy-secret", "telegram-hash", "s3-secret", "s3-token"} <= set(
        secrets
    )
    rendered = config.redacted_json()
    for secret in ("archive-secret", "proxy-secret", "telegram-hash", "s3-secret", "s3-token"):
        assert secret not in rendered
    labels = config.plaintext_secret_labels()
    assert any("archive password" in label for label in labels)
    assert any("S3 secret key" in label for label in labels)


def test_proxy_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(tmp_path / "config.json")
    assert config.proxy_for() is None
    config.data["proxy"] = {
        "enabled": True,
        "type": "socks5",
        "host": "127.0.0.1",
        "port": 1080,
        "username": "u",
        "password": "p",
    }
    assert config.proxy_for()["host"] == "127.0.0.1"
    assert config.proxy_for({"name": "x", "proxy": False}) is None
    assert config.proxy_for({"name": "x", "proxy": True})["type"] == "socks5"
    override = {"enabled": True, "type": "http", "host": "proxy", "port": 8080}
    assert config.proxy_for({"name": "x", "proxy": override})["type"] == "http"

    config.data["proxy"]["enabled"] = False
    monkeypatch.setenv("VAULTSYNC_PROXY", "socks5://user:pass@example.com:1080")
    parsed = config.proxy_for({"name": "x"})
    assert parsed == {
        "type": "socks5",
        "host": "example.com",
        "port": 1080,
        "username": "user",
        "password": "pass",
    }
    assert config.parse_proxy_url("http://host:8080")["type"] == "http"
    assert config.parse_proxy_url("not a proxy") is None
    assert config.parse_proxy_url("socks5://host") is None


def test_summary_and_prepare_dirs(tmp_path: Path) -> None:
    config = Config(tmp_path / "private" / "config.json")
    config.data["vault"] = str(tmp_path / "vault")
    config.data["repository_id"] = "11111111-2222-3333-4444-555555555555"
    config.prepare_private_dirs()
    assert config.sessions_dir.is_dir()
    assert config.cache_dir.is_dir()
    assert config.tmp_dir.is_dir()
    assert config.archives_dir.is_dir()
    summary = config.summary()
    assert summary["repository_id"] == config.repository_id
    assert summary["sources"] == len(config.sources)
    assert json.dumps(summary)
