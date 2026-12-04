"""Rich-based terminal rendering and small input helpers.

VaultSync intentionally uses a line-oriented menu rather than a full-screen TUI
so it works identically in a normal terminal, over SSH, and in Termux.
"""

from __future__ import annotations

import getpass
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .config import Config
from .git import GitStatus


def console(no_color: bool = False) -> Console:
    return Console(no_color=no_color or bool(__import__("os").environ.get("NO_COLOR")))


def _mask(value: str, keep: int = 4) -> str:
    if not value:
        return "(not set)"
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]


def source_detail(source: dict[str, Any]) -> str:
    source_type = source.get("type")
    if source_type == "telegram":
        return f"account={source.get('account') or '?'} · destination={source.get('destination') or '?'}"
    if source_type == "bale":
        return f"account={source.get('account') or '?'} · destination={source.get('destination') or '?'}"
    if source_type == "git":
        return f"{source.get('mode', 'native')} · {source.get('remote') or 'no remote'}"
    if source_type == "github":
        return (
            f"{source.get('mode', 'encrypted')} · "
            f"{source.get('account') or 'active account'} · "
            f"{source.get('repository') or 'no repository'}"
        )
    if source_type == "s3":
        prefix = source.get("prefix") or "vaultsync/"
        return f"bucket={source.get('bucket') or '?'} · prefix={prefix}"
    return ""


def source_configured(config: Config, source: dict[str, Any]) -> bool:
    source_type = source.get("type")
    if source_type == "telegram":
        account = config.telegram_account(str(source.get("account") or ""))
        if not account:
            return False
        try:
            session = config.telegram_session_path(str(source.get("account")))
        except Exception:
            return False
        return session.exists() and bool(source.get("destination"))
    if source_type == "bale":
        account = config.bale_account(str(source.get("account") or ""))
        if not account:
            return False
        try:
            from .providers.bale import bale_session_dir, balelink_available

            if not balelink_available():
                return False
            import balelink

            store = balelink.SessionStore(bale_session_dir(config))
            return store.exists(config.bale_session_name(str(source.get("account")))) and bool(
                source.get("destination")
            )
        except Exception:
            return False
    if source_type == "git":
        return bool(source.get("remote"))
    if source_type == "github":
        return bool(source.get("repository"))
    if source_type == "s3":
        return bool(source.get("bucket"))
    return False


def render_header(config: Config, status: GitStatus) -> None:
    console = Console()
    console.print("[bold]VaultSync[/bold]")
    console.print("─" * 36, style="dim")
    console.print(f"Vault: {escape(config.vault_display)}")
    console.print(f"Device: {escape(config.device_id)}")
    console.print(f"Branch: {escape(status.branch or config.branch)}")
    console.print(f"HEAD: {escape(status.short_head or '(none)')}")
    console.print(f"Local changes: {status.changes}")


def render_accounts_line(config: Config) -> None:
    console = Console()
    parts: list[str] = []
    tg = config.telegram_active_account()
    if tg:
        session_ok = False
        try:
            session_ok = config.telegram_session_path(tg).exists()
        except Exception:
            pass
        marker = "authorized" if session_ok else "session missing"
        parts.append(f"Telegram: {escape(tg)} ({marker})")
    else:
        parts.append("Telegram: no account")
    try:
        from .providers.github import active_account, gh_available

        if gh_available():
            gh_account = active_account()
            parts.append(f"GitHub: {escape(gh_account or 'not logged in')}")
        else:
            parts.append("GitHub: gh not installed")
    except Exception:
        parts.append("GitHub: unavailable")
    bale = config.bale_active_account()
    parts.append(f"Bale: {escape(bale) if bale else 'no account'}")
    console.print("[bold]Accounts[/bold] " + " · ".join(parts), style="dim")


