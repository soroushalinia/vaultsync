"""VaultSync command-line interface and interactive menu."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sys
import uuid
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__, ui
from .archive import ArchiveError, get_archive_password
from .config import Config, ConfigError, default_config_path
from .git import (
    Git,
    GitError,
    GitStatus,
)
from .providers import ProviderError, ProviderUnavailable, create_provider
from .recovery import apply_recovery, plan_recovery
from .safety import mass_deletion_message
from .sync import SyncEngine, SyncReport, doctor_git_checks, render_report
from .util import is_android, is_termux, mask_phone, slugify, utcnow_iso

# --------------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vaultsync",
        description="Git-powered, encrypted, multi-provider synchronization for "
        "Obsidian vaults and local directories.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", help="Path to config.json")
    parser.add_argument("--no-color", action="store_true", help="Disable colored output")
    sub = parser.add_subparsers(dest="command")

    init = sub.add_parser("init", help="Initialize a vault and configuration")
    init.add_argument("--vault", help="Vault directory")
    init.add_argument("--device", help="Device identifier")
    init.add_argument("--branch", default="", help="Synchronization branch")
    init.add_argument("--no-encryption", action="store_true", help="Disable encrypted archives")
    init.add_argument("--git-dir", help="Store Git metadata outside the vault")

    sync = sub.add_parser("sync", help="Synchronize now")
    sync.add_argument("--source", action="append", default=[], help="Source name (repeatable)")
    sync.add_argument("--all", action="store_true", help="Use all enabled sources")
    sync.add_argument("--dry-run", action="store_true", help="Do not modify or publish anything")
    sync.add_argument(
        "--allow-mass-deletion",
        action="store_true",
        help="Allow committing or merging a large file deletion (safety override)",
    )

    status = sub.add_parser("status", help="Show repository and source status")
    status.add_argument("--json", action="store_true", help="Machine-readable output")

    log = sub.add_parser("log", help="Show Git history")
    log.add_argument("-n", "--number", type=int, default=20, help="Number of commits")

    diff = sub.add_parser("diff", help="Show a Git diff")
    diff.add_argument("rev", nargs="?", default="", help="Revision to compare with")
    diff.add_argument("--staged", action="store_true", help="Show staged changes")

    restore = sub.add_parser("restore", help="Restore a file from Git")
    restore.add_argument("path", nargs="?", default="", help="File to restore")
    restore.add_argument("--rev", default="HEAD", help="Revision (default: HEAD)")

    recover = sub.add_parser("recover", help="Restore vault files missing from the working tree")
    recover.add_argument(
        "--rev", default="", help="Use this commit instead of searching local history"
    )
    recover.add_argument("--dry-run", action="store_true", help="Only show what would be restored")
    recover.add_argument("-y", "--yes", action="store_true", help="Do not ask for confirmation")
    recover.add_argument(
        "--sync", action="store_true", help="Synchronize after committing the recovered files"
    )

    commit = sub.add_parser("commit", help="Commit local changes")
    commit.add_argument("-m", "--message", default="", help="Commit message")
    commit.add_argument(
        "--allow-mass-deletion",
        action="store_true",
        help="Allow committing a large file deletion (safety override)",
    )

    conflicts = sub.add_parser("conflicts", help="Resolve an in-progress merge")
    conflicts.add_argument("--abort", action="store_true", help="Abort the merge")

    login = sub.add_parser("login", help="Authenticate a provider")
    login.add_argument("provider", nargs="?", choices=["telegram", "github", "bale"])
    login.add_argument("--account", default="", help="Account name")
    login.add_argument("--profile", default="", help="Telegram API profile")

    sub.add_parser("accounts", help="List configured accounts")
    sub.add_parser("sources", help="List configured sources")
    sub.add_parser("configure", help="Open the interactive configuration menu")
    sub.add_parser("settings", help="Edit settings")
    doctor = sub.add_parser("doctor", help="Run diagnostics")
    doctor.add_argument("--network", action="store_true", help="Also run live provider checks")
    doctor.add_argument("--json", action="store_true", help="Machine-readable output")

    return parser


# --------------------------------------------------------------------------- app


class App:
    def __init__(self, config: Config, *, no_color: bool = False):
        self.config = config
        self.console: Console = ui.console(no_color)
        self._last_report: SyncReport | None = None

    # ------------------------------------------------------------------ load

    @classmethod
    def load(cls, path: str | Path | None, *, no_color: bool = False) -> App:
        return cls(Config.load(path), no_color=no_color)

    def save(self) -> None:
        try:
            self.config.save()
        except OSError as exc:
            self.console.print(f"[red]Cannot save configuration: {exc}[/red]")
            raise

    def git(self) -> Git:
        return Git(self.config.vault, self.config.git_dir)

    def status(self) -> GitStatus:
        if not str(self.config.vault) or not self.config.vault.exists():
            return GitStatus()
        git = self.git()
        if not git.is_repo():
            return GitStatus()
        return git.status()

    def require_repo(self) -> Git:
        if not str(self.config.vault):
            raise ConfigError("Vault path is not configured. Run 'vaultsync init'.")
        if not self.config.vault.exists():
            raise ConfigError(f"Vault directory does not exist: {self.config.vault}")
        git = self.git()
        if not git.is_repo():
            raise ConfigError(f"{self.config.vault} is not a Git repository. Run 'vaultsync init'.")
        return git

    # ------------------------------------------------------------------ first run

    def first_run(self) -> None:
        if not ui.is_interactive():
            raise ConfigError(
                "VaultSync is not configured and stdin is not interactive. "
                "Run 'vaultsync init --vault /path/to/vault'."
            )
        self.console.print(
            Panel(
                "Welcome to VaultSync.\n\n"
                "This wizard creates a private configuration file, initializes a real Git "
                "repository, and prepares encrypted synchronization.\n\n"
                "[yellow]Never share config.json, session files, or your archive password.[/yellow]",
                title="First run",
                border_style="cyan",
            )
        )
        self.init_wizard(
            argparse.Namespace(
                vault=None, device=None, branch="", no_encryption=False, git_dir=None
            )
        )
        if ui.confirm(
            "Configure a synchronization source now?", default=False, console=self.console
        ):
            self.manage_sources()

    def init_wizard(self, args: argparse.Namespace) -> None:
        termux_hint = ""
        if is_termux():
            termux_hint = (
                "\nTip: run 'termux-setup-storage' once so Termux can read "
                "/storage/emulated/0/Documents."
            )
        default_vault = self.config.data.get("vault") or ""
        if not default_vault:
            candidate = Path("/storage/emulated/0/Documents/Obsidian")
            default_vault = (
                str(candidate)
                if is_termux() and candidate.parent.exists()
                else "~/Documents/Obsidian"
            )

        vault_value = args.vault or default_vault
        if not args.vault and ui.is_interactive():
            self.console.print(termux_hint)
            vault_value = ui.ask(
                "Vault directory",
                default=str(Path(default_vault).expanduser()),
                console=self.console,
            )
        vault = Path(vault_value).expanduser()
        if vault.exists() and not vault.is_dir():
            raise ConfigError(f"Vault path is not a directory: {vault}")
        if not vault.exists():
            if ui.is_interactive() and not ui.confirm(
                f"Create {vault}?", default=True, console=self.console
            ):
                raise ConfigError("Initialization cancelled")
            vault.mkdir(parents=True, exist_ok=True)

        device = args.device or self.config.data.get("device_id") or "desktop"
        branch = args.branch or self.config.data.get("branch") or "main"
        if ui.is_interactive():
            device = ui.ask("Device identifier", default=str(device), console=self.console)
            branch = ui.ask("Synchronization branch", default=str(branch), console=self.console)
        device = slugify(device, fallback="desktop", max_length=32)
        branch = str(branch).strip() or "main"
        if any(char.isspace() for char in branch) or branch.startswith("-"):
            raise ConfigError(f"Invalid branch name: {branch!r}")

        git_dir_value = args.git_dir or self.config.data.get("git_dir") or ""
        git_dir = Path(git_dir_value).expanduser() if git_dir_value else None
        git = Git(vault, git_dir)
        existed = git.is_repo()
        if existed:
            current = git.current_branch()
            if current and git.has_commits():
                if branch != current:
                    self.console.print(
                        f"[yellow]Existing repository is on branch {current!r}; "
                        f"using that branch.[/yellow]"
                    )
                branch = current
            self.console.print(f"[green]Using existing Git repository:[/green] {vault}")
        else:
            git.init(branch)
            self.console.print(f"[green]Initialized Git repository:[/green] {vault}")
        git.ensure_local_identity(self.config.author_name, self.config.author_email)
        git.ensure_excludes()

        self.config.data.update(
            {
                "vault": str(vault),
                "device_id": device,
                "branch": branch,
                "git_dir": str(git_dir) if git_dir else "",
            }
        )
        if not self.config.repository_id:
            self.config.data["repository_id"] = str(uuid.uuid4())
        if not args.no_encryption:
            self.config.set("encryption.enabled", True)
            self.config.set("encryption.format", "zip-aes256")
            if ui.is_interactive():
                remember = ui.confirm(
                    "Remember the archive password in config.json? "
                    "This is less secure, but convenient.",
                    default=bool(self.config.remember_password),
                    console=self.console,
                )
                self.config.set("encryption.remember_password", remember)
                if remember:
                    self.console.print(
                        "[yellow]The password will be stored as plaintext in "
                        f"{self.config.path} (mode 0600).[/yellow]"
                    )
                    get_archive_password(
                        self.config,
                        confirm=True,
                        prompt=True,
                        console=self.console,
                        save=True,
                    )
                elif self.config.get("encryption.password"):
                    self.config.set("encryption.password", "")
        else:
            self.config.set("encryption.enabled", False)

        self.save()
        self.console.print()
        self.console.print("[bold green]VaultSync is ready.[/bold green]")
        self.console.print(f"Config: [dim]{self.config.path}[/dim]")
        self.console.print(f"Repository id: [dim]{self.config.repository_id}[/dim]")
        self.console.print(
            "Next: authenticate a provider with [bold]vaultsync login telegram[/bold], "
            "[bold]vaultsync login github[/bold], or configure S3/Git."
        )

    # ------------------------------------------------------------------ interactive

    def interactive(self) -> int:
        while True:
            try:
                status = self.status()
            except Exception as exc:
                self.console.print(f"[red]Cannot read repository: {exc}[/red]")
                status = GitStatus()
            self.console.print()
            ui.render_menu(self.config, status)
            raw = ui.ask("Select", allow_empty=True, console=self.console)
            if raw in {"0", "q", "quit", "exit"}:
                self.console.print("[dim]Bye.[/dim]")
                return 0
            try:
                number = int(raw)
            except ValueError:
                self.console.print("[yellow]Enter a menu number.[/yellow]")
                continue
            try:
                if number == 1:
                    self.sync(automatic=True)
                elif number == 2:
                    self.provider_menu("telegram")
                elif number == 3:
                    self.provider_menu("git")
                elif number == 4:
                    self.provider_menu("github")
                elif number == 5:
                    self.provider_menu("s3")
                elif number == 6:
                    self.provider_menu("bale")
                elif number == 7:
                    self.show_status()
                elif number == 8:
                    self.commit_interactive()
                elif number == 9:
                    self.show_log()
                elif number == 10:
                    self.show_diff()
                elif number == 11:
                    self.restore_interactive()
                elif number == 12:
                    self.conflicts_interactive()
                elif number == 13:
                    self.manage_sources()
                elif number == 14:
                    self.manage_accounts()
                elif number == 15:
                    self.settings_menu()
                elif number == 16:
                    self.doctor()
                else:
                    self.console.print("[yellow]Invalid selection.[/yellow]")
                    continue
            except (KeyboardInterrupt, EOFError):
                self.console.print("\n[dim]Cancelled.[/dim]")
            except (ConfigError, GitError, ArchiveError, ProviderError, ProviderUnavailable) as exc:
                self.console.print(f"[red]{escape(str(exc))}[/red]")
            except Exception as exc:  # pragma: no cover - defensive
                self.console.print(f"[red]Unexpected error: {escape(str(exc))}[/red]")
            ui.pause(self.console)

    # ------------------------------------------------------------------ sync

    def sync(
        self,
        sources: list[str] | None = None,
        *,
        automatic: bool = False,
        dry_run: bool = False,
        allow_mass_deletion: bool = False,
    ) -> SyncReport:
        self.require_repo()
        if not self.config.repository_id:
            self.console.print(
                "[red]repository_id is missing. Run 'vaultsync init' to repair the configuration.[/red]"
            )
            return SyncReport(
                status="failed", message="repository_id missing", errors=["repository_id missing"]
            )
        selected = [self.config.source(name) for name in sources or []]
        selected = [source for source in selected if source is not None]
        if sources:
            missing = [name for name in sources if self.config.source(name) is None]
            for name in missing:
                self.console.print(f"[red]Unknown source: {name}[/red]")
            if missing:
                return SyncReport(status="failed", message="Unknown source", errors=missing)
        else:
            selected = self.config.enabled_sources()

        self.ensure_native_authorization(selected)
        self.console.print("[cyan]Synchronizing" + (" (dry run)" if dry_run else "") + "…[/cyan]")
        engine = SyncEngine(
            self.config,
            console=self.console,
            dry_run=dry_run,
            allow_mass_deletion=allow_mass_deletion,
        )
        report = asyncio.run(
            engine.run([str(source.get("name")) for source in selected], automatic=automatic)
        )
        render_report(report, self.console)
        self.record_sync(report)
        self._last_report = report
        return report

    def ensure_native_authorization(self, sources: list[dict[str, Any]]) -> None:
        for source in sources:
            if source.get("type") not in {"git", "github"}:
                continue
            if source.get("mode") != "native" or source.get("allow_plaintext"):
                continue
            self.console.print()
            self.console.print(
                Panel(
                    "Native Git mode pushes the actual vault commits, including note contents "
                    "and commit messages, to a Git remote. It does NOT provide client-side "
                    "encryption.\n\n"
                    "Only continue if the remote is private and you accept plaintext history.",
                    title=f"Plaintext authorization: {source.get('name')}",
                    border_style="yellow",
                )
            )
            if ui.confirm(
                "Authorize plaintext Git history for this source?",
                default=False,
                console=self.console,
            ):
                self.config.update_source(str(source.get("name")), {"allow_plaintext": True})
                source["allow_plaintext"] = True
                self.console.print(
                    "[yellow]Plaintext authorization saved for this source.[/yellow]"
                )

    def record_sync(self, report: SyncReport) -> None:
        self.config.data["last_sync"] = {
            "at": report.finished_at or utcnow_iso(),
            "status": report.status,
            "sources": report.sources,
            "message": report.message,
        }
        try:
            self.save()
        except OSError:
            pass

    def provider_menu(self, source_type: str) -> None:
        labels = {
            "telegram": "Telegram",
            "git": "Git SSH / HTTPS",
            "github": "GitHub",
            "s3": "S3",
            "bale": "Bale (Experimental)",
        }
        while True:
            self.console.print()
            self.console.print(f"[bold]{labels.get(source_type, source_type)}[/bold]")
            sources = self.config.sources_of_type(source_type)
            options: list[tuple[str, str]] = []
            if sources:
                table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
                table.add_column("#", justify="right", width=3)
                table.add_column("Source")
                table.add_column("State")
                table.add_column("Details", overflow="fold")
                for index, source in enumerate(sources, start=1):
                    state = "enabled" if source.get("enabled") else "disabled"
                    table.add_row(
                        str(index),
                        str(source.get("name")),
                        state,
                        ui.source_detail(source),
                    )
                    options.append(
                        (
                            f"Sync {source.get('name')}",
                            f"sync:{source.get('name')}",
                        )
                    )
                self.console.print(table)
            else:
                self.console.print("[dim]No sources of this type configured.[/dim]")
            options.append(("Add source", "add"))
            if source_type in {"telegram", "github", "bale"}:
                options.append(("Manage accounts", "accounts"))
            options.append(("Back", ""))
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "add":
                self.add_source(source_type)
            elif choice == "accounts":
                self.manage_accounts(source_type)
            elif choice.startswith("sync:"):
                self.sync([choice.split(":", 1)[1]], automatic=False)

    # ------------------------------------------------------------------ status/log/diff

    def show_status(self, as_json: bool = False) -> int:
        git = self.git()
        if not str(self.config.vault) or not git.is_repo():
            if as_json:
                print(json.dumps({"configured": False, "config": str(self.config.path)}, indent=2))
            else:
                self.console.print(
                    f"[yellow]Vault is not initialized: {self.config.vault or '(not set)'}[/yellow]"
                )
                self.console.print("Run [bold]vaultsync init[/bold].")
            return 1
        status = git.status()
        if as_json:
            payload = {
                "config": str(self.config.path),
                "vault": str(self.config.vault),
                "repository_id": self.config.repository_id,
                "device_id": self.config.device_id,
                "branch": status.branch,
                "head": status.head,
                "changes": status.changes,
                "conflicts": status.conflicts,
                "merge_in_progress": status.merge_in_progress,
                "sources": [
                    {
                        "name": source.get("name"),
                        "type": source.get("type"),
                        "enabled": bool(source.get("enabled")),
                        "configured": ui.source_configured(self.config, source),
                    }
                    for source in self.config.sources
                ],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            ui.render_status(self.config, status, self.console)
        return 0

    def show_log(self, number: int = 20) -> int:
        git = self.require_repo()
        ui.render_history(git.log(number), self.console)
        return 0

    def show_diff(self, rev: str = "", staged: bool = False) -> int:
        git = self.require_repo()
        output = git.diff(rev=rev or None, staged=staged)
        if not output:
            output = git.diff(staged=True)
        if not output:
            self.console.print("[dim]No differences.[/dim]")
            return 0
        self.console.print(Text(output))
        return 0

    def commit_interactive(self, message: str = "", *, allow_mass_deletion: bool = False) -> int:
        git = self.require_repo()
        status = git.status()
        if not status.changes:
            self.console.print("[dim]Nothing to commit.[/dim]")
            return 0
        block = mass_deletion_message(
            self.config,
            git.tracked_in_head(),
            len(status.deleted),
            action="commit",
            allow=allow_mass_deletion,
        )
        if block:
            self.console.print(f"[red]{escape(block)}[/red]")
            return 1
        if not message:
            message = ui.ask(
                "Commit message",
                default=f"vaultsync: manual commit {utcnow_iso()}",
                console=self.console,
            )
        commit = git.commit_all(message)
        if commit:
            self.console.print(f"[green]Committed[/green] {commit[:7]}")
        else:
            self.console.print("[dim]Nothing to commit.[/dim]")
        return 0

    def restore_interactive(self, path: str = "", rev: str = "HEAD") -> int:
        git = self.require_repo()
        if not path:
            status = git.status()
            files = status.staged + status.modified + status.deleted
            # De-duplicate while preserving order.
            files = list(dict.fromkeys(files))
            if not files:
                self.console.print("[dim]No tracked changes to restore.[/dim]")
                return 0
            options = [(file, file) for file in files]
            options.append(("Cancel", ""))
            path = ui.choose("Restore which file?", options, console=self.console)
            if not path:
                return 0
        self.console.print(f"Restore [bold]{escape(path)}[/bold] from [cyan]{escape(rev)}[/cyan]?")
        if not ui.confirm(
            "This overwrites the working-tree file.", default=False, console=self.console
        ):
            return 0
        git.restore(path, rev)
        self.console.print(f"[green]Restored[/green] {escape(path)}")
        return 0

    def recover(
        self, rev: str = "", *, dry_run: bool = False, yes: bool = False, sync: bool = False
    ) -> int:
        """Restore files that are present in local history but gone from the vault."""
        git = self.require_repo()
        status = git.status()
        if status.merge_in_progress or status.conflicts:
            self.console.print(
                "[red]A merge is in progress. Resolve or abort it with "
                "'vaultsync conflicts' before recovering files.[/red]"
            )
            return 1

        plan = plan_recovery(git, rev=rev)
        if not plan.needed:
            self.console.print(
                "[green]No missing files found.[/green] The working tree already "
                "contains every file from the most complete local commit."
            )
            if sync and not dry_run:
                return self.sync(None, automatic=True).exit_code
            return 0

        self.console.print(
            f"Recovery source: [cyan]{escape(plan.short)}[/cyan] {escape(plan.subject)}"
        )
        self.console.print(
            f"History has [bold]{len(plan.files)}[/bold] file(s); "
            f"[yellow]{len(plan.missing)}[/yellow] are missing from the vault."
        )
        if dry_run:
            for path in plan.missing[:20]:
                self.console.print(f"  · {escape(path)}")
            if len(plan.missing) > 20:
                self.console.print(f"  … and {len(plan.missing) - 20} more")
            self.console.print("[cyan]Dry run:[/cyan] nothing was restored or committed.")
            return 0

        if (
            not yes
            and ui.is_interactive()
            and not ui.confirm(
                f"Restore {len(plan.missing)} file(s) and commit them?",
                default=True,
                console=self.console,
            )
        ):
            return 0

        commit = apply_recovery(git, plan)
        if not commit:
            self.console.print("[yellow]Nothing could be restored.[/yellow]")
            return 1
        self.console.print(
            f"[green]Restored {len(plan.missing)} file(s)[/green] and committed "
            f"[cyan]{commit[:7]}[/cyan]."
        )

        if sync:
            return self.sync(None, automatic=True).exit_code
        self.console.print(
            "Next: run [bold]vaultsync sync --all[/bold] to publish the recovery commit."
        )
        return 0

    # ------------------------------------------------------------------ conflicts

    def conflicts_interactive(self, abort: bool = False) -> int:
        git = self.require_repo()
        if abort:
            if not git.merge_in_progress():
                self.console.print("[dim]No merge is in progress.[/dim]")
                return 0
            if ui.confirm(
                "Abort the merge and discard the merge result?", default=False, console=self.console
            ):
                git.abort_merge()
                self.console.print("[yellow]Merge aborted.[/yellow]")
            return 0
        if not git.merge_in_progress() and not git.conflicts():
            self.console.print("[green]No conflicts.[/green]")
            return 0
        while True:
            conflicts = git.conflicts()
            if not conflicts:
                self.console.print("[green]All conflicts are resolved.[/green]")
                if ui.confirm("Finish the merge commit?", default=True, console=self.console):
                    commit = git.finish_merge()
                    self.console.print(f"[green]Merge completed[/green] {commit[:7]}")
                return 0
            self.console.print()
            self.console.print("[bold red]Merge conflict detected[/bold red]")
            for path in conflicts:
                self.console.print(f"  · {escape(path)}")
            options = [(path, path) for path in conflicts]
            options.extend(
                [
                    ("Finish merge", "__finish__"),
                    ("Abort merge", "__abort__"),
                ]
            )
            choice = ui.choose("Resolve which file?", options, console=self.console)
            if not choice:
                return 0
            if choice == "__abort__":
                if ui.confirm(
                    "Abort the merge and discard the merge result?",
                    default=False,
                    console=self.console,
                ):
                    git.abort_merge()
                    self.console.print("[yellow]Merge aborted.[/yellow]")
                    return 0
                continue
            if choice == "__finish__":
                if git.conflicts():
                    self.console.print("[red]Resolve every file first.[/red]")
                    continue
                commit = git.finish_merge()
                self.console.print(f"[green]Merge completed[/green] {commit[:7]}")
                return 0
            self.resolve_one(git, choice)

    def resolve_one(self, git: Git, path: str) -> None:
        while True:
            self.console.print(f"\n[bold]{escape(path)}[/bold]")
            options = [
                ("Inspect differences", "inspect"),
                ("Keep local version", "local"),
                ("Keep remote version", "remote"),
                ("Resolve manually", "manual"),
                ("Back", ""),
            ]
            choice = ui.choose("Action", options, console=self.console)
            if not choice:
                return
            if choice == "inspect":
                output = git.run("diff", "--", path).stdout or ""
                self.console.print(
                    Text(output or "(no textual diff; binary or delete/modify conflict)")
                )
                continue
            if choice in {"local", "remote"}:
                git.resolve_conflict(path, choice)
                self.console.print(f"[green]Kept {choice} version[/green]")
                return
            if choice == "manual":
                self.console.print(
                    "Edit the file with your editor (or 'git checkout --conflict=merge -- "
                    f"{escape(path)}'), then press Enter."
                )
                try:
                    input()
                except (EOFError, KeyboardInterrupt):
                    pass
                git.run("add", "-A", "--", path, check=True)
                self.console.print("[green]Staged.[/green]")
                return

    # ------------------------------------------------------------------ sources

    def choose_source(
        self, prompt: str = "Source", sources: list[dict[str, Any]] | None = None
    ) -> str:
        items = sources if sources is not None else self.config.sources
        if not items:
            self.console.print("[dim]No sources configured.[/dim]")
            return ""
        options = [
            (f"{source.get('name')} ({source.get('type')})", str(source.get("name")))
            for source in items
        ]
        return ui.choose(prompt, options, console=self.console)

    def manage_sources(self) -> None:
        while True:
            self.console.print()
            ui.render_sources(self.config, show_index=True)
            options = [
                ("Add source", "add"),
                ("Edit source", "edit"),
                ("Enable / disable source", "toggle"),
                ("Remove source", "remove"),
                ("Back", ""),
            ]
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "add":
                self.add_source()
            elif choice == "edit":
                name = self.choose_source("Edit which source?")
                if name:
                    self.edit_source(name)
            elif choice == "toggle":
                name = self.choose_source("Toggle which source?")
                source = self.config.source(name) if name else None
                if source:
                    self.config.update_source(name, {"enabled": not source.get("enabled")})
                    self.console.print(
                        f"[green]{escape(name)}[/green] is now "
                        f"{'enabled' if not source.get('enabled') else 'disabled'}."
                    )
            elif choice == "remove":
                name = self.choose_source("Remove which source?")
                if name and ui.confirm(
                    f"Remove source {name!r}? This does not delete remote data.",
                    default=False,
                    console=self.console,
                ):
                    self.config.remove_source(name)
                    self.console.print(f"[yellow]Removed {escape(name)}.[/yellow]")

    def add_source(self, source_type: str = "") -> None:
        if not source_type:
            types = [
                ("Telegram", "telegram"),
                ("Git SSH / HTTPS", "git"),
                ("GitHub", "github"),
                ("S3", "s3"),
                ("Bale (Experimental)", "bale"),
                ("Back", ""),
            ]
            source_type = ui.choose("Source type", types, console=self.console)
            if not source_type:
                return
        existing = self.config.sources_of_type(source_type)
        default_name = f"{source_type}-{len(existing) + 1}"
        name = ui.ask("Source name", default=default_name, console=self.console)
        if self.config.source(name):
            self.console.print("[red]A source with that name already exists.[/red]")
            return
        source: dict[str, Any] = {"name": name, "type": source_type, "enabled": True}
        try:
            if not self.configure_source_fields(source, is_new=True):
                return
        except (ProviderError, ProviderUnavailable, ConfigError) as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return
        self.config.add_source(source)
        self.console.print(f"[green]Added source {escape(name)}.[/green]")

    def edit_source(self, name: str) -> None:
        source = self.config.source(name)
        if source is None:
            return
        updated = dict(source)
        if not self.configure_source_fields(updated, is_new=False):
            return
        source.clear()
        source.update(updated)
        self.save()
        self.console.print(f"[green]Updated source {escape(name)}.[/green]")

    def configure_source_fields(self, source: dict[str, Any], *, is_new: bool) -> bool:
        source_type = str(source.get("type"))
        if source_type == "telegram":
            account = self.choose_telegram_account(str(source.get("account") or ""))
            if not account:
                return False
            source["account"] = account
            destination = self.configure_telegram_destination(
                account, str(source.get("destination") or "")
            )
            if not destination:
                return False
            source["destination"] = destination
            return True
        if source_type == "bale":
            account = self.choose_bale_account(str(source.get("account") or ""))
            if not account:
                return False
            source["account"] = account
            destination = self.configure_bale_destination(
                account, str(source.get("destination") or "")
            )
            if not destination:
                return False
            source["destination"] = destination
            return True
        if source_type == "git":
            remote = ui.ask(
                "Git remote URL (ssh://, git@host:path, https://)",
                default=str(source.get("remote") or ""),
                console=self.console,
            )
            source["remote"] = remote
            mode = ui.choose(
                "Synchronization mode",
                [
                    ("Native Git (plaintext history)", "native"),
                    ("Encrypted archive storage repository", "encrypted"),
                ],
                console=self.console,
            )
            if not mode:
                return False
            source["mode"] = mode
            source["ssh_key"] = ui.ask(
                "SSH private key path (blank = ssh-agent/default)",
                default=str(source.get("ssh_key") or ""),
                allow_empty=True,
                console=self.console,
            )
            if mode == "encrypted":
                source["storage_path"] = ui.ask(
                    "Path inside the storage repository",
                    default=str(source.get("storage_path") or "archives"),
                    console=self.console,
                )
                source["storage_branch"] = ui.ask(
                    "Storage branch",
                    default=str(source.get("storage_branch") or "main"),
                    console=self.console,
                )
            else:
                self.console.print(
                    "[yellow]Native mode sends plaintext note contents and commit messages. "
                    "Client-side encryption is not used.[/yellow]"
                )
                source["allow_plaintext"] = ui.confirm(
                    "Authorize plaintext history for this source?",
                    default=bool(source.get("allow_plaintext", False)),
                    console=self.console,
                )
            return True
        if source_type == "github":
            account = self.choose_github_account(str(source.get("account") or ""))
            if not account:
                return False
            source["account"] = account
            repository = self.choose_github_repository(str(source.get("repository") or ""))
            if not repository:
                return False
            source["repository"] = repository
            protocol = ui.choose(
                "Git protocol",
                [("HTTPS (gh credential helper)", "https"), ("SSH", "ssh")],
                console=self.console,
            )
            if not protocol:
                return False
            source["protocol"] = protocol
            mode = ui.choose(
                "Synchronization mode",
                [
                    ("Encrypted archive storage repository (recommended)", "encrypted"),
                    ("Native Git (plaintext history)", "native"),
                ],
                console=self.console,
            )
            if not mode:
                return False
            source["mode"] = mode
            if mode == "native":
                self.console.print(
                    "[yellow]Native mode sends plaintext note contents and commit messages "
                    "to GitHub. Use a private repository.[/yellow]"
                )
                source["allow_plaintext"] = ui.confirm(
                    "Authorize plaintext history for this source?",
                    default=bool(source.get("allow_plaintext", False)),
                    console=self.console,
                )
            return True
        if source_type == "s3":
            source["endpoint_url"] = ui.ask(
                "Endpoint URL (blank for AWS S3)",
                default=str(source.get("endpoint_url") or ""),
                allow_empty=True,
                console=self.console,
            )
            source["bucket"] = ui.ask(
                "Bucket", default=str(source.get("bucket") or ""), console=self.console
            )
            source["region"] = ui.ask(
                "Region", default=str(source.get("region") or "us-east-1"), console=self.console
            )
            source["prefix"] = ui.ask(
                "Object prefix",
                default=str(source.get("prefix") or "vaultsync/"),
                console=self.console,
            )
            source["profile"] = ui.ask(
                "AWS profile (blank = environment/default credentials)",
                default=str(source.get("profile") or ""),
                allow_empty=True,
                console=self.console,
            )
            source["access_key_id"] = ui.ask(
                "Access key id (blank = environment/default)",
                default=str(source.get("access_key_id") or ""),
                allow_empty=True,
                console=self.console,
            )
            secret = ui.ask(
                "Secret access key (blank = keep/current environment)",
                default="",
                secret=True,
                allow_empty=True,
                console=self.console,
            )
            if secret:
                source["secret_access_key"] = secret
            session_token = ui.ask(
                "Session token (blank = none)",
                default="",
                secret=True,
                allow_empty=True,
                console=self.console,
            )
            if session_token:
                source["session_token"] = session_token
            source["addressing_style"] = ui.choose(
                "Addressing style",
                [
                    ("Path style (MinIO, R2, most compatible)", "path"),
                    ("Virtual host style", "virtual"),
                ],
                console=self.console,
            ) or str(source.get("addressing_style") or "path")
            source["verify_ssl"] = ui.confirm(
                "Verify TLS certificates?",
                default=bool(source.get("verify_ssl", True)),
                console=self.console,
            )
            source["ca_bundle"] = ui.ask(
                "Custom CA bundle path (blank = system trust store)",
                default=str(source.get("ca_bundle") or ""),
                allow_empty=True,
                console=self.console,
            )
            if source.get("secret_access_key") or source.get("access_key_id"):
                self.console.print(
                    "[yellow]S3 credentials will be stored as plaintext in config.json "
                    "(mode 0600). Use environment variables or an AWS profile if you prefer.[/yellow]"
                )
            return True
        self.console.print(f"[red]Unknown source type: {source_type}[/red]")
        return False

    # ------------------------------------------------------------------ telegram destinations/accounts

    def choose_telegram_account(self, current: str = "") -> str:
        accounts = self.config.get("telegram.accounts", {})
        names = list(accounts) if isinstance(accounts, dict) else []
        if not names:
            if not ui.confirm(
                "No Telegram account is configured. Log in now?", default=True, console=self.console
            ):
                return ""
            self.login_telegram()
            accounts = self.config.get("telegram.accounts", {})
            names = list(accounts) if isinstance(accounts, dict) else []
        if not names:
            return ""
        if len(names) == 1:
            return str(names[0])
        options = []
        for name in names:
            account = accounts.get(name, {})
            options.append(
                (
                    f"{name} ({mask_phone(str(account.get('phone') or ''))})",
                    str(name),
                )
            )
        default = current if current in names else str(names[0])
        # Put the current account first for convenience.
        options.sort(key=lambda item: item[1] != default)
        return ui.choose("Telegram account", options, console=self.console)

    def configure_telegram_destination(self, account: str, current: str = "") -> str:
        options = [
            ("Saved Messages", "me"),
            ("Select from my chats", "__dialogs__"),
            ("Enter username", "__username__"),
            ("Enter numeric chat ID", "__numeric__"),
            ("Enter Telegram URL", "__url__"),
        ]
        if current:
            self.console.print(f"Current destination: [cyan]{escape(current)}[/cyan]")
        choice = ui.choose("Telegram destination", options, console=self.console)
        if not choice:
            return current
        if choice == "__dialogs__":
            try:
                rows = asyncio.run(self._fetch_telegram_dialogs(account))
            except Exception as exc:
                self.console.print(f"[red]Cannot list dialogs: {escape(str(exc))}[/red]")
                return current
            if not rows:
                self.console.print("[dim]No dialogs found.[/dim]")
                return current
            options = [
                (
                    f"{row['title']} [{row['kind']}]"
                    + (f" @{row['username']}" if row["username"] else ""),
                    row["value"],
                )
                for row in rows
            ]
            value = ui.choose("Destination", options, console=self.console)
            if not value:
                return current
        elif choice == "me":
            value = "me"
        elif choice == "__username__":
            raw = ui.ask("Username (without @)", console=self.console)
            value = raw if raw.startswith("@") else f"@{raw}"
        elif choice == "__numeric__":
            value = ui.ask("Numeric chat id", console=self.console)
        elif choice == "__url__":
            value = ui.ask("Telegram URL", console=self.console)
        else:
            value = choice

        if value.startswith("@") or (
            "t.me/" in value and "/+" not in value and "/joinchat/" not in value
        ):
            self.console.print(
                "[yellow]This destination may be public. Archives are encrypted, but message "
                "metadata and archive filenames will be visible.[/yellow]"
            )
            if not ui.confirm("Use this public destination?", default=False, console=self.console):
                return current
        try:
            ok, detail = asyncio.run(self._validate_telegram_destination(account, value))
        except Exception as exc:
            ok, detail = False, str(exc)
        if not ok:
            self.console.print(f"[red]Destination check failed: {escape(detail)}[/red]")
            if not ui.confirm("Save it anyway?", default=False, console=self.console):
                return current
        else:
            self.console.print(f"[green]Destination verified:[/green] {escape(detail)}")
        return value

    async def _fetch_telegram_dialogs(self, account: str) -> list[dict[str, Any]]:
        from .providers.telegram import fetch_dialogs

        return await fetch_dialogs(self.config, account)

    async def _validate_telegram_destination(self, account: str, value: str) -> tuple[bool, str]:
        from .providers.telegram import validate_destination

        return await validate_destination(self.config, account, value)

    def login_telegram(self, account_name: str = "", profile_name: str = "") -> int:
        from .providers import telegram as tg

        if not tg.telethon_available():
            self.console.print("[red]Telethon is not installed.[/red]")
            return 1
        existing = self.config.telegram_account(account_name) if account_name else None
        if not account_name:
            account_name = ui.ask(
                "Account name",
                default=(existing and account_name) or "personal",
                console=self.console,
            )
        account = self.config.telegram_account(account_name)
        if account and not profile_name:
            profile_name = str(account.get("api_profile") or "personal")
        if not profile_name:
            profile_name = self.choose_telegram_profile()
        if not profile_name:
            return 1
        phone = str((account or {}).get("phone") or "")
        if not phone:
            phone = ui.ask("Phone number (international, e.g. +98912...)", console=self.console)
        self.console.print()
        self.console.print("[bold]Telegram Authentication[/bold]")
        self.console.print("─" * 36, style="dim")
        self.console.print(f"API profile: {escape(profile_name)}")
        self.console.print(f"Phone number: {escape(mask_phone(phone))}")
        self.console.print()
        try:
            result = asyncio.run(
                tg.login_account(
                    self.config,
                    account_name=account_name,
                    phone=phone,
                    profile_name=profile_name,
                )
            )
        except ProviderError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return 1
        self.console.print()
        self.console.print("[green]Authentication successful.[/green]")
        self.console.print(f"Account: @{result.get('username') or result.get('user_id')}")
        self.console.print("Session saved.")
        return 0

    def choose_telegram_profile(self) -> str:
        from .providers.telegram import profile_rows

        rows = profile_rows(self.config)
        options = []
        for row in rows:
            status = "configured" if row["configured"] else "empty — add API credentials"
            options.append((f"{row['label']} ({status})", row["name"]))
        options.append(("Add custom API profile", "__add__"))
        choice = ui.choose("Select Telegram API profile", options, console=self.console)
        if not choice:
            return ""
        if choice == "__add__":
            name = ui.ask("Profile key", default="custom", console=self.console)
            label = ui.ask("Profile label", default=name, console=self.console)
            api_id = ui.ask("API ID", console=self.console)
            api_hash = ui.ask("API hash", secret=True, console=self.console)
            try:
                api_id_int = int(api_id)
            except ValueError:
                self.console.print("[red]API ID must be a number.[/red]")
                return ""
            profiles = self.config.get("telegram.api_profiles", {})
            if not isinstance(profiles, dict):
                profiles = {}
            profiles[slugify(name, fallback="custom")] = {
                "api_id": api_id_int,
                "api_hash": api_hash,
                "label": label,
            }
            self.config.set("telegram.api_profiles", profiles)
            self.save()
            self.console.print(
                "[dim]Get your own API ID/hash at https://my.telegram.org. "
                "Do not use credentials from third-party apps.[/dim]"
            )
            return slugify(name, fallback="custom")
        profile = self.config.telegram_profile(choice) or {}
        if not profile.get("api_id") or not profile.get("api_hash"):
            self.console.print(
                "[yellow]This profile has no credentials. Add them in Settings → "
                "Telegram API profiles, or use 'Add custom API profile'.[/yellow]"
            )
            if not ui.confirm(
                "Add credentials to this profile now?", default=True, console=self.console
            ):
                return ""
            api_id = ui.ask("API ID", console=self.console)
            api_hash = ui.ask("API hash", secret=True, console=self.console)
            try:
                api_id_int = int(api_id)
            except ValueError:
                self.console.print("[red]API ID must be a number.[/red]")
                return ""
            profiles = self.config.get("telegram.api_profiles", {})
            profiles[choice] = {
                **(profile or {}),
                "api_id": api_id_int,
                "api_hash": api_hash,
            }
            self.config.set("telegram.api_profiles", profiles)
            self.save()
        return choice

    def manage_telegram_accounts(self) -> None:
        from .providers import telegram as tg

        while True:
            self.console.print()
            rows = tg.account_rows(self.config)
            if rows:
                table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
                table.add_column("Name")
                table.add_column("Phone")
                table.add_column("Username")
                table.add_column("API")
                table.add_column("Session")
                table.add_column("Active")
                for row in rows:
                    table.add_row(
                        row["name"],
                        row["phone"],
                        row["username"] or "—",
                        row["profile"],
                        row["session"],
                        "yes" if row["active"] else "",
                    )
                self.console.print(table)
            else:
                self.console.print("[dim]No Telegram accounts.[/dim]")
            options = [
                ("Add account", "add"),
                ("Switch active account", "switch"),
                ("Logout account", "logout"),
                ("Remove local session", "remove"),
                ("API profiles", "profiles"),
                ("Back", ""),
            ]
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "add":
                name = ui.ask("Account name", default="personal", console=self.console)
                if self.login_telegram(name):
                    continue
            elif choice in {"switch", "logout", "remove"}:
                if not rows:
                    continue
                account = ui.choose(
                    "Account",
                    [(row["name"], row["name"]) for row in rows],
                    console=self.console,
                )
                if not account:
                    continue
                if choice == "switch":
                    self.config.set("telegram.active_account", account)
                    self.save()
                    self.console.print(f"[green]Active Telegram account: {escape(account)}[/green]")
                elif choice == "logout":
                    if not ui.confirm(
                        f"Log out {account}? This revokes the session on Telegram.",
                        default=False,
                        console=self.console,
                    ):
                        continue
                    remove = ui.confirm(
                        "Also remove the local session file?", default=True, console=self.console
                    )
                    asyncio.run(tg.logout_account(self.config, account, remove_session=remove))
                    self.console.print("[yellow]Logged out.[/yellow]")
                else:
                    if not ui.confirm(
                        f"Delete the local session file for {account}?",
                        default=False,
                        console=self.console,
                    ):
                        continue
                    remove_account = ui.confirm(
                        "Also remove the account entry from config?",
                        default=False,
                        console=self.console,
                    )
                    asyncio.run(
                        tg.logout_account(
                            self.config,
                            account,
                            remove_session=True,
                            remove_account=remove_account,
                        )
                    )
                    self.console.print("[yellow]Local session removed.[/yellow]")
            elif choice == "profiles":
                self.manage_telegram_profiles()

    def manage_telegram_profiles(self) -> None:
        from .providers.telegram import profile_rows

        while True:
            self.console.print()
            rows = profile_rows(self.config)
            table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
            table.add_column("Key")
            table.add_column("Label")
            table.add_column("API ID")
            table.add_column("API hash")
            table.add_column("State")
            for row in rows:
                table.add_row(
                    row["name"],
                    row["label"],
                    str(row["api_id"]) if row["api_id"] else "—",
                    "set" if row["api_hash_set"] else "—",
                    "ready" if row["configured"] else "empty",
                )
            self.console.print(table)
            self.console.print(
                "[dim]Create your own API application at https://my.telegram.org. "
                "Public builds ship empty placeholders only.[/dim]"
            )
            options = [
                ("Add custom profile", "add"),
                ("Edit profile credentials", "edit"),
                ("Back", ""),
            ]
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "add":
                name = ui.ask("Profile key", default="custom", console=self.console)
                label = ui.ask("Profile label", default=name, console=self.console)
                api_id = ui.ask("API ID", console=self.console)
                api_hash = ui.ask("API hash", secret=True, console=self.console)
                try:
                    api_id_int = int(api_id)
                except ValueError:
                    self.console.print("[red]API ID must be a number.[/red]")
                    continue
                profiles = self.config.get("telegram.api_profiles", {})
                profiles[slugify(name, fallback="custom")] = {
                    "api_id": api_id_int,
                    "api_hash": api_hash,
                    "label": label,
                }
                self.config.set("telegram.api_profiles", profiles)
                self.save()
                self.console.print("[green]Profile saved.[/green]")
            elif choice == "edit":
                key = ui.choose(
                    "Profile",
                    [(row["label"], row["name"]) for row in rows],
                    console=self.console,
                )
                if not key:
                    continue
                profile = self.config.telegram_profile(key) or {}
                api_id = ui.ask(
                    "API ID (blank = keep)",
                    default=str(profile.get("api_id") or ""),
                    allow_empty=True,
                    console=self.console,
                )
                api_hash = ui.ask(
                    "API hash (blank = keep)",
                    default="",
                    secret=True,
                    allow_empty=True,
                    console=self.console,
                )
                if api_id:
                    try:
                        profile["api_id"] = int(api_id)
                    except ValueError:
                        self.console.print("[red]API ID must be a number.[/red]")
                        continue
                if api_hash:
                    profile["api_hash"] = api_hash
                profiles = self.config.get("telegram.api_profiles", {})
                profiles[key] = profile
                self.config.set("telegram.api_profiles", profiles)
                self.save()
                self.console.print("[green]Profile updated.[/green]")

    # ------------------------------------------------------------------ bale accounts

    def choose_bale_account(self, current: str = "") -> str:
        accounts = self.config.get("bale.accounts", {})
        names = list(accounts) if isinstance(accounts, dict) else []
        if not names:
            if not ui.confirm(
                "No Bale account is configured. Log in now? (experimental)",
                default=True,
                console=self.console,
            ):
                return ""
            self.login_bale()
            accounts = self.config.get("bale.accounts", {})
            names = list(accounts) if isinstance(accounts, dict) else []
        if not names:
            return ""
        if len(names) == 1:
            return str(names[0])
        return ui.choose(
            "Bale account",
            [
                (
                    f"{name} ({mask_phone(str((accounts.get(name) or {}).get('phone') or ''))})",
                    str(name),
                )
                for name in names
            ],
            console=self.console,
        )

    def configure_bale_destination(self, account: str, current: str = "") -> str:
        self.console.print(
            "[yellow]Bale is experimental and uses an unofficial client library.[/yellow]"
        )
        options = [
            ("Saved messages / own chat", "me"),
            ("Select from my chats", "__dialogs__"),
            ("Enter numeric chat ID", "__numeric__"),
            ("Enter phone number", "__phone__"),
        ]
        choice = ui.choose("Bale destination", options, console=self.console)
        if not choice:
            return current
        if choice == "__dialogs__":
            try:
                rows = asyncio.run(self._fetch_bale_dialogs(account))
            except Exception as exc:
                self.console.print(f"[red]Cannot list Bale chats: {escape(str(exc))}[/red]")
                return current
            if not rows:
                return current
            value = ui.choose(
                "Destination",
                [(f"{row['title']} [{row['kind']}]", row["value"]) for row in rows],
                console=self.console,
            )
            if not value:
                return current
        elif choice == "me":
            value = "me"
        elif choice == "__numeric__":
            value = ui.ask("Numeric chat id", console=self.console)
        elif choice == "__phone__":
            value = ui.ask("Phone number (international)", console=self.console)
        else:
            value = choice
        try:
            ok, detail = asyncio.run(self._validate_bale_destination(account, value))
        except Exception as exc:
            ok, detail = False, str(exc)
        if not ok:
            self.console.print(f"[red]Destination check failed: {escape(detail)}[/red]")
            if not ui.confirm("Save it anyway?", default=False, console=self.console):
                return current
        else:
            self.console.print(f"[green]Destination verified:[/green] {escape(detail)}")
        return value

    async def _fetch_bale_dialogs(self, account: str) -> list[dict[str, Any]]:
        from .providers.bale import fetch_dialogs

        return await fetch_dialogs(self.config, account)

    async def _validate_bale_destination(self, account: str, value: str) -> tuple[bool, str]:
        from .providers.bale import validate_destination

        return await validate_destination(self.config, account, value)

    def login_bale(self, account_name: str = "") -> int:
        from .providers import bale as bale

        if not bale.balelink_available():
            self.console.print(
                "[red]Bale support is not installed.[/red] Install it with "
                '[bold]pip install "vaultsync[bale]"[/bold].'
            )
            return 1
        self.console.print(Panel(bale.EXPERIMENTAL_WARNING, border_style="yellow"))
        if not account_name:
            account_name = ui.ask("Account name", default="personal", console=self.console)
        account = self.config.bale_account(account_name)
        phone = str((account or {}).get("phone") or "")
        if not phone:
            phone = ui.ask("Phone number (international, e.g. +98912...)", console=self.console)
        try:
            result = asyncio.run(
                bale.login_account(
                    self.config,
                    account_name=account_name,
                    phone=phone,
                )
            )
        except ProviderError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return 1
        self.console.print("[green]Bale authentication successful.[/green]")
        self.console.print(f"Account: {escape(str(result.get('name') or result.get('user_id')))}")
        return 0

    def manage_bale_accounts(self) -> None:
        from .providers import bale as bale

        if not bale.balelink_available():
            self.console.print(
                "[yellow]Bale support is optional and not installed. "
                'Run: pip install "vaultsync[bale]"[/yellow]'
            )
            return
        while True:
            rows = bale.account_rows(self.config)
            self.console.print()
            if rows:
                table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
                table.add_column("Name")
                table.add_column("Phone")
                table.add_column("Session")
                table.add_column("Active")
                for row in rows:
                    table.add_row(
                        row["name"], row["phone"], row["session"], "yes" if row["active"] else ""
                    )
                self.console.print(table)
            else:
                self.console.print("[dim]No Bale accounts.[/dim]")
            options = [
                ("Add account", "add"),
                ("Switch active account", "switch"),
                ("Logout account", "logout"),
                ("Remove local session", "remove"),
                ("Back", ""),
            ]
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "add":
                name = ui.ask("Account name", default="personal", console=self.console)
                self.login_bale(name)
                continue
            if choice in {"switch", "logout", "remove"}:
                if not rows:
                    continue
                account = ui.choose(
                    "Account", [(row["name"], row["name"]) for row in rows], console=self.console
                )
                if not account:
                    continue
                if choice == "switch":
                    self.config.set("bale.active_account", account)
                    self.save()
                    self.console.print(f"[green]Active Bale account: {escape(account)}[/green]")
                elif choice == "logout":
                    if ui.confirm(f"Log out {account}?", default=False, console=self.console):
                        asyncio.run(
                            bale.logout_account(
                                self.config,
                                account,
                                remove_session=ui.confirm(
                                    "Remove local session too?",
                                    default=True,
                                    console=self.console,
                                ),
                            )
                        )
                        self.console.print("[yellow]Logged out.[/yellow]")
                else:
                    if ui.confirm(
                        f"Delete the local Bale session for {account}?",
                        default=False,
                        console=self.console,
                    ):
                        asyncio.run(
                            bale.logout_account(
                                self.config,
                                account,
                                remove_session=True,
                                remove_account=ui.confirm(
                                    "Also remove the account entry?",
                                    default=False,
                                    console=self.console,
                                ),
                            )
                        )
                        self.console.print("[yellow]Local session removed.[/yellow]")

    # ------------------------------------------------------------------ github accounts

    def choose_github_account(self, current: str = "") -> str:
        from .providers import github as gh

        if not gh.gh_available():
            self.console.print(f"[red]{escape(gh.gh_installation_instructions())}[/red]")
            return ""
        rows = gh.account_rows()
        if not rows:
            if not ui.confirm(
                "GitHub is not authenticated. Log in now?", default=True, console=self.console
            ):
                return ""
            self.login_github()
            rows = gh.account_rows()
        if not rows:
            return ""
        if current and any(row["account"] == current for row in rows):
            return current
        if len(rows) == 1:
            return str(rows[0]["account"])
        return ui.choose(
            "GitHub account",
            [(row["account"], row["account"]) for row in rows],
            console=self.console,
        )

    def login_github(self, account: str = "") -> int:
        from .providers import github as gh

        if not gh.gh_available():
            self.console.print(f"[red]{escape(gh.gh_installation_instructions())}[/red]")
            return 1
        protocol = self.config.get("github.protocol", "https")
        code = gh.login_account(protocol=str(protocol))
        if code != 0:
            self.console.print(f"[red]GitHub login failed (exit {code}).[/red]")
            return 1
        if account:
            try:
                gh.switch_account(account)
            except ProviderError as exc:
                self.console.print(f"[yellow]{escape(str(exc))}[/yellow]")
        try:
            gh.setup_git()
        except ProviderError:
            pass
        active = gh.active_account()
        self.console.print("[green]GitHub authentication successful.[/green]")
        if active:
            self.console.print(f"Active account: {escape(active)}")
            self.config.set("github.active_account", active)
            self.save()
        return 0

    def manage_github_accounts(self) -> None:
        from .providers import github as gh

        if not gh.gh_available():
            self.console.print(f"[yellow]{escape(gh.gh_installation_instructions())}[/yellow]")
            return
        while True:
            self.console.print()
            rows = gh.account_rows()
            if rows:
                table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
                table.add_column("Account")
                table.add_column("Host")
                table.add_column("Protocol")
                table.add_column("Active")
                for row in rows:
                    table.add_row(
                        row["account"],
                        row["host"],
                        row.get("protocol") or "—",
                        "yes" if row.get("active") else "",
                    )
                self.console.print(table)
            else:
                self.console.print("[dim]No authenticated GitHub accounts.[/dim]")
            options = [
                ("Login with another account", "login"),
                ("Switch active account", "switch"),
                ("Logout account", "logout"),
                ("List repositories", "repos"),
                ("Create private vault repository", "create"),
                ("Run gh auth setup-git", "setup"),
                ("Back", ""),
            ]
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "login":
                self.login_github()
            elif choice == "switch":
                if rows:
                    account = ui.choose(
                        "Account",
                        [(row["account"], row["account"]) for row in rows],
                        console=self.console,
                    )
                    if account:
                        try:
                            gh.switch_account(account)
                            self.config.set("github.active_account", account)
                            self.save()
                            self.console.print(
                                f"[green]Active GitHub account: {escape(account)}[/green]"
                            )
                        except ProviderError as exc:
                            self.console.print(f"[red]{escape(str(exc))}[/red]")
            elif choice == "logout":
                if rows:
                    account = ui.choose(
                        "Account",
                        [(row["account"], row["account"]) for row in rows],
                        console=self.console,
                    )
                    if account and ui.confirm(
                        f"Log out {account}?", default=False, console=self.console
                    ):
                        try:
                            gh.logout_account(account)
                            self.console.print("[yellow]Logged out.[/yellow]")
                        except ProviderError as exc:
                            self.console.print(f"[red]{escape(str(exc))}[/red]")
            elif choice == "repos":
                self.list_github_repositories()
            elif choice == "create":
                self.create_github_repository()
            elif choice == "setup":
                try:
                    gh.setup_git()
                    self.console.print("[green]gh credential helper configured.[/green]")
                except ProviderError as exc:
                    self.console.print(f"[red]{escape(str(exc))}[/red]")

    def list_github_repositories(self) -> None:
        from .providers import github as gh

        try:
            repos = gh.list_repositories(100)
        except ProviderError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return
        if not repos:
            self.console.print("[dim]No repositories visible to this account.[/dim]")
            return
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("#", justify="right", width=3)
        table.add_column("Repository")
        table.add_column("Visibility")
        table.add_column("Description", overflow="fold")
        for index, repo in enumerate(repos, start=1):
            table.add_row(
                str(index),
                str(repo.get("nameWithOwner")),
                str(repo.get("visibility") or ("private" if repo.get("isPrivate") else "public")),
                str(repo.get("description") or ""),
            )
        self.console.print(table)

    def create_github_repository(self) -> None:
        from .providers import github as gh

        name = ui.ask("Repository name", default="vaultsync-vault", console=self.console)
        try:
            info = gh.create_private_repository(name)
        except ProviderError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return
        slug = str(info.get("nameWithOwner") or name)
        self.console.print(f"[green]Created private repository:[/green] {escape(slug)}")
        if ui.confirm("Add it as a GitHub source now?", default=True, console=self.console):
            self.add_source("github")

    def choose_github_repository(self, current: str = "") -> str:
        from .providers import github as gh

        options = [
            ("Select from my repositories", "__list__"),
            ("Create a private repository", "__create__"),
            ("Enter owner/repository manually", "__manual__"),
        ]
        choice = ui.choose("GitHub repository", options, console=self.console)
        if not choice:
            return current
        if choice == "__create__":
            name = ui.ask("Repository name", default="vaultsync-vault", console=self.console)
            try:
                info = gh.create_private_repository(name)
            except ProviderError as exc:
                self.console.print(f"[red]{escape(str(exc))}[/red]")
                return current
            return str(info.get("nameWithOwner") or name)
        if choice == "__manual__":
            return ui.ask("Repository (owner/name)", default=current, console=self.console)
        try:
            repos = gh.list_repositories(100)
        except ProviderError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return current
        if not repos:
            self.console.print("[dim]No repositories found.[/dim]")
            return current
        value = ui.choose(
            "Repository",
            [
                (
                    f"{repo.get('nameWithOwner')} "
                    f"[{'private' if repo.get('isPrivate') else 'public'}]",
                    str(repo.get("nameWithOwner")),
                )
                for repo in repos
            ],
            console=self.console,
        )
        return value or current

    # ------------------------------------------------------------------ accounts menu

    def manage_accounts(self, provider: str = "") -> None:
        if not provider:
            options = [
                ("Telegram accounts", "telegram"),
                ("GitHub accounts", "github"),
                ("Bale accounts (experimental)", "bale"),
                ("S3 credentials", "s3"),
                ("Back", ""),
            ]
            provider = ui.choose("Accounts", options, console=self.console)
            if not provider:
                return
        if provider == "telegram":
            self.manage_telegram_accounts()
        elif provider == "github":
            self.manage_github_accounts()
        elif provider == "bale":
            self.manage_bale_accounts()
        elif provider == "s3":
            self.console.print(
                "S3 credentials are configured per source. Use "
                "[bold]Manage sources → Edit source[/bold], or set environment variables / "
                "an AWS profile."
            )

    # ------------------------------------------------------------------ settings

    def settings_menu(self) -> None:
        while True:
            enc = self.config.get("encryption", {})
            proxy = self.config.get("proxy", {})
            self.console.print()
            self.console.print("[bold]Settings[/bold]")
            self.console.print(f" [1] Vault path: {escape(self.config.vault_display)}")
            self.console.print(f" [2] Device id: {escape(self.config.device_id)}")
            self.console.print(f" [3] Branch: {escape(self.config.branch)}")
            self.console.print(f" [4] Auto-commit: {self.config.auto_commit}")
            self.console.print(
                f" [5] Encryption: enabled={enc.get('enabled')} "
                f"remember_password={enc.get('remember_password')} "
                f"password={'set' if enc.get('password') else 'not stored'}"
            )
            self.console.print(
                f" [6] Author: {escape(self.config.author_name or '(git default)')} "
                f"<{escape(self.config.author_email or '')}>"
            )
            self.console.print(
                f" [7] Network: timeout={self.config.connect_timeout}s retries={self.config.retries}"
            )
            self.console.print(
                f" [8] Proxy: enabled={proxy.get('enabled')} "
                f"{proxy.get('type')}://{proxy.get('host')}:{proxy.get('port')}"
            )
            self.console.print(
                f" [9] Git metadata dir: {escape(str(self.config.git_dir or '(inside vault)'))}"
            )
            self.console.print(f" [10] Exclude patterns: {len(self.config.excludes)}")
            self.console.print(f" [11] Config file: {escape(str(self.config.path))}")
            self.console.print(" [12] Show redacted configuration")
            self.console.print(" [0] Back")
            choice = ui.ask("Select", allow_empty=True, console=self.console)
            if choice in {"0", ""}:
                return
            if choice == "1":
                value = ui.ask(
                    "Vault directory", default=str(self.config.vault), console=self.console
                )
                path = Path(value).expanduser()
                if not path.exists():
                    self.console.print("[red]Directory does not exist.[/red]")
                    continue
                self.config.data["vault"] = str(path)
                self.save()
                git = Git(path, self.config.git_dir)
                if git.is_repo():
                    self.console.print("[green]Existing Git repository detected.[/green]")
                else:
                    self.console.print(
                        "[yellow]This directory is not a Git repository yet. Run 'vaultsync init'.[/yellow]"
                    )
            elif choice == "2":
                value = ui.ask("Device id", default=self.config.device_id, console=self.console)
                self.config.data["device_id"] = slugify(value, fallback="desktop", max_length=32)
                self.save()
            elif choice == "3":
                value = ui.ask("Branch", default=self.config.branch, console=self.console)
                if any(char.isspace() for char in value) or value.startswith("-"):
                    self.console.print("[red]Invalid branch name.[/red]")
                    continue
                self.config.data["branch"] = value
                self.save()
            elif choice == "4":
                self.config.data["auto_commit"] = not self.config.auto_commit
                self.save()
            elif choice == "5":
                self.configure_encryption()
            elif choice == "6":
                self.config.set(
                    "author.name",
                    ui.ask(
                        "Author name (blank = Git default)",
                        default=self.config.author_name,
                        allow_empty=True,
                        console=self.console,
                    ),
                )
                self.config.set(
                    "author.email",
                    ui.ask(
                        "Author email (blank = Git default)",
                        default=self.config.author_email,
                        allow_empty=True,
                        console=self.console,
                    ),
                )
                self.save()
            elif choice == "7":
                self.config.set(
                    "network.connect_timeout",
                    self._ask_int("Connect timeout (seconds)", self.config.connect_timeout),
                )
                self.config.set("network.retries", self._ask_int("Retries", self.config.retries))
                self.save()
            elif choice == "8":
                self.configure_proxy()
            elif choice == "9":
                self.configure_git_dir()
            elif choice == "10":
                value = ui.ask(
                    "Exclude patterns (comma separated)",
                    default=", ".join(self.config.excludes),
                    console=self.console,
                )
                self.config.data["exclude"] = [
                    item.strip() for item in value.split(",") if item.strip()
                ]
                self.save()
            elif choice == "11":
                self.console.print(f"[dim]{escape(str(self.config.path))}[/dim]")
            elif choice == "12":
                self.console.print(self.config.redacted_json(), markup=False)

    def _ask_int(self, prompt: str, default: int) -> int:
        raw = ui.ask(prompt, default=str(default), console=self.console)
        try:
            return int(raw)
        except ValueError:
            self.console.print("[red]Enter a number.[/red]")
            return default

    def configure_encryption(self) -> None:
        while True:
            enc = self.config.get("encryption", {})
            self.console.print()
            self.console.print(f"Enabled: {enc.get('enabled')}")
            self.console.print(f"Format: {enc.get('format')}")
            self.console.print(f"Remember password: {enc.get('remember_password')}")
            self.console.print(
                f"Stored password: {'yes (plaintext)' if enc.get('password') else 'no'}"
            )
            options = [
                ("Enable / disable encryption", "toggle"),
                ("Toggle remember-password", "remember"),
                ("Set / change stored password", "set"),
                ("Clear stored password", "clear"),
                ("Back", ""),
            ]
            choice = ui.choose("Select", options, console=self.console)
            if not choice:
                return
            if choice == "toggle":
                self.config.set("encryption.enabled", not enc.get("enabled", True))
                self.save()
            elif choice == "remember":
                remember = not bool(enc.get("remember_password"))
                self.config.set("encryption.remember_password", remember)
                if not remember:
                    self.config.set("encryption.password", "")
                self.save()
                if remember:
                    self.console.print(
                        "[yellow]Warning: storing the archive password in config.json is "
                        "less secure. The file is mode 0600.[/yellow]"
                    )
            elif choice == "set":
                try:
                    password = get_archive_password(
                        self.config,
                        confirm=True,
                        prompt=True,
                        console=self.console,
                        save=False,
                    )
                except ArchiveError as exc:
                    self.console.print(f"[red]{escape(str(exc))}[/red]")
                    continue
                self.config.set("encryption.remember_password", True)
                self.config.set("encryption.password", password)
                self.save()
                self.console.print(
                    "[yellow]Password stored in plaintext in config.json. "
                    "Anyone who can read that file can decrypt your archives.[/yellow]"
                )
            elif choice == "clear":
                self.config.set("encryption.password", "")
                self.config.set("encryption.remember_password", False)
                self.save()
                self.console.print("[green]Stored password cleared.[/green]")

    def configure_proxy(self) -> None:
        proxy = dict(self.config.data.get("proxy") or {})
        proxy["enabled"] = ui.confirm(
            "Enable a proxy for providers?",
            default=bool(proxy.get("enabled")),
            console=self.console,
        )
        if proxy["enabled"]:
            proxy["type"] = (
                ui.choose(
                    "Proxy type",
                    [("SOCKS5 (Telegram)", "socks5"), ("HTTP / HTTPS", "http")],
                    console=self.console,
                )
                or "socks5"
            )
            proxy["host"] = ui.ask(
                "Proxy host", default=str(proxy.get("host") or "127.0.0.1"), console=self.console
            )
            proxy["port"] = self._ask_int("Proxy port", int(proxy.get("port") or 1080))
            proxy["username"] = ui.ask(
                "Proxy username (blank = none)",
                default=str(proxy.get("username") or ""),
                allow_empty=True,
                console=self.console,
            )
            password = ui.ask(
                "Proxy password (blank = keep)",
                default="",
                secret=True,
                allow_empty=True,
                console=self.console,
            )
            if password:
                proxy["password"] = password
        self.config.data["proxy"] = proxy
        self.save()
        self.console.print("[green]Proxy settings saved.[/green]")

    def configure_git_dir(self) -> None:
        current = str(self.config.git_dir or "")
        self.console.print(
            "Storing Git metadata outside the vault helps on Android shared storage.\n"
            "Use ordinary Git commands with:\n"
            "  git --git-dir /path/to/metadata --work-tree /path/to/vault status"
        )
        value = ui.ask(
            "Git metadata directory (blank = inside vault)",
            default=current,
            allow_empty=True,
            console=self.console,
        )
        if value and self.require_repo_safe():
            self.console.print(
                "[red]Changing the metadata directory after the repository is initialized "
                "requires moving it manually. Edit config.json before running 'vaultsync init'.[/red]"
            )
            return
        self.config.data["git_dir"] = value
        self.save()

    def require_repo_safe(self) -> bool:
        try:
            git = self.git()
            return git.is_repo() and git.has_commits()
        except Exception:
            return False

    # ------------------------------------------------------------------ configuration menu

    def configuration_menu(self) -> None:
        while True:
            options = [
                ("Manage sources", "sources"),
                ("Manage accounts", "accounts"),
                ("Settings", "settings"),
                ("Show config path", "path"),
                ("Back", ""),
            ]
            choice = ui.choose("Configuration", options, console=self.console)
            if not choice:
                return
            if choice == "sources":
                self.manage_sources()
            elif choice == "accounts":
                self.manage_accounts()
            elif choice == "settings":
                self.settings_menu()
            elif choice == "path":
                self.console.print(str(self.config.path))
                self.console.print(
                    "[yellow]Secrets in this file are plaintext. Permissions are restricted "
                    "to your user.[/yellow]"
                )

    # ------------------------------------------------------------------ doctor

    def doctor(self, *, network: bool = False, as_json: bool = False) -> int:
        checks: list[dict[str, Any]] = []
        checks.append(
            {
                "name": "Python",
                "ok": sys.version_info >= (3, 11),
                "detail": f"{platform.python_version()} ({sys.executable})",
            }
        )
        checks.append(
            {
                "name": "Platform",
                "ok": True,
                "detail": f"{platform.system()} {platform.release()}"
                + (" · Termux" if is_termux() else " · Android" if is_android() else ""),
            }
        )
        checks.append(
            {
                "name": "Configuration",
                "ok": self.config.path.exists(),
                "detail": str(self.config.path),
            }
        )
        issues = self.config.validate()
        checks.append(
            {
                "name": "Configuration values",
                "ok": not issues,
                "detail": "; ".join(issues) if issues else "valid",
            }
        )
        checks.append(
            {
                "name": "Repository identity",
                "ok": bool(self.config.repository_id),
                "detail": f"id={self.config.repository_id or 'missing'} · device={self.config.device_id}",
            }
        )
        checks.extend(doctor_git_checks(self.config))
        if str(self.config.vault) and self.config.vault.exists() and self.git().is_repo():
            git = self.git()
            checks.append(
                {
                    "name": "Git identity",
                    "ok": bool(git.config_get("user.name") and git.config_get("user.email")),
                    "detail": f"{git.config_get('user.name') or '?'} <{git.config_get('user.email') or '?'}>",
                }
            )
            checks.append(
                {
                    "name": "Encryption",
                    "ok": bool(self.config.encryption_enabled),
                    "detail": (
                        "AES-256 archives enabled"
                        + (
                            " · password stored in config"
                            if self.config.get("encryption.password")
                            else " · password prompted per run"
                        )
                    ),
                }
            )
        labels = self.config.plaintext_secret_labels()
        checks.append(
            {
                "name": "Plaintext secrets",
                "ok": True,
                "detail": (
                    "config.json contains: " + ", ".join(labels)
                    if labels
                    else "none stored in config.json"
                ),
            }
        )
        try:
            from .providers import telegram as tg

            tg_ok = tg.telethon_available()
            active = self.config.telegram_active_account()
            session = False
            if active:
                try:
                    session = self.config.telegram_session_path(active).exists()
                except Exception:
                    session = False
            checks.append(
                {
                    "name": "Telegram",
                    "ok": tg_ok,
                    "detail": (
                        f"Telethon {'installed' if tg_ok else 'missing'} · "
                        f"account={active or 'none'} · session={'present' if session else 'missing'}"
                    ),
                }
            )
            empty_profiles = [
                row["name"] for row in tg.profile_rows(self.config) if not row["configured"]
            ]
            checks.append(
                {
                    "name": "Telegram API profiles",
                    "ok": bool(empty_profiles) is False,
                    "detail": (
                        "all profiles have credentials"
                        if not empty_profiles
                        else "empty profiles: " + ", ".join(empty_profiles)
                    ),
                }
            )
        except Exception as exc:
            checks.append({"name": "Telegram", "ok": False, "detail": str(exc)})
        try:
            from .providers import github as gh

            if gh.gh_available():
                accounts = gh.account_rows()
                checks.append(
                    {
                        "name": "GitHub CLI",
                        "ok": bool(accounts),
                        "detail": (
                            "accounts: " + ", ".join(row["account"] for row in accounts)
                            if accounts
                            else "installed but not authenticated"
                        ),
                    }
                )
            else:
                checks.append(
                    {"name": "GitHub CLI", "ok": False, "detail": gh.gh_installation_instructions()}
                )
        except Exception as exc:
            checks.append({"name": "GitHub CLI", "ok": False, "detail": str(exc)})
        try:
            from .providers import bale as bale

            checks.append(
                {
                    "name": "Bale (optional)",
                    "ok": True,
                    "detail": (
                        "balelink installed (experimental)"
                        if bale.balelink_available()
                        else 'not installed — pip install "vaultsync[bale]"'
                    ),
                }
            )
        except Exception as exc:
            checks.append({"name": "Bale (optional)", "ok": False, "detail": str(exc)})
        try:
            from .providers import s3 as s3

            checks.append(
                {
                    "name": "Boto3",
                    "ok": s3.boto3_available(),
                    "detail": "installed" if s3.boto3_available() else "missing",
                }
            )
        except Exception as exc:
            checks.append({"name": "Boto3", "ok": False, "detail": str(exc)})
        enabled = self.config.enabled_sources()
        checks.append(
            {
                "name": "Sources",
                "ok": bool(enabled) or not self.config.sources,
                "detail": (
                    f"{len(enabled)} enabled / {len(self.config.sources)} configured"
                    if self.config.sources
                    else "none configured"
                ),
            }
        )
        proxy = self.config.proxy_for()
        checks.append(
            {
                "name": "Proxy",
                "ok": True,
                "detail": (
                    f"{proxy['type']}://{proxy['host']}:{proxy['port']}"
                    if proxy
                    else "direct connection"
                ),
            }
        )
        if network:
            checks.extend(self._network_checks())
        if as_json:
            print(json.dumps(checks, indent=2, ensure_ascii=False))
        else:
            ui.render_doctor(checks, self.console)
            failures = [check for check in checks if not check.get("ok")]
            if failures:
                self.console.print(f"[yellow]{len(failures)} check(s) need attention.[/yellow]")
            else:
                self.console.print("[green]All checks passed.[/green]")
        return 0 if not [check for check in checks if not check.get("ok")] else 1

    def _network_checks(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for source in self.config.enabled_sources():
            try:
                provider = create_provider(source, self.config, self.console)
            except Exception as exc:
                results.append(
                    {"name": f"Live: {source.get('name')}", "ok": False, "detail": str(exc)}
                )
                continue

            async def run_check(provider: Any = provider) -> Any:
                try:
                    return await provider.check()
                finally:
                    await provider.close()

            try:
                check = asyncio.run(run_check())
                results.append(
                    {
                        "name": f"Live: {source.get('name')}",
                        "ok": check.ok,
                        "detail": (check.message + (" · " + check.detail if check.detail else "")),
                    }
                )
            except Exception as exc:
                results.append(
                    {"name": f"Live: {source.get('name')}", "ok": False, "detail": str(exc)}
                )
        return results


# --------------------------------------------------------------------------- entry


def _load_app(args: argparse.Namespace, *, allow_missing: bool = False) -> App | None:
    path = Path(args.config).expanduser() if args.config else default_config_path()
    if not path.exists():
        if allow_missing:
            return App(Config(path), no_color=args.no_color)
        if ui.is_interactive():
            app = App(Config(path), no_color=args.no_color)
            app.first_run()
            return app
        print(
            f"VaultSync is not configured ({path}). Run 'vaultsync init --vault /path/to/vault'.",
            file=sys.stderr,
        )
        return None
    try:
        return App.load(path, no_color=args.no_color)
    except ConfigError as exc:
        print(f"Cannot load configuration: {exc}", file=sys.stderr)
        return None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command

    if command == "init":
        app = _load_app(args, allow_missing=True)
        if app is None:
            return 1
        try:
            app.init_wizard(args)
        except (ConfigError, GitError, OSError) as exc:
            app.console.print(f"[red]{escape(str(exc))}[/red]")
            return 1
        return 0

    app = _load_app(args)
    if app is None:
        return 1

    try:
        if command is None:
            return app.interactive()
        if command == "sync":
            if args.source and args.all:
                app.console.print("[red]Use either --source or --all, not both.[/red]")
                return 2
            report = app.sync(
                args.source or None,
                automatic=True,
                dry_run=args.dry_run,
                allow_mass_deletion=args.allow_mass_deletion,
            )
            return report.exit_code
        if command == "status":
            return app.show_status(as_json=args.json)
        if command == "log":
            return app.show_log(args.number)
        if command == "diff":
            return app.show_diff(args.rev, staged=args.staged)
        if command == "restore":
            return app.restore_interactive(args.path, args.rev)
        if command == "recover":
            return app.recover(
                args.rev,
                dry_run=args.dry_run,
                yes=args.yes,
                sync=args.sync,
            )
        if command == "commit":
            return app.commit_interactive(
                args.message, allow_mass_deletion=args.allow_mass_deletion
            )
        if command == "conflicts":
            return app.conflicts_interactive(abort=args.abort)
        if command == "login":
            provider = args.provider
            if not provider:
                provider = ui.choose(
                    "Provider",
                    [
                        ("Telegram", "telegram"),
                        ("GitHub", "github"),
                        ("Bale (Experimental)", "bale"),
                    ],
                    console=app.console,
                )
            if provider == "telegram":
                return app.login_telegram(args.account, args.profile)
            if provider == "github":
                return app.login_github(args.account)
            if provider == "bale":
                return app.login_bale(args.account)
            return 2
        if command == "accounts":
            ui.render_accounts(app.config, app.console)
            return 0
        if command == "sources":
            ui.render_sources(app.config, show_index=True)
            return 0
        if command == "configure":
            app.configuration_menu()
            return 0
        if command == "settings":
            app.settings_menu()
            return 0
        if command == "doctor":
            return app.doctor(network=args.network, as_json=args.json)
    except (ConfigError, GitError, ArchiveError, ProviderError, ProviderUnavailable) as exc:
        app.console.print(f"[red]{escape(str(exc))}[/red]")
        return 1
    except KeyboardInterrupt:
        app.console.print("\n[dim]Cancelled.[/dim]")
        return 130
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
