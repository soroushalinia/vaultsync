"""Synchronization engine: commit, fetch, verify, merge, archive, publish."""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .archive import (
    ArchiveError,
    ArchivePasswordError,
    CreatedArchive,
    Manifest,
    create_archive,
    get_archive_password,
    open_archive,
    secure_tempdir,
)
from .config import Config, ConfigError
from .git import (
    Git,
    GitError,
    GitNotFound,
    GitStatus,
    git_available,
    git_version,
    installation_instructions,
)
from .providers import (
    BaseProvider,
    ProviderError,
    ProviderUnavailable,
    RemoteArchive,
    create_provider,
    latest_per_device,
    merge_ref_for,
)
from .safety import mass_deletion_message
from .util import redact, utcnow_iso


@dataclass
class SourceOutcome:
    name: str
    source_type: str
    phase: str
    ok: bool
    message: str
    detail: str = ""


@dataclass
class Incoming:
    source_name: str
    source_type: str
    ref: str
    device_id: str
    commit: str
    allow_unrelated: bool
    label: str


@dataclass
class SyncReport:
    started_at: str = field(default_factory=utcnow_iso)
    finished_at: str = ""
    dry_run: bool = False
    committed: str = ""
    local_changes: int = 0
    fetched: list[SourceOutcome] = field(default_factory=list)
    published: list[SourceOutcome] = field(default_factory=list)
    merges: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    archive_path: str = ""
    archive_manifest: Manifest | None = None
    status: str = "pending"
    sources: list[str] = field(default_factory=list)
    message: str = ""

    @property
    def exit_code(self) -> int:
        if self.status == "conflict":
            return 3
        if self.status in {"success", "dry-run", "local-only"}:
            return 0
        return 1

    @property
    def ok(self) -> bool:
        return self.status in {"success", "dry-run"}

    @property
    def has_failures(self) -> bool:
        return bool(self.errors) or any(not item.ok for item in self.fetched + self.published)


class SyncBusy(RuntimeError):
    """Another VaultSync process holds the repository lock."""


class SyncLock:
    """Cross-process advisory lock stored in the private configuration dir."""

    def __init__(self, config: Config):
        self.path = config.lock_path
        self._owned = False

    def _pid_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            if os.name == "nt":  # pragma: no cover - Windows
                return time.time() - self.path.stat().st_mtime < 6 * 3600
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def acquire(self) -> None:
        from .util import ensure_private_dir

        ensure_private_dir(self.path.parent)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "started": utcnow_iso(),
                "device": self.path.name,
            }
        )
        for _ in range(2):
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                stale = False
                try:
                    existing = json.loads(self.path.read_text(encoding="utf-8"))
                    pid = int(existing.get("pid", 0))
                    stale = not self._pid_alive(pid)
                except (OSError, ValueError, TypeError):
                    stale = True
                if stale:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                raise SyncBusy(
                    "Another VaultSync synchronization is already running "
                    f"(lock: {self.path}). Wait for it to finish or remove the lock "
                    "if no VaultSync process is running."
                ) from None
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            self._owned = True
            return
        raise SyncBusy(f"Could not acquire synchronization lock: {self.path}")

    def release(self) -> None:
        if not self._owned:
            return
        try:
            self.path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
        self._owned = False

    def __enter__(self) -> SyncLock:
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