def render_sources(config: Config, *, show_index: bool = False) -> None:
    console = Console()
    sources = config.sources
    if not sources:
        console.print("[dim]No sources configured yet.[/dim]")
        return
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    if show_index:
        table.add_column("#", width=3, justify="right")
    table.add_column("Source")
    table.add_column("Type")
    table.add_column("State")
    table.add_column("Details", overflow="fold")
    for index, source in enumerate(sources, start=1):
        enabled = bool(source.get("enabled"))
        configured = source_configured(config, source)
        if enabled and configured:
            state = "[green]● enabled[/green]"
        elif enabled:
            state = "[yellow]● incomplete[/yellow]"
        else:
            state = "[dim]○ disabled[/dim]"
        row = [
            str(source.get("name", "?")),
            str(source.get("type", "?")),
            state,
            source_detail(source),
        ]
        if show_index:
            row.insert(0, str(index))
        table.add_row(*row)
    console.print("[bold]Sources[/bold]")
    console.print(table)


def render_menu(config: Config, status: GitStatus) -> None:
    console = Console()
    render_header(config, status)
    console.print()
    render_sources(config)
    console.print()
    render_accounts_line(config)
    console.print()
    console.print("[bold]Synchronization[/bold]")
    console.print(" [1] Automatic synchronization")
    console.print(" [2] Telegram")
    console.print(" [3] Git SSH / HTTPS")
    console.print(" [4] GitHub")
    console.print(" [5] S3")
    console.print(" [6] Bale (Experimental)")
    console.print()
    console.print("[bold]Git[/bold]")
    console.print(" [7] Status")
    console.print(" [8] Commit")
    console.print(" [9] History")
    console.print(" [10] Diff")
    console.print(" [11] Restore")
    console.print(" [12] Resolve conflicts")
    console.print()
    console.print("[bold]Configuration[/bold]")
    console.print(" [13] Manage sources")
    console.print(" [14] Manage accounts")
    console.print(" [15] Settings")
    console.print(" [16] Diagnostics")
    console.print()
    console.print(" [0] Exit")
    console.print()


def render_status(config: Config, status: GitStatus, console: Console | None = None) -> None:
    console = console or Console()
    render_header(config, status)
    console.print()
    if status.operation:
        console.print(f"[yellow]Unfinished Git operation: {escape(status.operation)}[/yellow]")
    if status.conflicts:
        console.print("[bold red]Conflicts[/bold red]")
        for path in status.conflicts:
            console.print(f"  · {escape(path)}")
    groups = [
        ("Staged", status.staged),
        ("Modified", status.modified),
        ("Deleted", status.deleted),
        ("Untracked", status.untracked),
    ]
    any_files = False
    for label, files in groups:
        if files:
            any_files = True
            console.print(f"[bold]{label}[/bold] ({len(files)})")
            for path in files[:50]:
                console.print(f"  · {escape(path)}")
            if len(files) > 50:
                console.print(f"  … and {len(files) - 50} more")
    if not any_files and not status.conflicts:
        console.print("[green]Working tree clean.[/green]")
    console.print()
    render_sources(config)
    console.print()
    render_accounts_line(config)


def render_history(commits: Iterable[Any], console: Console | None = None) -> None:
    console = console or Console()
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("Commit", style="cyan", no_wrap=True)
    table.add_column("Date", no_wrap=True)
    table.add_column("Author")
    table.add_column("Subject", overflow="fold")
    rows = list(commits)
    for commit in rows:
        table.add_row(
            commit.short, commit.date[:19].replace("T", " "), commit.author, commit.subject
        )
    if not rows:
        console.print("[dim]No commits yet.[/dim]")
    else:
        console.print(table)


