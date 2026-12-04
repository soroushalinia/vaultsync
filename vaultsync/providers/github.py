"""GitHub provider built on the official GitHub CLI (``gh``)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..config import Config
from ..util import redact
from . import ProviderCheck, ProviderError, ProviderUnavailable
from .git import GitProvider

GH_HOST = "github.com"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def gh_available() -> bool:
    return shutil.which("gh") is not None


def gh_executable() -> str:
    path = shutil.which("gh")
    if not path:
        raise ProviderUnavailable(
            "GitHub CLI (gh) is not installed. "
            "Linux: https://github.com/cli/cli#installation · "
            "Termux: pkg install gh · Windows: winget install GitHub.cli"
        )
    return path


def gh_installation_instructions() -> str:
    if sys.platform == "win32":
        return (
            "GitHub CLI is missing. Install it with:\n"
            "  winget install --id GitHub.cli\n"
            "or download it from https://cli.github.com/"
        )
    return (
        "GitHub CLI is missing. Install it with:\n"
        "  Debian/Ubuntu: sudo apt install gh\n"
        "  Fedora: sudo dnf install gh\n"
        "  Arch: sudo pacman -S github-cli\n"
        "  Termux: pkg install gh\n"
        "  macOS: brew install gh\n"
        "More: https://cli.github.com/"
    )


def _run_gh(
    *args: str,
    check: bool = False,
    timeout: int = 60,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [gh_executable(), *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input=input_text,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"gh {' '.join(args)} timed out") from exc
    if check and result.returncode != 0:
        detail = redact((result.stderr or result.stdout or "").strip())
        raise ProviderError(f"gh {' '.join(args)} failed: {detail}")
    return result


def _gh_json(*args: str, timeout: int = 60) -> Any:
    result = _run_gh(*args, timeout=timeout)
    if result.returncode != 0:
        detail = redact((result.stderr or result.stdout or "").strip())
        raise ProviderError(f"gh {' '.join(args)} failed: {detail}")
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError as exc:
        raise ProviderError("GitHub CLI returned invalid JSON") from exc


def parse_auth_status(text: str) -> list[dict[str, Any]]:
    """Parse ``gh auth status`` output into account records."""
    accounts: list[dict[str, Any]] = []
    host = GH_HOST
    current: dict[str, Any] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not raw_line.startswith((" ", "\t")) and re.match(r"^[A-Za-z0-9.-]+$", line):
            host = line
            current = None
            continue
        match = re.search(r"account\s+(\S+)", line)
        if match and "Logged in" in line:
            current = {
                "host": host,
                "account": match.group(1),
                "active": False,
                "protocol": "",
                "state": "authorized",
            }
            accounts.append(current)
            continue
        if current is None:
            continue
        active = re.search(r"Active account:\s*(true|false)", line, re.IGNORECASE)
        if active:
            current["active"] = active.group(1).lower() == "true"
            continue
        protocol = re.search(r"Git operations protocol:\s*(\S+)", line)
        if protocol:
            current["protocol"] = protocol.group(1)
    return accounts


def auth_accounts(hostname: str = GH_HOST) -> list[dict[str, Any]]:
    if not gh_available():
        return []
    result = _run_gh("auth", "status", "--hostname", hostname, timeout=30)
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    return [item for item in parse_auth_status(output) if item.get("host") == hostname]


def active_account(hostname: str = GH_HOST) -> str:
    for account in auth_accounts(hostname):
        if account.get("active"):
            return str(account["account"])
    return ""


def login_account(
    hostname: str = GH_HOST,
    *,
    protocol: str = "https",
    scopes: str = "repo,read:org,gist",
) -> int:
    """Run GitHub's official browser/device authorization flow."""
    gh_executable()
    args = [
        "auth",
        "login",
        "--hostname",
        hostname,
        "--web",
        "--git-protocol",
        "ssh" if protocol == "ssh" else "https",
    ]
    if scopes:
        args.extend(["--scopes", scopes])
    print(
        "GitHub will show a one-time code and a URL. "
        "Complete it in any browser, including on another device."
    )
    try:
        return subprocess.run([gh_executable(), *args], check=False).returncode
    except KeyboardInterrupt:
        return 130


def logout_account(account: str, hostname: str = GH_HOST) -> int:
    result = _run_gh("auth", "logout", "--hostname", hostname, "--user", account, timeout=60)
    if result.returncode != 0:
        raise ProviderError(redact((result.stderr or result.stdout or "").strip()))
    return result.returncode


def switch_account(account: str, hostname: str = GH_HOST) -> int:
    result = _run_gh("auth", "switch", "--hostname", hostname, "--user", account, timeout=60)
    if result.returncode != 0:
        raise ProviderError(redact((result.stderr or result.stdout or "").strip()))
    return result.returncode