class SyncEngine:
    """Coordinates one synchronization run."""

    def __init__(
        self,
        config: Config,
        *,
        console: Any = None,
        dry_run: bool = False,
        allow_mass_deletion: bool = False,
        password_provider: Callable[[], str] | None = None,
        provider_factory: Callable[[dict[str, Any], Config, Any], BaseProvider] = create_provider,
    ):
        self.config = config
        self.console = console
        self.dry_run = dry_run
        self.allow_mass_deletion = allow_mass_deletion
        self._password: str | None = None
        self._password_provider = password_provider
        self._provider_factory = provider_factory
        self.git = Git(config.vault, config.git_dir)
        self.report = SyncReport(dry_run=dry_run)
        self._providers: list[BaseProvider] = []
        self._incoming: list[Incoming] = []
        self._seen_archives: set[str] = set()
        self._seen_commits: set[str] = set()

    # ------------------------------------------------------------------ output

    def _say(self, message: str) -> None:
        if self.console is not None:
            self.console.print(message)

    def _ok(self, message: str) -> None:
        self._say(f"[green]✓[/green] {message}")

    def _warn(self, message: str) -> None:
        self.report.warnings.append(message)
        self._say(f"[yellow]![/yellow] {message}")

    def _fail(self, message: str) -> None:
        self.report.errors.append(message)
        self._say(f"[red]✗[/red] {message}")

    @contextmanager
    def _progress(self, label: str) -> Iterator[Any]:
        if self.console is None:
            yield None
            return
        try:
            from rich.progress import (
                BarColumn,
                DownloadColumn,
                Progress,
                TextColumn,
                TimeRemainingColumn,
                TransferSpeedColumn,
            )
        except Exception:  # pragma: no cover - rich is a dependency
            yield None
            return
        with Progress(
            TextColumn("[cyan]{task.description}"),
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=self.console,
            transient=True,
        ) as progress:
            task = progress.add_task(label, total=None)

            def callback(done: int, total: int | None) -> None:
                progress.update(task, completed=done, total=total)

            yield callback

    # ------------------------------------------------------------------ helpers

    def _password_for_archives(self) -> str:
        if self._password is not None:
            return self._password
        if self._password_provider is not None:
            password = self._password_provider()
        else:
            password = get_archive_password(
                self.config,
                console=self.console,
                confirm=False,
                prompt=True,
                save=not self.dry_run,
            )
        if not password:
            raise ArchivePasswordError("An archive password is required")
        self._password = password
        return password

    def _selected_sources(self, source_names: list[str] | None) -> list[dict[str, Any]]:
        if source_names:
            selected: list[dict[str, Any]] = []
            for name in source_names:
                source = self.config.source(name)
                if source is None:
                    raise ConfigError(f"Unknown source: {name}")
                selected.append(source)
            return selected
        return self.config.enabled_sources()

    def _provider(self, source: dict[str, Any]) -> BaseProvider:
        provider = self._provider_factory(source, self.config, self.console)
        self._providers.append(provider)
        return provider

    async def _close_providers(self) -> None:
        for provider in self._providers:
            try:
                await provider.close()
            except Exception:
                pass
        self._providers.clear()

    def _outcome(
        self,
        source: dict[str, Any],
        phase: str,
        ok: bool,
        message: str,
        detail: str = "",
    ) -> SourceOutcome:
        return SourceOutcome(
            name=str(source.get("name", "?")),
            source_type=str(source.get("type", "?")),
            phase=phase,
            ok=ok,
            message=redact(message, self.config.secret_values()),
            detail=redact(detail, self.config.secret_values()),
        )

    # ------------------------------------------------------------------ run

    def _commit_mass_deletion_block(self, status: GitStatus) -> str:
        """Refuse to commit when the working tree has lost most tracked files."""
        if self.allow_mass_deletion:
            return ""
        return mass_deletion_message(
            self.config,
            self.git.tracked_in_head(),
            len(status.deleted),
            action="commit",
            allow=False,
        )

    def _merge_mass_deletion_block(self, incoming: Incoming) -> str:
        """Refuse to merge an incoming branch that deletes most local files."""
        if self.allow_mass_deletion:
            return ""
        base = self.git.merge_base("HEAD", incoming.ref)
        if not base:
            # Unrelated histories are adopted explicitly and have no local
            # files to protect.
            return ""
        local_files = set(self.git.tree_files("HEAD"))
        if not local_files:
            return ""
        deleted = set(self.git.deleted_between(base, incoming.ref)) & local_files
        return mass_deletion_message(
            self.config,
            len(local_files),
            len(deleted),
            action="merge",
            allow=False,
        )

    async def run(
        self,
        source_names: list[str] | None = None,
        *,
        automatic: bool = False,
    ) -> SyncReport:
        report = self.report
        report.started_at = utcnow_iso()
        try:
            if not git_available():
                raise GitError(installation_instructions())
            if not str(self.config.vault):
                raise ConfigError("Vault path is not configured. Run 'vaultsync init'.")
            if not self.config.vault.exists():
                raise ConfigError(f"Vault directory does not exist: {self.config.vault}")
            if not self.git.is_repo():
                raise ConfigError(
                    f"Not a Git repository: {self.config.vault}. Run 'vaultsync init'."
                )
            issues = self.config.validate()
            if issues:
                raise ConfigError("; ".join(issues))
            if not self.config.repository_id:
                raise ConfigError("repository_id is missing. Run 'vaultsync init' to finish setup.")

            selected = self._selected_sources(source_names)
            report.sources = [str(source.get("name")) for source in selected]
            if self.dry_run:
                # A dry run must not rewrite Git config, switch branches, or
                # touch .git/info/exclude. Report a branch mismatch instead.
                current = self.git.current_branch()
                if self.git.has_commits() and current != self.config.branch:
                    raise ConfigError(
                        f"Current branch {current!r} does not match the configured branch "
                        f"{self.config.branch!r}. A dry run does not switch branches; "
                        "run a real synchronization or check out the configured branch."
                    )
            else:
                self.git.ensure_local_identity(self.config.author_name, self.config.author_email)
                self.git.ensure_branch(self.config.branch)
                self.git.ensure_excludes()

            operation = self.git.repo_operation()
            if operation:
                if operation == "merge":
                    conflicts = self.git.conflicts()
                    report.conflicts = conflicts
                    report.status = "conflict"
                    report.message = (
                        "A Git merge is already in progress. Resolve conflicts with "
                        "'vaultsync conflicts' and run synchronization again."
                    )
                    return report
                raise ConfigError(
                    f"An unfinished Git operation is in progress: {operation}. "
                    "Finish or abort it before synchronizing."
                )

            if self.dry_run:
                return await self._run_inner(selected, automatic=automatic, lock=False)
            with SyncLock(self.config):
                return await self._run_inner(selected, automatic=automatic, lock=True)
        except SyncBusy as exc:
            report.status = "failed"
            report.message = str(exc)
            report.errors.append(str(exc))
            return report
        except GitNotFound as exc:
            report.status = "failed"
            report.message = str(exc)
            report.errors.append(str(exc))
            return report
        except (ConfigError, GitError, ArchiveError) as exc:
            report.status = "failed"
            report.message = str(exc)
            report.errors.append(str(exc))
            return report
        except Exception as exc:  # pragma: no cover - defensive
            report.status = "failed"
            report.message = f"Unexpected error: {exc}"
            report.errors.append(report.message)
            return report
        finally:
            report.finished_at = utcnow_iso()
            await self._close_providers()

    async def _run_inner(
        self,
        selected: list[dict[str, Any]],
        *,
        automatic: bool,
        lock: bool,
    ) -> SyncReport:
        report = self.report
        status = self.git.status()
        report.local_changes = status.changes

        if status.dirty:
            block = self._commit_mass_deletion_block(status)
            if self.dry_run:
                if block:
                    self._warn(block)
                self._say(
                    f"[cyan]Dry run:[/cyan] {status.changes} local change(s) would be committed."
                )
            elif not self.config.auto_commit:
                report.status = "failed"
                report.message = (
                    f"{status.changes} local change(s) are not committed and auto_commit is off. "
                    "Commit them with 'vaultsync commit' before synchronizing."
                )
                report.errors.append(report.message)
                return report
            elif block:
                report.status = "failed"
                report.message = block
                report.errors.append(block)
                self._fail(block)
                return report
            else:
                message = f"vaultsync: auto-commit {utcnow_iso()}"
                commit = self.git.commit_all(message)
                report.committed = commit or ""
                if commit:
                    self._ok(f"Local changes committed ({commit[:7]})")
        elif not status.head and not self.dry_run:
            self._say("The vault has no commits yet.")

        # Fetch phase -------------------------------------------------------
        await self._fetch_selected(selected)

        if report.status in {"failed", "conflict"}:
            return report

        # Merge phase -------------------------------------------------------
        if not self.dry_run:
            await self._merge_incoming()
            if report.status == "conflict":
                return report
            if report.status == "failed":
                return report
        else:
            self._say(
                f"[cyan]Dry run:[/cyan] would merge {len(self._incoming)} incoming history ref(s)."
            )

        # Ensure there is a commit to archive when providers need one.
        archive_sources = [source for source in selected if not self._source_is_native(source)]
        native_sources = [source for source in selected if self._source_is_native(source)]

        if not self.git.has_commits() and not self.dry_run and selected:
            self.git.create_empty_commit("vaultsync: initialize repository")
            self._say("Created the initial Git commit.")

        # Publish phase -----------------------------------------------------
        archive: CreatedArchive | None = None
        if archive_sources and not self.dry_run:
            try:
                password = self._password_for_archives()
                archive = create_archive(self.git, self.config, password)
                report.archive_path = str(archive.path)
                report.archive_manifest = archive.manifest
                self._ok(
                    f"Encrypted AES-256 archive created ({archive.path.name}, {archive.size} bytes)"
                )
            except (ArchiveError, OSError) as exc:
                self._fail(f"Could not create encrypted archive: {exc}")

        for source in archive_sources:
            if self.dry_run:
                report.published.append(
                    self._outcome(
                        source,
                        "publish",
                        True,
                        "Would upload encrypted archive (dry run)",
                    )
                )
                continue
            if archive is None:
                report.published.append(
                    self._outcome(
                        source,
                        "publish",
                        False,
                        "Skipped because archive creation failed",
                    )
                )
                continue
            provider = self._provider_for_source(source)
            try:
                with self._progress(f"Uploading to {source.get('name')}") as callback:
                    remote_id = await provider.upload(archive.path, archive.manifest, callback)
                report.published.append(
                    self._outcome(
                        source,
                        "publish",
                        True,
                        f"Encrypted archive uploaded ({remote_id})",
                    )
                )
                self._ok(f"Uploaded encrypted archive to {source.get('name')}")
            except Exception as exc:
                message = str(exc)
                report.published.append(self._outcome(source, "publish", False, message))
                self._fail(f"{source.get('name')}: {message}")

        for source in native_sources:
            provider = self._provider_for_source(source)
            if not getattr(provider, "allow_plaintext", False):
                message = (
                    "Native Git mode sends plaintext vault history. Set allow_plaintext=true "
                    f"for source {source.get('name')!r} after reviewing the warning."
                )
                report.published.append(self._outcome(source, "publish", False, message))
                self._fail(message)
                continue
            if self.dry_run:
                report.published.append(
                    self._outcome(
                        source, "publish", True, "Would push plaintext Git history (dry run)"
                    )
                )
                continue
            try:
                detail = await provider.publish_native()
                report.published.append(
                    self._outcome(source, "publish", True, f"Pushed native Git history ({detail})")
                )
                self._ok(f"Pushed native Git history to {source.get('name')}")
            except Exception as exc:
                message = str(exc)
                report.published.append(self._outcome(source, "publish", False, message))
                self._fail(f"{source.get('name')}: {message}")

        self._finalise_status(selected)
        return report

    def _provider_for_source(self, source: dict[str, Any]) -> BaseProvider:
        name = str(source.get("name"))
        for provider in self._providers:
            if provider.name == name:
                return provider
        return self._provider(source)

    @staticmethod
    def _source_is_native(source: dict[str, Any]) -> bool:
        return source.get("type") in {"git", "github"} and source.get("mode") == "native"

    # ------------------------------------------------------------------ fetch

    async def _fetch_selected(self, selected: list[dict[str, Any]]) -> None:
        report = self.report
        for source in selected:
            try:
                provider = self._provider(source)
            except (ProviderError, ProviderUnavailable) as exc:
                outcome = self._outcome(source, "fetch", False, str(exc))
                report.fetched.append(outcome)
                self._fail(f"{source.get('name')}: {exc}")
                continue

            if getattr(provider, "is_native", False):
                try:
                    if self.dry_run:
                        check = await provider.check()
                        if not check.ok:
                            raise ProviderError(check.message)
                        report.fetched.append(
                            self._outcome(
                                source,
                                "fetch",
                                True,
                                "Native Git remote reachable (dry run, not fetched)",
                                check.detail,
                            )
                        )
                        continue
                    result = await provider.fetch_native()
                    if result is None:
                        report.fetched.append(
                            self._outcome(
                                source,
                                "fetch",
                                True,
                                "Remote branch is empty; it will be created on publish",
                            )
                        )
                        continue
                    ref, sha = result
                    if sha and sha not in self._seen_commits:
                        self._seen_commits.add(sha)
                        self._incoming.append(
                            Incoming(
                                source_name=provider.name,
                                source_type=provider.type,
                                ref=ref,
                                device_id="remote",
                                commit=sha,
                                allow_unrelated=False,
                                label=f"{provider.name} ({sha[:7]})",
                            )
                        )
                    report.fetched.append(
                        self._outcome(
                            source,
                            "fetch",
                            True,
                            f"Fetched native Git branch ({sha[:7]})",
                        )
                    )
                except Exception as exc:
                    message = str(exc)
                    report.fetched.append(self._outcome(source, "fetch", False, message))
                    self._fail(f"{source.get('name')}: {message}")
                continue

            try:
                archives = await provider.list_archives()
            except Exception as exc:
                message = str(exc)
                report.fetched.append(self._outcome(source, "fetch", False, message))
                self._fail(f"{source.get('name')}: {message}")
                continue

            candidates = latest_per_device(archives, exclude_device=self.config.device_id)
            if not candidates:
                report.fetched.append(
                    self._outcome(source, "fetch", True, "No remote archives found")
                )
                continue

            imported = 0
            details: list[str] = []
            for remote in candidates:
                key = f"{remote.device_id}:{remote.filename}"
                if key in self._seen_archives:
                    details.append(f"{remote.device_id}: already fetched")
                    continue
                self._seen_archives.add(key)
                try:
                    await self._fetch_one_archive(provider, source, remote)
                    imported += 1
                except Exception as exc:
                    message = str(exc)
                    details.append(f"{remote.device_id}: {message}")
                    self._fail(f"{source.get('name')} / {remote.device_id}: {message}")
            ok = imported > 0 or not details or all("already fetched" in item for item in details)
            report.fetched.append(
                self._outcome(
                    source,
                    "fetch",
                    ok,
                    f"Verified {imported} remote archive(s)",
                    "; ".join(details),
                )
            )

    async def _fetch_one_archive(
        self,
        provider: BaseProvider,
        source: dict[str, Any],
        remote: RemoteArchive,
    ) -> None:
        if not self.config.repository_id:
            raise ConfigError("repository_id is missing")
        password = self._password_for_archives()
        with secure_tempdir(self.config, prefix="vs-sync-") as work:
            archive_path = work / (remote.filename or "remote.zip")
            with self._progress(f"Downloading {remote.device_id}") as callback:
                await provider.download(remote, archive_path, callback)
            with open_archive(
                archive_path,
                password,
                repository_id=self.config.repository_id,
                branch=self.config.branch,
                git=self.git,
                verify_bundle=True,
            ) as opened:
                manifest = opened.manifest
                remote.commit = manifest.commit
                remote.created_at = manifest.created_at
                if manifest.commit in self._seen_commits:
                    return
                if not self.dry_run:
                    ref = merge_ref_for(remote)
                    sha = self.git.import_bundle(
                        opened.bundle_path,
                        manifest.branch,
                        ref,
                    )
                    self._seen_commits.add(sha)
                    self._incoming.append(
                        Incoming(
                            source_name=provider.name,
                            source_type=provider.type,
                            ref=ref,
                            device_id=manifest.device_id,
                            commit=sha,
                            allow_unrelated=True,
                            label=f"{provider.name} / {manifest.device_id}",
                        )
                    )
                    self._say(
                        f"Imported {manifest.device_id} history ({manifest.commit[:7]}) "
                        f"from {source.get('name')}"
                    )
                else:
                    self._say(
                        f"[cyan]Dry run:[/cyan] verified {manifest.device_id} archive "
                        f"({manifest.commit[:7]}) from {source.get('name')}"
                    )

    # ------------------------------------------------------------------ merge

    async def _merge_incoming(self) -> None:
        report = self.report
        if not self._incoming:
            return

        if not self.git.has_commits():
            first = self._incoming.pop(0)
            try:
                self.git.adopt_ref(first.ref, self.config.branch)
                report.merges.append(f"Initialized from {first.label}")
                self._ok(f"Initialized local history from {first.label}")
            except GitError as exc:
                report.status = "failed"
                report.errors.append(str(exc))
                self._fail(f"Could not initialize from remote history: {exc}")
                return

        for incoming in self._incoming:
            if self.git.is_ancestor(incoming.commit, "HEAD"):
                report.merges.append(f"{incoming.label}: already up to date")
                continue
            block = self._merge_mass_deletion_block(incoming)
            if block:
                # Do not merge the destructive history, but keep the local
                # history intact and still publish it below so the other
                # device can recover from this device's good state.
                report.warnings.append(block)
                report.merges.append(f"{incoming.label}: skipped (mass deletion)")
                self._warn(block)
                continue
            result = self.git.merge(
                incoming.ref,
                f"vaultsync: merge {incoming.source_name} / {incoming.device_id}",
                allow_unrelated=incoming.allow_unrelated,
            )
            if result.ok:
                report.merges.append(f"Merged {incoming.label}")
                self._ok(f"Merged {incoming.label}")
                continue
            if result.conflicts:
                report.conflicts = result.conflicts
                report.status = "conflict"
                report.message = (
                    "Merge conflicts detected. Resolve them with 'vaultsync conflicts' "
                    "and run synchronization again. Nothing was uploaded."
                )
                report.errors.append(report.message)
                self._fail(report.message)
                return
            report.status = "failed"
            report.errors.append(f"Merge failed for {incoming.label}: {result.message}")
            self._fail(f"Merge failed for {incoming.label}: {result.message}")
            return

    # ------------------------------------------------------------------ status

    def _finalise_status(self, selected: list[dict[str, Any]]) -> None:
        report = self.report
        if report.status in {"failed", "conflict"}:
            return
        if report.dry_run:
            report.status = "dry-run"
            report.message = "Dry run complete. Nothing was committed, merged or published."
            return
        if not selected:
            report.status = "success"
            report.message = "No synchronization sources are enabled. Local Git history is current."
            return

        published_ok = [item for item in report.published if item.ok]
        fetched_ok = [item for item in report.fetched if item.ok]
        failures = [item for item in report.fetched + report.published if not item.ok]
        if published_ok and failures:
            report.status = "partial"
            report.message = (
                f"Synchronized with {len(published_ok)} source(s), but "
                f"{len(failures)} operation(s) failed."
            )
        elif published_ok:
            report.status = "success"
            report.message = f"Synchronization completed with {len(published_ok)} source(s)."
        elif failures and fetched_ok:
            report.status = "partial"
            report.message = (
                "Remote history was fetched, but publishing failed. Local changes are "
                "committed safely; fix the provider error and synchronize again."
            )
        elif failures:
            report.status = "local-only"
            report.message = (
                "No provider was reachable. Local changes were committed safely; "
                "nothing was uploaded."
            )
            if report.committed:
                report.message += " Run synchronization again when a provider is available."
        elif fetched_ok:
            report.status = "success"
            report.message = "Remote history fetched; there was nothing new to publish."
        else:
            report.status = "success"
            report.message = "Nothing to synchronize."


