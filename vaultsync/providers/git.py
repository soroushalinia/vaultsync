"""Native Git and encrypted-Git-storage provider."""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..archive import parse_archive_filename
from ..config import Config
from ..git import Git, GitError
from ..util import ensure_private_dir, parse_iso, slugify, utcnow_iso
from . import (
    BaseProvider,
    ProgressCallback,
    ProviderCheck,
    ProviderError,
    RemoteArchive,
)


def validate_remote_url(url: str) -> str:
    """Accept ordinary Git transports; reject shell-looking values."""
    value = str(url or "").strip()
    if not value:
        raise ProviderError("A Git remote URL is required")
    if any(char in value for char in ("\n", "\r", "\0")):
        raise ProviderError("Invalid Git remote URL")
    allowed = (
        "ssh://",
        "git@",
        "https://",
        "http://",
        "git://",
        "file://",
        "/",
        "./",
        "../",
        "~",
    )
    if value.startswith(allowed) or (len(value) > 2 and value[1:3] == ":\\"):
        return value
    # host:path is a valid scp-like SSH remote.
    if ":" in value and not value.startswith("-"):
        return value
    raise ProviderError(f"Unsupported Git remote URL: {value!r}")


class GitProvider(BaseProvider):
    type = "git"
    display_name = "Git"

    def __init__(self, source: dict[str, Any], config: Config, console: Any = None):
        super().__init__(source, config, console)
        self.mode = str(source.get("mode") or "native")
        if self.mode not in {"native", "encrypted"}:
            raise ProviderError(f"Unknown Git mode: {self.mode!r}")
        self.remote_url = validate_remote_url(str(source.get("remote") or ""))
        self.ssh_key = str(source.get("ssh_key") or "") or None
        self.storage_branch = str(source.get("storage_branch") or "main")
        self.storage_path = self._safe_storage_path(str(source.get("storage_path") or "archives"))
        self._cache: Git | None = None

    @property
    def is_native(self) -> bool:
        return self.mode == "native"

    @property
    def allow_plaintext(self) -> bool:
        return bool(self.source.get("allow_plaintext", False))

    @property
    def remote_name(self) -> str:
        return f"vaultsync-{slugify(self.name, fallback='git', max_length=24)}"

    @property
    def cache_dir(self) -> Path:
        return self.config.cache_dir / "git" / slugify(self.name, fallback="git")

    @staticmethod
    def _safe_storage_path(value: str) -> str:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ProviderError(
                "storage_path must be a relative path inside the storage repository"
            )
        return str(path).strip("/") or "archives"

    def _vault_git(self) -> Git:
        return Git(
            self.config.vault,
            self.config.git_dir,
            timeout=120,
            ssh_key=self.ssh_key,
        )

    # ------------------------------------------------------------------ storage repo

    def _storage_git(self) -> Git:
        if self._cache is not None:
            return self._cache
        ensure_private_dir(self.cache_dir.parent)
        git = Git(self.cache_dir, timeout=120, ssh_key=self.ssh_key)
        if not git.is_repo():
            if self.cache_dir.exists() and any(self.cache_dir.iterdir()):
                raise ProviderError(
                    f"Git storage cache exists but is not a repository: {self.cache_dir}"
                )
            git.init(self.storage_branch, ensure_excludes=False)
        git.ensure_local_identity("VaultSync", "vaultsync@localhost")
        git.ensure_remote("origin", self.remote_url)
        self._cache = git
        return git

    def _storage_sync(self) -> None:
        git = self._storage_git()
        try:
            remote_sha = git.remote_branch_sha("origin", self.storage_branch)
        except GitError as exc:
            raise ProviderError(f"Cannot reach Git storage remote: {exc}") from exc
        if not remote_sha:
            return
        try:
            git.fetch_remote("origin", self.storage_branch)
        except GitError as exc:
            raise ProviderError(f"Cannot fetch Git storage remote: {exc}") from exc
        tracking = f"refs/remotes/origin/{self.storage_branch}"
        if not git.branch_exists(self.storage_branch):
            git.run("checkout", "-B", self.storage_branch, tracking, check=True)
            return
        if git.is_ancestor(tracking, "HEAD"):
            return
        result = git.merge(tracking, "vaultsync: update encrypted storage")
        if not result.ok:
            if result.conflicts:
                git.abort_merge()
            raise ProviderError(
                "Encrypted storage repository has conflicting changes. "
                "Inspect the local cache or remove it and sync again."
            )

    def _storage_push(self) -> None:
        git = self._storage_git()
        for attempt in range(max(1, self.config.retries)):
            ok, output = git.push("origin", self.storage_branch)
            if ok:
                return
            if "non-fast-forward" not in output and "rejected" not in output.lower():
                raise ProviderError(f"Git storage push failed: {output}")
            self._storage_sync()
            if attempt == max(1, self.config.retries) - 1:
                raise ProviderError(
                    "Git storage push was rejected because another device changed the "
                    "storage repository. Re-run synchronization."
                )

    # ------------------------------------------------------------------ native mode

    def _native_fetch(self) -> tuple[str, str] | None:
        git = self._vault_git()
        git.ensure_remote(self.remote_name, self.remote_url)
        try:
            sha = git.remote_branch_sha(self.remote_name, self.config.branch)
        except GitError as exc:
            raise ProviderError(f"Cannot reach Git remote: {exc}") from exc
        if not sha:
            return None
        try:
            git.fetch_remote(self.remote_name, self.config.branch)
        except GitError as exc:
            raise ProviderError(f"Cannot fetch Git remote: {exc}") from exc
        return f"refs/remotes/{self.remote_name}/{self.config.branch}", sha

    async def fetch_native(self) -> tuple[str, str] | None:
        return await asyncio.to_thread(self._native_fetch)

    def _native_push(self) -> str:
        git = self._vault_git()
        git.ensure_remote(self.remote_name, self.remote_url)
        ok, output = git.push(self.remote_name, self.config.branch)
        if not ok:
            raise ProviderError(
                "Git push was rejected. VaultSync never force-pushes; fetch and merge "
                f"the remote first. Git said: {output}"
            )
        return output or "pushed"

    async def publish_native(self) -> str:
        if not self.allow_plaintext:
            raise ProviderError(
                "Native Git mode sends plaintext vault history. Set "
                f"'allow_plaintext' to true for source {self.name!r} after reviewing the warning."
            )
        return await asyncio.to_thread(self._native_push)

    # ------------------------------------------------------------------ provider API

    async def check(self) -> ProviderCheck:
        def _check() -> ProviderCheck:
            try:
                if self.is_native:
                    git = self._vault_git()
                    git.ensure_remote(self.remote_name, self.remote_url)
                    sha = git.remote_branch_sha(self.remote_name, self.config.branch)
                    detail = f"remote branch: {self.config.branch}"
                    if sha:
                        detail += f" ({sha[:7]})"
                    else:
                        detail += " (will be created)"
                    if not self.allow_plaintext:
                        detail += " · plaintext push requires explicit authorization"
                    return ProviderCheck(True, f"Git remote reachable: {self.remote_url}", detail)
                self._storage_sync()
                return ProviderCheck(
                    True,
                    f"Encrypted Git storage reachable: {self.remote_url}",
                    detail=f"storage branch: {self.storage_branch}",
                )
            except ProviderError as exc:
                return ProviderCheck(False, str(exc))
            except GitError as exc:
                return ProviderCheck(False, f"Git error: {exc}")

        return await asyncio.to_thread(_check)

    async def list_archives(self) -> list[RemoteArchive]:
        if self.is_native:
            raise ProviderError("Native Git sources do not use encrypted archives")

        def _list() -> list[RemoteArchive]:
            self._storage_sync()
            root = self._storage_git().worktree / self.storage_path / self.config.repository_id
            if not root.is_dir():
                return []
            latest: dict[str, RemoteArchive] = {}
            for path in root.glob("*/*.zip"):
                parsed = parse_archive_filename(path.name)
                if parsed is None:
                    continue
                device = path.parent.name
                try:
                    stat = path.stat()
                    modified = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
                except OSError:
                    modified = utcnow_iso()
                created = modified
                if parsed.get("stamp"):
                    try:
                        created = parse_iso(
                            f"{parsed['stamp'][:4]}-{parsed['stamp'][4:6]}-{parsed['stamp'][6:8]}"
                            f"T{parsed['stamp'][9:11]}:{parsed['stamp'][11:13]}:"
                            f"{parsed['stamp'][13:15]}Z"
                        ).isoformat()
                    except ValueError:
                        pass
                archive = RemoteArchive(
                    source_name=self.name,
                    provider=self.type,
                    remote_id=str(path.relative_to(self._storage_git().worktree)),
                    device_id=parsed.get("device") or device,
                    filename=path.name,
                    commit=parsed.get("commit") or "",
                    created_at=created,
                    size=path.stat().st_size if path.exists() else None,
                    raw=path,
                )
                current = latest.get(archive.device_id)
                if current is None or archive.sort_key() > current.sort_key():
                    latest[archive.device_id] = archive
            return sorted(latest.values(), key=lambda item: item.sort_key(), reverse=True)

        return await asyncio.to_thread(_list)

    async def download(
        self,
        archive: RemoteArchive,
        destination: Path,
        progress: ProgressCallback | None = None,
    ) -> None:
        def _copy() -> None:
            source = (
                Path(archive.raw)
                if archive.raw
                else self._storage_git().worktree / archive.remote_id
            )
            if not source.is_file():
                raise ProviderError(f"Archive disappeared from the storage cache: {source}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            total = source.stat().st_size
            copied = 0
            with open(source, "rb") as src, open(destination, "wb") as dst:
                while True:
                    block = src.read(1024 * 1024)
                    if not block:
                        break
                    dst.write(block)
                    copied += len(block)
                    if progress:
                        progress(copied, total)
            if progress and copied == 0:
                progress(0, total)

        await asyncio.to_thread(_copy)

    async def upload(
        self,
        archive_path: Path,
        manifest: Any,
        progress: ProgressCallback | None = None,
    ) -> str:
        if self.is_native:
            raise ProviderError("Native Git sources do not accept encrypted archives")
        if archive_path.suffix.lower() != ".zip":
            raise ProviderError("Encrypted Git storage only accepts .zip archives")

        def _upload() -> str:
            git = self._storage_git()
            self._storage_sync()
            relative = (
                Path(self.storage_path)
                / self.config.repository_id
                / manifest.device_id
                / archive_path.name
            )
            target = git.worktree / relative
            ensure_private_dir(target.parent)
            if target.exists():
                raise ProviderError(
                    f"Archive already exists in storage: {relative}. Archives are immutable."
                )
            shutil.copy2(archive_path, target)
            # Force-add so an old cache with vaultsync-*.zip excludes still works.
            git.run("add", "-f", "--", str(relative), check=True)
            commit = git.commit(f"vaultsync: add archive {archive_path.name}")
            if commit is None:
                raise ProviderError("Archive was not added to the storage repository")
            self._storage_push()
            if progress:
                size = archive_path.stat().st_size
                progress(size, size)
            return str(relative)

        return await asyncio.to_thread(_upload)

    async def close(self) -> None:
        self._cache = None