def render_accounts(config: Config, console: Console | None = None) -> None:
    console = console or Console()
    from .providers import bale as bale_provider
    from .providers import telegram as telegram_provider

    console.print("[bold]Telegram accounts[/bold]")
    rows = telegram_provider.account_rows(config)
    if rows:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("Name")
        table.add_column("Phone")
        table.add_column("Username")
        table.add_column("API profile")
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
        console.print(table)
    else:
        console.print("[dim]No Telegram accounts. Run 'vaultsync login telegram'.[/dim]")

    console.print()
    console.print("[bold]Bale accounts (experimental)[/bold]")
    try:
        bale_rows = bale_provider.account_rows(config)
    except Exception:
        bale_rows = []
    if bale_rows:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("Name")
        table.add_column("Phone")
        table.add_column("Session")
        table.add_column("Active")
        for row in bale_rows:
            table.add_row(row["name"], row["phone"], row["session"], "yes" if row["active"] else "")
        console.print(table)
    else:
        console.print("[dim]No Bale accounts (optional experimental provider).[/dim]")

    console.print()
    console.print("[bold]GitHub accounts[/bold]")
    try:
        from .providers.github import account_rows, gh_available

        if not gh_available():
            console.print("[dim]GitHub CLI (gh) is not installed.[/dim]")
        else:
            gh_rows = account_rows()
            if gh_rows:
                table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
                table.add_column("Account")
                table.add_column("Host")
                table.add_column("Protocol")
                table.add_column("Active")
                for row in gh_rows:
                    table.add_row(
                        row["account"],
                        row["host"],
                        row.get("protocol") or "—",
                        "yes" if row.get("active") else "",
                    )
                console.print(table)
            else:
                console.print("[dim]No GitHub account is authenticated.[/dim]")
    except Exception as exc:
        console.print(f"[yellow]GitHub status unavailable: {escape(str(exc))}[/yellow]")


def render_doctor(checks: list[dict[str, Any]], console: Console | None = None) -> None:
    console = console or Console()
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("Check")
    table.add_column("Result")
    table.add_column("Detail", overflow="fold")
    for check in checks:
        ok = bool(check.get("ok"))
        table.add_row(
            str(check.get("name", "?")),
            "[green]OK[/green]" if ok else "[red]FAIL[/red]",
            escape(str(check.get("detail", ""))),
        )
    console.print(table)


def ask(
    prompt: str,
    *,
    default: str = "",
    secret: bool = False,
    allow_empty: bool = False,
    console: Console | None = None,
) -> str:
    console = console or Console()
    suffix = f" [{escape(default)}]" if default and not secret else ""
    try:
        if secret:
            value = getpass.getpass(f"{prompt}: ")
        else:
            value = console.input(f"{escape(prompt)}{suffix}: ")
    except (EOFError, KeyboardInterrupt) as exc:
        raise SystemExit(130) from exc
    value = value.strip() if not secret else value
    if not value:
        value = default
    if not value and not allow_empty:
        console.print("[yellow]A value is required.[/yellow]")
        return ask(
            prompt,
            default=default,
            secret=secret,
            allow_empty=allow_empty,
            console=console,
        )
    return value


def confirm(prompt: str, *, default: bool = False, console: Console | None = None) -> bool:
    console = console or Console()
    hint = "[Y/n]" if default else "[y/N]"
    try:
        value = console.input(f"{escape(prompt)} {hint}: ").strip().lower()
    except (EOFError, KeyboardInterrupt) as exc:
        raise SystemExit(130) from exc
    if not value:
        return default
    return value in {"y", "yes"}


def choose(
    prompt: str,
    options: list[tuple[str, str]],
    *,
    console: Console | None = None,
    allow_zero: bool = True,
) -> str:
    """Render a numbered choice list and return the selected value."""
    console = console or Console()
    for index, (label, _value) in enumerate(options, start=1):
        console.print(f" [{index}] {label}")
    if allow_zero:
        console.print(" [0] Back")
    while True:
        raw = ask(prompt, console=console, allow_empty=True)
        try:
            number = int(raw)
        except ValueError:
            console.print("[yellow]Enter a number.[/yellow]")
            continue
        if number == 0 and allow_zero:
            return ""
        if 1 <= number <= len(options):
            return options[number - 1][1]
        console.print("[yellow]Invalid selection.[/yellow]")


def pause(console: Console | None = None) -> None:
    console = console or Console()
    try:
        console.input("\n[dim]Press Enter to continue…[/dim]")
    except (EOFError, KeyboardInterrupt):
        pass


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def display_path(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)