def render_report(report: SyncReport, console: Any) -> None:
    """Print a compact human-readable synchronization report."""
    from rich.table import Table

    status_colors = {
        "success": "green",
        "partial": "yellow",
        "local-only": "yellow",
        "conflict": "red",
        "failed": "red",
        "dry-run": "cyan",
        "pending": "white",
    }
    color = status_colors.get(report.status, "white")
    console.print()
    console.print(f"[bold {color}]Synchronization: {report.status.upper()}[/bold {color}]")
    if report.message:
        console.print(report.message)

    rows = report.fetched + report.published
    if rows:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("Source")
        table.add_column("Phase")
        table.add_column("Result")
        table.add_column("Detail", overflow="fold")
        for item in rows:
            marker = "[green]OK[/green]" if item.ok else "[red]FAIL[/red]"
            detail = item.detail or item.message
            table.add_row(item.name, item.phase, marker, detail)
        console.print(table)

    if report.merges:
        console.print("[bold]Merged histories[/bold]")
        for merge in report.merges:
            console.print(f"  · {merge}")
    if report.conflicts:
        console.print("[bold red]Conflicts[/bold red]")
        for conflict in report.conflicts:
            console.print(f"  · {conflict}")
        console.print("Run [bold]vaultsync conflicts[/bold] to resolve them.")
    if report.archive_path:
        console.print(f"Archive: [dim]{report.archive_path}[/dim]")
    if report.errors and report.status not in {"failed", "conflict"}:
        console.print("[yellow]Warnings:[/yellow]")
        for error in report.errors:
            console.print(f"  · {error}")


def doctor_git_checks(config: Config) -> list[dict[str, Any]]:
    """Basic Git diagnostics shared by the doctor command."""
    checks: list[dict[str, Any]] = []
    checks.append(
        {
            "name": "Git executable",
            "ok": git_available(),
            "detail": git_version() if git_available() else installation_instructions(),
        }
    )
    if not git_available() or not str(config.vault):
        return checks
    git = Git(config.vault, config.git_dir)
    checks.append(
        {
            "name": "Vault repository",
            "ok": git.is_repo(),
            "detail": str(config.vault) if git.is_repo() else "not a Git repository",
        }
    )
    if git.is_repo():
        status = git.status()
        checks.append(
            {
                "name": "Working tree",
                "ok": not status.merge_in_progress,
                "detail": (
                    f"branch {status.branch or '(unborn)'}, {status.changes} change(s)"
                    if not status.merge_in_progress
                    else "merge in progress"
                ),
            }
        )
    return checks
