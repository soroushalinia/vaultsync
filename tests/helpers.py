"""Shared test helpers.

The helpers deliberately use only the public VaultSync API and real Git
repositories.  Provider tests use small in-memory fakes instead of network
services so the suite is deterministic and safe to run in CI.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from vaultsync.archive import parse_archive_filename
from vaultsync.config import Config
from vaultsync.git import Git
from vaultsync.providers import BaseProvider, ProviderCheck, ProviderError, RemoteArchive
from vaultsync.sync import SyncEngine
from vaultsync.util import parse_iso, utcnow_iso

REPO_ID = "11111111-2222-3333-4444-555555555555"
PASSWORD = "correct horse battery staple"


def init_vault(path: Path, branch: str = "main") -> Git:
    path.mkdir(parents=True, exist_ok=True)
    git = Git(path)
    git.init(branch)
    git.ensure_local_identity("Test User", "test@example.com")
    return git


def make_config(
    root: Path,
    device: str = "desktop",
    *,
    repository_id: str = REPO_ID,
    source_type: str = "s3",
    source_name: str = "memory",
    enabled: bool = True,
    password: str = PASSWORD,
    auto_commit: bool = True,
) -> Config:
    vault = root / device / "vault"
    init_vault(vault)
    config = Config(root / device / "config.json")
    config.data.update(
        {
            "vault": str(vault),
            "device_id": device,
            "branch": "main",
            "repository_id": repository_id,
            "auto_commit": auto_commit,
        }
    )
    config.set("encryption.enabled", True)
    config.set("encryption.format", "zip-aes256")
    config.set("encryption.remember_password", True)
    config.set("encryption.password", password)
    config.data["sources"] = [
        {
            "name": source_name,
            "type": source_type,
            "enabled": enabled,
            "bucket": "test-bucket",
            "prefix": "vaultsync/",
        }
    ]
    config.save()
    return config


def write_file(config: Config, name: str, content: str | bytes) -> Path:
    path = config.vault / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def commit_file(config: Config, name: str, content: str | bytes, message: str = "change") -> str:
    write_file(config, name, content)
    git = Git(config.vault, config.git_dir)
    commit = git.commit_all(message)
    assert commit
    return commit


class MemoryProvider(BaseProvider):
    """An archive provider backed by a dict shared between devices."""

    type = "s3"
    display_name = "Memory"

    def __init__(
        self,
        source: dict[str, Any],
        config: Config,
        console: Any = None,
        *,
        store: dict[str, bytes] | None = None,
    ):
        super().__init__(source, config, console)
        self.store: dict[str, bytes] = store if store is not None else {}
        self.uploads: list[str] = []
        self.downloads: list[str] = []
        self.fail_upload = False
        self.fail_list = False
        self.fail_download = False

    async def check(self) -> ProviderCheck:
        if self.fail_list:
            return ProviderCheck(False, "memory provider is unavailable")
        return ProviderCheck(True, "memory provider ready")

    async def list_archives(self) -> list[RemoteArchive]:
        if self.fail_list:
            raise ProviderError("memory provider listing failed")
        archives: list[RemoteArchive] = []
        for filename, data in self.store.items():
            parsed = parse_archive_filename(filename)
            if parsed is None:
                continue
            created = utcnow_iso()
            stamp = parsed.get("stamp", "")
            if stamp:
                try:
                    created = parse_iso(
                        f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
                        f"T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}Z"
                    ).isoformat()
                except ValueError:
                    pass
            archives.append(
                RemoteArchive(
                    source_name=self.name,
                    provider=self.type,
                    remote_id=filename,
                    device_id=parsed["device"],
                    filename=filename,
                    commit=parsed["commit"],
                    created_at=created,
                    size=len(data),
                    raw=filename,
                )
            )
        return sorted(archives, key=lambda item: item.sort_key(), reverse=True)

    async def download(
        self, archive: RemoteArchive, destination: Path, progress: Any = None
    ) -> None:
        if self.fail_download:
            raise ProviderError("memory provider download failed")
        data = self.store.get(str(archive.remote_id))
        if data is None:
            raise ProviderError("archive missing from memory store")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        self.downloads.append(str(archive.remote_id))
        if progress:
            progress(len(data), len(data))

    async def upload(self, archive_path: Path, manifest: Any, progress: Any = None) -> str:
        if self.fail_upload:
            raise ProviderError("memory provider upload failed")
        data = archive_path.read_bytes()
        self.store[archive_path.name] = data
        self.uploads.append(archive_path.name)
        if progress:
            progress(len(data), len(data))
        return archive_path.name


def memory_factory(store: dict[str, bytes]):
    def factory(source: dict[str, Any], config: Config, console: Any = None) -> MemoryProvider:
        return MemoryProvider(source, config, console, store=store)

    return factory


async def run_sync(
    config: Config,
    store: dict[str, bytes] | None = None,
    *,
    dry_run: bool = False,
    allow_mass_deletion: bool = False,
    provider: BaseProvider | None = None,
    use_memory: bool = True,
) -> Any:
    store = {} if store is None else store
    if provider is not None:
        factory = lambda source, cfg, console=None: provider  # noqa: E731
    elif use_memory:
        factory = memory_factory(store)
    else:
        from vaultsync.providers import create_provider

        factory = create_provider
    engine = SyncEngine(
        config,
        dry_run=dry_run,
        allow_mass_deletion=allow_mass_deletion,
        password_provider=lambda: PASSWORD,
        provider_factory=factory,
    )
    return await engine.run()


def run_sync_blocking(
    config: Config,
    store: dict[str, bytes] | None = None,
    *,
    dry_run: bool = False,
) -> Any:
    return asyncio.run(run_sync(config, store, dry_run=dry_run))


def make_native_config(
    root: Path, device: str, remote: Path, *, allow_plaintext: bool = True
) -> Config:
    config = make_config(root, device)
    config.data["sources"] = [
        {
            "name": "native",
            "type": "git",
            "enabled": True,
            "remote": str(remote),
            "mode": "native",
            "allow_plaintext": allow_plaintext,
        }
    ]
    config.save()
    return config


def make_encrypted_git_config(root: Path, device: str, remote: Path) -> Config:
    config = make_config(root, device)
    config.data["sources"] = [
        {
            "name": "storage",
            "type": "git",
            "enabled": True,
            "remote": str(remote),
            "mode": "encrypted",
            "storage_path": "archives",
            "storage_branch": "main",
        }
    ]
    config.save()
    return config
