"""Provider interface and factory.

Providers are intentionally small.  Telegram/Bale are asynchronous, S3 and Git
wrap synchronous libraries/commands in ``asyncio.to_thread`` so the engine has
one execution strategy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..config import Config
from ..util import parse_iso, slugify


class ProviderError(RuntimeError):
    """A provider operation failed."""


class ProviderUnavailable(ProviderError):
    """The optional dependency or external executable is unavailable."""


@dataclass
class ProviderCheck:
    ok: bool
    message: str
    detail: str = ""


@dataclass
class RemoteArchive:
    source_name: str
    provider: str
    remote_id: str
    device_id: str
    filename: str
    commit: str = ""
    created_at: str = ""
    size: int | None = None
    caption: str = ""
    raw: Any = field(default=None, repr=False)

    @property
    def label(self) -> str:
        device = self.device_id or "unknown-device"
        if self.created_at:
            return f"{device} · {self.created_at[:10]} · {self.filename}"
        return f"{device} · {self.filename}"

    def sort_key(self) -> tuple[str, str]:
        try:
            stamp = parse_iso(self.created_at).isoformat()
        except ValueError:
            stamp = ""
        return (stamp, self.filename)


class ProgressCallback(Protocol):
    def __call__(self, done: int, total: int | None) -> None: ...


class BaseProvider:
    """Base class for archive-based providers."""

    type = "base"
    display_name = "Provider"
    supports_encrypted_archives = True

    def __init__(self, source: dict[str, Any], config: Config, console: Any = None):
        self.source = source
        self.config = config
        self.console = console

    @property
    def name(self) -> str:
        return str(self.source.get("name", "unnamed"))

    @property
    def enabled(self) -> bool:
        return bool(self.source.get("enabled", False))

    @property
    def proxy(self) -> dict[str, Any] | None:
        return self.config.proxy_for(self.source)

    def setting(self, key: str, default: Any = "") -> Any:
        value = self.source.get(key, default)
        return default if value is None else value

    async def check(self) -> ProviderCheck:
        raise NotImplementedError

    async def list_archives(self) -> list[RemoteArchive]:
        raise NotImplementedError

    async def download(
        self, archive: RemoteArchive, destination: Path, progress: ProgressCallback | None = None
    ) -> None:
        raise NotImplementedError

    async def upload(
        self,
        archive_path: Path,
        manifest: Any,
        progress: ProgressCallback | None = None,
    ) -> str:
        raise NotImplementedError

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> BaseProvider:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


def latest_per_device(
    archives: list[RemoteArchive],
    *,
    exclude_device: str = "",
) -> list[RemoteArchive]:
    """Newest archive for each device, ignoring this device's own uploads."""
    latest: dict[str, RemoteArchive] = {}
    for archive in archives:
        device = archive.device_id or "unknown"
        if exclude_device and device == exclude_device:
            continue
        current = latest.get(device)
        if current is None or archive.sort_key() > current.sort_key():
            latest[device] = archive
    return sorted(latest.values(), key=lambda item: item.sort_key())


def merge_ref_for(archive: RemoteArchive) -> str:
    device = slugify(archive.device_id, fallback="device", max_length=24).lower()
    commit = (archive.commit or "unknown")[:8].lower()
    provider = slugify(archive.provider, fallback="provider", max_length=12).lower()
    return f"refs/vaultsync/incoming/{provider}-{device}-{commit}"


def create_provider(
    source: dict[str, Any],
    config: Config,
    console: Any = None,
) -> BaseProvider:
    """Create a provider lazily so optional dependencies stay optional."""
    source_type = str(source.get("type", "")).lower()
    try:
        if source_type == "telegram":
            from .telegram import TelegramProvider

            return TelegramProvider(source, config, console)
        if source_type == "bale":
            from .bale import BaleProvider

            return BaleProvider(source, config, console)
        if source_type == "s3":
            from .s3 import S3Provider

            return S3Provider(source, config, console)
        if source_type == "git":
            from .git import GitProvider

            return GitProvider(source, config, console)
        if source_type == "github":
            from .github import GitHubProvider

            return GitHubProvider(source, config, console)
    except ImportError as exc:
        raise ProviderUnavailable(
            f"{source_type} support is not installed ({exc}). "
            "Install the optional dependency and try again."
        ) from exc
    raise ProviderError(f"Unknown provider type: {source_type!r}")
