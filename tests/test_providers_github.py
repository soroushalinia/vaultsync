"""GitHub CLI parsing and provider safety tests (no network calls)."""

from __future__ import annotations

import pytest
from vaultsync.config import Config
from vaultsync.providers import ProviderCheck, ProviderError
from vaultsync.providers import github as gh
from vaultsync.providers.git import GitProvider
from vaultsync.providers.github import GitHubProvider, parse_auth_status, repository_url

SAMPLE_STATUS = """
github.com
  ✓ Logged in to github.com account soroushalinia (keyring)
  - Active account: true
  - Git operations protocol: https
  - Token: gho_abcdefghijklmnopqrstuvwxyz
  - Token scopes: 'gist', 'read:org', 'repo'

ghe.example.com
  ✓ Logged in to ghe.example.com account work (keyring)
  - Active account: false
  - Git operations protocol: ssh
"""


def test_parse_auth_status() -> None:
    accounts = parse_auth_status(SAMPLE_STATUS)
    assert len(accounts) == 2
    assert accounts[0] == {
        "host": "github.com",
        "account": "soroushalinia",
        "active": True,
        "protocol": "https",
        "state": "authorized",
    }
    assert accounts[1]["host"] == "ghe.example.com"
    assert accounts[1]["account"] == "work"
    assert accounts[1]["active"] is False
    assert accounts[1]["protocol"] == "ssh"


def test_repository_url() -> None:
    assert repository_url("owner/repo") == "https://github.com/owner/repo.git"
    assert repository_url("owner/repo", "ssh") == "git@github.com:owner/repo.git"
    assert repository_url("owner/repo", "https", "ghe.example.com") == (
        "https://ghe.example.com/owner/repo.git"
    )
    with pytest.raises(ProviderError):
        repository_url("not a repository")
    with pytest.raises(ProviderError):
        repository_url("")


def _provider(account: str = "soroushalinia") -> GitHubProvider:
    config = Config()
    return GitHubProvider(
        {
            "name": "github",
            "type": "github",
            "repository": "owner/repo",
            "account": account,
            "protocol": "https",
            "mode": "encrypted",
        },
        config,
    )


def test_ensure_ready_requires_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()
    monkeypatch.setattr(gh, "gh_executable", lambda: "/bin/gh")
    monkeypatch.setattr(gh, "auth_accounts", lambda hostname="github.com": [])
    with pytest.raises(ProviderError, match="not authenticated"):
        provider._ensure_ready()


def test_ensure_ready_rejects_account_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider("soroushalinia")
    monkeypatch.setattr(gh, "gh_executable", lambda: "/bin/gh")
    monkeypatch.setattr(
        gh,
        "auth_accounts",
        lambda hostname="github.com": [
            {"host": hostname, "account": "soroushalinia", "active": False},
            {"host": hostname, "account": "someoneelse", "active": True},
        ],
    )
    monkeypatch.setattr(gh, "active_account", lambda hostname="github.com": "someoneelse")
    monkeypatch.setattr(gh, "setup_git", lambda hostname="github.com": None)
    with pytest.raises(ProviderError, match="Active GitHub account"):
        provider._ensure_ready()


def test_ensure_ready_requires_named_account(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider("missing")
    monkeypatch.setattr(gh, "gh_executable", lambda: "/bin/gh")
    monkeypatch.setattr(
        gh,
        "auth_accounts",
        lambda hostname="github.com": [
            {"host": hostname, "account": "soroushalinia", "active": True}
        ],
    )
    with pytest.raises(ProviderError, match="not authenticated"):
        provider._ensure_ready()


def test_ensure_ready_sets_up_git(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider("soroushalinia")
    calls: list[str] = []
    monkeypatch.setattr(gh, "gh_executable", lambda: "/bin/gh")
    monkeypatch.setattr(
        gh,
        "auth_accounts",
        lambda hostname="github.com": [
            {"host": hostname, "account": "soroushalinia", "active": True}
        ],
    )
    monkeypatch.setattr(gh, "active_account", lambda hostname="github.com": "soroushalinia")
    monkeypatch.setattr(gh, "setup_git", lambda hostname="github.com": calls.append(hostname))
    provider._ensure_ready()
    assert calls == ["github.com"]


async def test_github_check_warns_for_public_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()
    monkeypatch.setattr(provider, "_ensure_ready", lambda: None)
    monkeypatch.setattr(
        gh,
        "view_repository",
        lambda repository, hostname="github.com": {
            "nameWithOwner": repository,
            "visibility": "public",
        },
    )

    async def fake_check(self):
        return ProviderCheck(True, "base ok", "base detail")

    monkeypatch.setattr(GitProvider, "check", fake_check)
    check = await provider.check()
    assert check.ok
    assert "WARNING" in check.detail
    assert "owner/repo" in check.detail


async def test_github_check_private_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()
    monkeypatch.setattr(provider, "_ensure_ready", lambda: None)
    monkeypatch.setattr(
        gh,
        "view_repository",
        lambda repository, hostname="github.com": {
            "nameWithOwner": repository,
            "visibility": "private",
        },
    )

    async def fake_check(self):
        return ProviderCheck(True, "base ok")

    monkeypatch.setattr(GitProvider, "check", fake_check)
    check = await provider.check()
    assert check.ok
    assert "WARNING" not in check.detail


async def test_github_check_reports_repository_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()
    monkeypatch.setattr(provider, "_ensure_ready", lambda: None)

    def fail(repository, hostname="github.com"):
        raise ProviderError("repository missing")

    monkeypatch.setattr(gh, "view_repository", fail)
    check = await provider.check()
    assert not check.ok
    assert "repository missing" in check.message
