"""Provider base helpers and factory tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from vaultsync.config import Config
from vaultsync.providers import (
    BaseProvider,
    ProviderError,
    RemoteArchive,
    create_provider,
    latest_per_device,
    merge_ref_for,
)


def _archive(device: str, created: str, filename: str = "x.zip") -> RemoteArchive:
    return RemoteArchive(
        source_name="s",
        provider="s3",
        remote_id=filename,
        device_id=device,
        filename=filename,
        created_at=created,
    )


def test_latest_per_device() -> None:
    archives = [
        _archive("desktop", "2026-01-01T00:00:00Z", "a.zip"),
        _archive("desktop", "2026-02-01T00:00:00Z", "b.zip"),
        _archive("phone", "2026-01-15T00:00:00Z", "c.zip"),
        _archive("tablet", "2026-03-01T00:00:00Z", "d.zip"),
    ]
    latest = latest_per_device(archives, exclude_device="tablet")
    assert [item.device_id for item in latest] == ["phone", "desktop"]
    assert latest[-1].filename == "b.zip"
    assert latest_per_device(archives, exclude_device="")[-1].filename == "d.zip"


def test_remote_archive_label_and_sort_key() -> None:
    archive = _archive("desktop", "2026-01-02T03:04:05Z", "vaultsync-x.zip")
    assert "desktop" in archive.label
    assert "2026-01-02" in archive.label
    assert archive.sort_key()[0].startswith("2026-01-02")
    bad = _archive("desktop", "not a date")
    assert bad.sort_key() == ("", "x.zip")


def test_merge_ref_is_stable_and_safe() -> None:
    archive = _archive("My Phone!", "2026-01-01T00:00:00Z")
    archive.provider = "telegram"
    archive.commit = "abcdef1234567890"
    ref = merge_ref_for(archive)
    assert ref == "refs/vaultsync/incoming/telegram-my-phone-abcdef12"


def test_create_provider_unknown_type() -> None:
    config = Config()
    with pytest.raises(ProviderError):
        create_provider({"name": "x", "type": "nope"}, config)


def test_base_provider_helpers() -> None:
    config = Config()
    config.data["proxy"] = {
        "enabled": True,
        "type": "socks5",
        "host": "127.0.0.1",
        "port": 1080,
    }
    provider = BaseProvider({"name": "x", "enabled": True, "foo": "bar"}, config)
    assert provider.name == "x"
    assert provider.enabled is True
    assert provider.setting("foo") == "bar"
    assert provider.setting("missing", "default") == "default"
    assert provider.setting("none", "default") == "default"
    assert provider.proxy is not None
    provider.source["proxy"] = False
    assert provider.proxy is None


async def test_base_provider_context_manager() -> None:
    provider = BaseProvider({}, Config())
    async with provider as entered:
        assert entered is provider
    with pytest.raises(NotImplementedError):
        await provider.check()
    with pytest.raises(NotImplementedError):
        await provider.list_archives()
    with pytest.raises(NotImplementedError):
        await provider.download(_archive("d", ""), Path("x"))
    with pytest.raises(NotImplementedError):
        await provider.upload(Path("x"), None)
