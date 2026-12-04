"""Telegram and Bale provider logic that does not require a live account."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from vaultsync.archive import Manifest, caption_for
from vaultsync.config import Config
from vaultsync.providers import ProviderError, bale, telegram
from vaultsync.providers.telegram import TelegramProvider, destination_kind, normalize_phone
from vaultsync.util import utcnow_iso

REPO_ID = "11111111-2222-3333-4444-555555555555"


def _config(tmp_path: Path) -> Config:
    config = Config(tmp_path / "config.json")
    config.data["repository_id"] = REPO_ID
    config.data["telegram"]["accounts"] = {
        "personal": {
            "phone": "+10000000000",
            "api_profile": "personal",
            "username": "alice",
        }
    }
    config.data["telegram"]["active_account"] = "personal"
    config.data["bale"]["accounts"] = {"personal": {"phone": "+20000000000"}}
    config.save()
    return config


def test_normalize_phone() -> None:
    assert normalize_phone("+98 912 123 4567") == "+989121234567"
    assert normalize_phone("00989121234567") == "+989121234567"
    assert normalize_phone("989121234567") == "+989121234567"
    with pytest.raises(ProviderError):
        normalize_phone("")
    with pytest.raises(ProviderError):
        normalize_phone("123")


def test_destination_kind() -> None:
    assert destination_kind("") == "saved"
    assert destination_kind("me") == "saved"
    assert destination_kind("https://t.me/joinchat/abc") == "invite"
    assert destination_kind("https://t.me/+abc") == "invite"
    assert destination_kind("https://t.me/c/123456/42") == "private-link"
    assert destination_kind("https://t.me/example") == "url"
    assert destination_kind("tg://resolve?domain=example") == "url"
    assert destination_kind("-100123456") == "numeric"
    assert destination_kind("@example") == "username"


def test_profile_rows(tmp_path: Path) -> None:
    config = _config(tmp_path)
    rows = telegram.profile_rows(config)
    names = {row["name"] for row in rows}
    assert "personal" in names and "desktop" in names
    personal = next(row for row in rows if row["name"] == "personal")
    assert personal["configured"] is False
    config.data["telegram"]["api_profiles"]["personal"]["api_id"] = 123
    config.data["telegram"]["api_profiles"]["personal"]["api_hash"] = "hash"
    personal = next(row for row in telegram.profile_rows(config) if row["name"] == "personal")
    assert personal["configured"] is True


def test_account_rows(tmp_path: Path) -> None:
    config = _config(tmp_path)
    rows = telegram.account_rows(config)
    assert len(rows) == 1
    assert rows[0]["name"] == "personal"
    assert rows[0]["active"] is True
    assert rows[0]["username"] == "alice"
    assert rows[0]["session"] in {"authorized", "missing"}


def test_telegram_message_to_archive(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = TelegramProvider(
        {"name": "tg", "type": "telegram", "account": "personal", "destination": "me"},
        config,
    )
    manifest = Manifest(
        format_version=1,
        repository_id=REPO_ID,
        device_id="phone",
        branch="main",
        commit="a" * 40,
        created_at=utcnow_iso(),
        bundle_sha256="b" * 64,
    )
    message = SimpleNamespace(
        id=42,
        message=caption_for(manifest),
        document=SimpleNamespace(attributes=[SimpleNamespace(file_name="archive.zip")]),
        file=SimpleNamespace(name="archive.zip", size=1234),
        date=datetime(2026, 12, 4, tzinfo=UTC),
    )
    archive = provider._message_to_archive(message)
    assert archive is not None
    assert archive.remote_id == "42"
    assert archive.device_id == "phone"
    assert archive.filename == "archive.zip"
    assert archive.size == 1234
    assert archive.created_at.startswith("2026-12-04")

    unrelated = SimpleNamespace(
        id=43,
        message="hello",
        document=SimpleNamespace(attributes=[]),
        file=None,
        date=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert provider._message_to_archive(unrelated) is None

    no_document = SimpleNamespace(
        id=44,
        message=caption_for(manifest),
        document=None,
        file=None,
        date=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert provider._message_to_archive(no_document) is None


def test_telegram_missing_account(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = TelegramProvider(
        {"name": "tg", "type": "telegram", "account": "missing", "destination": "me"},
        config,
    )
    with pytest.raises(ProviderError, match="unknown account"):
        _ = provider.account


def test_bale_normalize_phone_and_errors() -> None:
    assert bale.normalize_phone("+98 912 123 4567") == "+989121234567"
    with pytest.raises(ProviderError):
        bale.normalize_phone("")
    assert "WrongCode" not in bale._friendly_error(RuntimeError("x"), "Login")
    assert (
        "login code" in bale._friendly_error(type("WrongCode", (Exception,), {})(), "Login").lower()
    )
    assert "Could not connect" in bale._friendly_error(
        type("ConnectionFailed", (Exception,), {})(), "Check"
    )


def test_bale_session_files_are_hardened(tmp_path: Path) -> None:
    config = _config(tmp_path)
    session = bale.bale_session_dir(config) / "account.session"
    session.write_text("session", encoding="utf-8")
    bale.harden_sessions(config)
    if os.name != "nt":
        assert stat.S_IMODE(session.stat().st_mode) == 0o600


def test_bale_provider_requires_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    provider = bale.BaleProvider(
        {"name": "bale", "type": "bale", "account": "personal", "destination": "me"},
        config,
    )

    class FakeClient:
        is_logged_in = False

    monkeypatch.setattr(bale, "_client", lambda cfg, name: FakeClient())
    with pytest.raises(ProviderError, match="No saved Bale session"):
        import asyncio

        asyncio.run(provider._connect())
