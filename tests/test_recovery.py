"""Tests for whole-vault recovery from local Git history."""

from __future__ import annotations

from pathlib import Path

from vaultsync.config import Config
from vaultsync.git import Git
from vaultsync.recovery import apply_recovery, plan_recovery

from tests.helpers import make_config, run_sync, write_file


async def test_recover_restores_deleted_files(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop")
    names = ("a.md", "b.md", "c.md", "d.md")
    for name in names:
        write_file(config, name, name)
    report = await run_sync(config, store)
    assert report.status == "success", report.message
    good_head = Git(config.vault).head()

    # Simulate the failure that motivated the guard: the vault loses every
    # tracked file and the loss is committed anyway.
    for name in names:
        (config.vault / name).unlink()
    report = await run_sync(config, store, allow_mass_deletion=True)
    assert report.status == "success", report.message
    assert not any((config.vault / name).exists() for name in names)

    git = Git(config.vault, config.git_dir)
    plan = plan_recovery(git)
    assert plan.source == good_head
    assert set(plan.missing) == set(names)
    assert plan.needed

    commit = apply_recovery(git, plan)
    assert commit
    for name in names:
        assert (config.vault / name).read_text() == name

    # The recovery commit is ordinary history and can be published.
    report = await run_sync(config, store)
    assert report.status == "success", report.message


async def test_recover_reports_nothing_to_do(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "note")
    report = await run_sync(config, store)
    assert report.status == "success", report.message

    plan = plan_recovery(Git(config.vault, config.git_dir))
    assert not plan.needed
    assert apply_recovery(Git(config.vault, config.git_dir), plan) is None


async def test_recover_with_separate_git_dir(tmp_path: Path) -> None:
    """Android keeps Git metadata outside the vault; recovery must still work."""
    store: dict[str, bytes] = {}
    vault = tmp_path / "android" / "vault"
    git_dir = tmp_path / "android" / "metadata"
    vault.mkdir(parents=True)
    git = Git(vault, git_dir)
    git.init("main")
    git.ensure_local_identity("Test User", "test@example.com")
    config = Config(tmp_path / "android" / "config.json")
    config.data.update(
        {
            "vault": str(vault),
            "git_dir": str(git_dir),
            "device_id": "android",
            "branch": "main",
            "repository_id": "11111111-2222-3333-4444-555555555555",
            "auto_commit": True,
        }
    )
    config.set("encryption.enabled", True)
    config.set("encryption.remember_password", True)
    config.set("encryption.password", "correct horse battery staple")
    config.data["sources"] = [
        {
            "name": "memory",
            "type": "s3",
            "enabled": True,
            "bucket": "test-bucket",
            "prefix": "vaultsync/",
        }
    ]
    config.save()

    names = ("a.md", "b.md", "c.md", "d.md")
    for name in names:
        write_file(config, name, name)
    assert (await run_sync(config, store)).status == "success"
    good_head = Git(vault, git_dir).head()

    for name in names:
        (vault / name).unlink()
    assert (await run_sync(config, store, allow_mass_deletion=True)).status == "success"
    assert not any((vault / name).exists() for name in names)

    plan = plan_recovery(Git(vault, git_dir))
    assert plan.source == good_head
    commit = apply_recovery(Git(vault, git_dir), plan)
    assert commit
    for name in names:
        assert (vault / name).read_text() == name
    assert not (vault / ".git").exists()
