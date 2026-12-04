"""Pytest fixtures shared by the VaultSync suite."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from vaultsync.config import Config
from vaultsync.git import Git
from vaultsync.util import slugify


@pytest.fixture
def git_repo(tmp_path: Path) -> Git:
    vault = tmp_path / "vault"
    vault.mkdir()
    git = Git(vault)
    git.init("main")
    git.ensure_local_identity("Test User", "test@example.com")
    return git


@pytest.fixture
def config(tmp_path: Path, git_repo: Git) -> Config:
    config = Config(tmp_path / "config.json")
    config.data.update(
        {
            "vault": str(git_repo.worktree),
            "device_id": "desktop",
            "branch": "main",
            "repository_id": "11111111-2222-3333-4444-555555555555",
        }
    )
    config.set("encryption.enabled", True)
    config.set("encryption.remember_password", True)
    config.set("encryption.password", "correct horse battery staple")
    config.save()
    return config


@pytest.fixture
def bare_remote(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)],
        check=True,
        capture_output=True,
        text=True,
    )
    return remote


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "VAULTSYNC_CONFIG",
        "VAULTSYNC_VAULT",
        "VAULTSYNC_DEVICE_ID",
        "VAULTSYNC_BRANCH",
        "VAULTSYNC_REPOSITORY_ID",
        "VAULTSYNC_PASSWORD",
        "VAULTSYNC_PROXY",
        "VAULTSYNC_TELEGRAM_API_ID",
        "VAULTSYNC_TELEGRAM_API_HASH",
        "NO_COLOR",
    ):
        monkeypatch.delenv(name, raising=False)
    # Keep environment-dependent tests deterministic.
    monkeypatch.setenv("NO_COLOR", "1")


def pytest_configure(config: pytest.Config) -> None:
    # Nothing global is required; this hook keeps the fixture module explicit.
    del config


def pytest_report_header(config: pytest.Config) -> str:
    del config
    return f"vaultsync tests · git={subprocess.run(['git', '--version'], capture_output=True, text=True).stdout.strip()}"


def make_unique_name(value: str) -> str:
    return slugify(value, fallback="test", max_length=20)


def is_windows() -> bool:
    return os.name == "nt"