def setup_git(hostname: str = GH_HOST) -> None:
    if not gh_available():
        return
    result = _run_gh("auth", "setup-git", "--hostname", hostname, timeout=60)
    if result.returncode != 0:
        raise ProviderError(redact((result.stderr or result.stdout or "").strip()))


def list_repositories(limit: int = 100, *, private_only: bool = False) -> list[dict[str, Any]]:
    gh_executable()
    data = _gh_json(
        "repo",
        "list",
        "--limit",
        str(limit),
        "--json",
        "nameWithOwner,visibility,isPrivate,sshUrl,url,description",
        timeout=60,
    )
    if not isinstance(data, list):
        return []
    repos = [item for item in data if isinstance(item, dict)]
    if private_only:
        repos = [item for item in repos if item.get("isPrivate")]
    return repos


def view_repository(repository: str, hostname: str = GH_HOST) -> dict[str, Any]:
    data = _gh_json(
        "repo",
        "view",
        repository,
        "--json",
        "nameWithOwner,visibility,isPrivate,sshUrl,url,description,defaultBranchRef",
        timeout=60,
    )
    return data if isinstance(data, dict) else {}


def create_private_repository(
    name: str,
    *,
    description: str = "VaultSync encrypted vault storage",
) -> dict[str, Any]:
    gh_executable()
    result = _run_gh(
        "repo",
        "create",
        name,
        "--private",
        "--description",
        description,
        "--disable-issues",
        "--disable-wiki",
        timeout=120,
    )
    if result.returncode != 0:
        raise ProviderError(redact((result.stderr or result.stdout or "").strip()))
    try:
        return view_repository(name)
    except ProviderError:
        return {"nameWithOwner": name, "isPrivate": True}


def repository_url(repository: str, protocol: str = "https", hostname: str = GH_HOST) -> str:
    slug = str(repository or "").strip().strip("/")
    if not _REPO_RE.match(slug):
        raise ProviderError(f"GitHub repository must look like 'owner/name'. Got: {repository!r}")
    if protocol == "ssh":
        return f"git@{hostname}:{slug}.git"
    return f"https://{hostname}/{slug}.git"


class GitHubProvider(GitProvider):
    type = "github"
    display_name = "GitHub"

    def __init__(self, source: dict[str, Any], config: Config, console: Any = None):
        self.repository = str(source.get("repository") or "").strip()
        self.hostname = str(source.get("hostname") or GH_HOST)
        self.protocol = str(source.get("protocol") or "https")
        self.account_name = str(source.get("account") or "")
        remote = repository_url(self.repository, self.protocol, self.hostname)
        prepared = dict(source)
        prepared["remote"] = remote
        prepared.setdefault("mode", "encrypted")
        super().__init__(prepared, config, console)

    def _ensure_ready(self) -> None:
        gh_executable()
        accounts = auth_accounts(self.hostname)
        if not accounts:
            raise ProviderError("GitHub is not authenticated. Run: vaultsync login github")
        if self.account_name:
            names = {item["account"] for item in accounts}
            if self.account_name not in names:
                raise ProviderError(
                    f"GitHub account {self.account_name!r} is not authenticated. "
                    "Run: vaultsync login github"
                )
            active = active_account(self.hostname)
            if active and active != self.account_name:
                raise ProviderError(
                    f"Active GitHub account is {active!r}, but source {self.name!r} "
                    f"uses {self.account_name!r}. Run 'vaultsync accounts' to switch."
                )
        if self.protocol == "https":
            setup_git(self.hostname)

    async def check(self) -> ProviderCheck:
        try:
            self._ensure_ready()
            info = view_repository(self.repository, self.hostname)
        except ProviderError as exc:
            return ProviderCheck(False, str(exc))
        base = await super().check()
        if not base.ok:
            return base
        visibility = str(info.get("visibility") or "").lower()
        detail = f"{info.get('nameWithOwner') or self.repository} · {visibility or 'unknown'}"
        if self.is_native:
            detail += " · native plaintext mode"
        if visibility == "public":
            detail += " · WARNING: repository is public"
        return ProviderCheck(base.ok, base.message, detail)

    async def fetch_native(self) -> tuple[str, str] | None:
        self._ensure_ready()
        return await super().fetch_native()

    async def publish_native(self) -> str:
        self._ensure_ready()
        return await super().publish_native()

    async def list_archives(self):
        self._ensure_ready()
        return await super().list_archives()

    async def upload(self, archive_path: Path, manifest: Any, progress: Any = None) -> str:
        self._ensure_ready()
        return await super().upload(archive_path, manifest, progress)


def account_rows(hostname: str = GH_HOST) -> list[dict[str, Any]]:
    return auth_accounts(hostname)
