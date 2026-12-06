"""Synchronization engine tests using an in-memory archive provider."""

from __future__ import annotations

from pathlib import Path

from vaultsync.git import Git
from vaultsync.sync import SyncLock

from tests.helpers import (
    MemoryProvider,
    make_config,
    make_encrypted_git_config,
    make_native_config,
    run_sync,
    write_file,
)


async def test_two_device_roundtrip(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    desktop = make_config(tmp_path, "desktop")
    phone = make_config(tmp_path, "phone")

    write_file(desktop, "desktop.md", "from desktop")
    report = await run_sync(desktop, store)
    assert report.status == "success", report.message
    assert len(store) == 1
    assert report.committed

    write_file(phone, "phone.md", "from phone")
    report = await run_sync(phone, store)
    assert report.status == "success", report.message
    assert (phone.vault / "desktop.md").read_text() == "from desktop"
    assert (phone.vault / "phone.md").read_text() == "from phone"
    assert any("Merged" in merge for merge in report.merges)

    report = await run_sync(desktop, store)
    assert report.status == "success", report.message
    assert (desktop.vault / "phone.md").read_text() == "from phone"
    assert (desktop.vault / "desktop.md").read_text() == "from desktop"


async def test_unicode_and_binary_files_roundtrip(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    desktop = make_config(tmp_path, "desktop")
    phone = make_config(tmp_path, "phone")

    write_file(desktop, "یادداشت‌ها/سلام.md", "سلام دنیا\n🚀\n")
    binary = bytes(range(256)) * 8
    write_file(desktop, "assets/image.bin", binary)
    report = await run_sync(desktop, store)
    assert report.status == "success"

    report = await run_sync(phone, store)
    assert report.status == "success"
    assert (phone.vault / "یادداشت‌ها" / "سلام.md").read_text(encoding="utf-8") == "سلام دنیا\n🚀\n"
    assert (phone.vault / "assets" / "image.bin").read_bytes() == binary


async def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "uncommitted")
    before = Git(config.vault).status()
    report = await run_sync(config, store, dry_run=True)
    assert report.status == "dry-run"
    assert store == {}
    assert report.committed == ""
    after = Git(config.vault).status()
    assert before.changes == after.changes
    assert not Git(config.vault).has_commits()


async def test_dry_run_does_not_switch_branches(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "committed")
    git = Git(config.vault)
    assert git.commit_all("committed")
    git.run("checkout", "-b", "other", check=True)

    report = await run_sync(config, store, dry_run=True)
    assert report.status == "failed"
    assert "does not match the configured branch" in report.message
    assert Git(config.vault).current_branch() == "other"
    assert store == {}


async def test_conflict_stops_before_publish(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    desktop = make_config(tmp_path, "desktop")
    phone = make_config(tmp_path, "phone")

    write_file(desktop, "note.md", "base")
    assert (await run_sync(desktop, store)).status == "success"
    assert (await run_sync(phone, store)).status == "success"
    uploads_before = len(store)

    write_file(desktop, "note.md", "desktop change")
    assert (await run_sync(desktop, store)).status == "success"
    uploads_after_desktop = len(store)

    write_file(phone, "note.md", "phone change")
    report = await run_sync(phone, store)
    assert report.status == "conflict"
    assert report.exit_code == 3
    assert report.conflicts == ["note.md"]
    assert "Nothing was uploaded" in report.message
    assert len(store) == uploads_after_desktop
    assert uploads_before < uploads_after_desktop

    git = Git(phone.vault)
    assert git.merge_in_progress()
    git.resolve_conflict("note.md", "remote")
    assert git.conflicts() == []
    git.finish_merge()
    assert (phone.vault / "note.md").read_text() == "desktop change"

    report = await run_sync(phone, store)
    assert report.status == "success", report.message
    assert len(store) > uploads_after_desktop

    report = await run_sync(desktop, store)
    assert report.status == "success"
    assert (desktop.vault / "note.md").read_text() == "desktop change"


async def test_lock_prevents_concurrent_sync(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "x")
    lock = SyncLock(config)
    lock.acquire()
    try:
        report = await run_sync(config, store)
        assert report.status == "failed"
        assert "already running" in report.message
        assert store == {}
    finally:
        lock.release()
    report = await run_sync(config, store)
    assert report.status == "success"


async def test_auto_commit_off_refuses_dirty_tree(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop", auto_commit=False)
    write_file(config, "note.md", "dirty")
    report = await run_sync(config, store)
    assert report.status == "failed"
    assert "auto_commit is off" in report.message
    assert store == {}
    assert Git(config.vault).status().dirty


async def test_no_sources_still_commits_locally(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    config = make_config(tmp_path, "desktop")
    config.data["sources"] = []
    config.save()
    write_file(config, "note.md", "local")
    report = await run_sync(config, store)
    assert report.status == "success"
    assert report.committed
    assert store == {}
    assert Git(config.vault).status().clean


async def test_list_failure_keeps_local_commit(tmp_path: Path) -> None:
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "local")
    provider = MemoryProvider(config.data["sources"][0], config)
    provider.fail_list = True
    report = await run_sync(config, store={}, provider=provider)
    assert report.status in {"local-only", "partial"}
    assert report.committed
    assert any(not item.ok for item in report.fetched)
    assert Git(config.vault).status().clean


async def test_upload_failure_is_reported_without_aborting(tmp_path: Path) -> None:
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "local")
    provider = MemoryProvider(config.data["sources"][0], config)
    provider.fail_upload = True
    report = await run_sync(config, store={}, provider=provider)
    assert report.status in {"partial", "local-only"}
    assert any(not item.ok for item in report.published)
    assert report.committed


async def test_archive_creation_failure_is_reported(tmp_path: Path) -> None:
    config = make_config(tmp_path, "desktop")
    config.set("encryption.enabled", False)
    config.save()
    write_file(config, "note.md", "local")
    report = await run_sync(config, {})
    assert report.status in {"partial", "local-only"}
    assert report.committed
    assert any("archive" in item.message.lower() for item in report.published)


async def test_missing_repository_id_fails_cleanly(tmp_path: Path) -> None:
    config = make_config(tmp_path, "desktop")
    config.data["repository_id"] = ""
    config.save()
    report = await run_sync(config, {})
    assert report.status == "failed"
    assert "repository_id" in report.message


async def test_native_git_mode_roundtrip(tmp_path: Path, bare_remote: Path) -> None:
    desktop = make_native_config(tmp_path, "desktop", bare_remote)
    phone = make_native_config(tmp_path, "phone", bare_remote)
    write_file(desktop, "desktop.md", "desktop")
    report = await run_sync(desktop, {}, use_memory=False)
    assert report.status == "success", report.message
    remote_head = (
        Git(tmp_path)
        .run("--git-dir", str(bare_remote), "rev-parse", "refs/heads/main")
        .stdout.strip()
    )
    assert remote_head == Git(desktop.vault).head()

    report = await run_sync(phone, {}, use_memory=False)
    assert report.status == "success", report.message
    assert (phone.vault / "desktop.md").read_text() == "desktop"

    write_file(phone, "phone.md", "phone")
    report = await run_sync(phone, {}, use_memory=False)
    assert report.status == "success", report.message

    report = await run_sync(desktop, {}, use_memory=False)
    assert report.status == "success", report.message
    assert (desktop.vault / "phone.md").read_text() == "phone"


async def test_native_git_requires_plaintext_authorization(
    tmp_path: Path, bare_remote: Path
) -> None:
    desktop = make_native_config(tmp_path, "desktop", bare_remote, allow_plaintext=False)
    write_file(desktop, "note.md", "plaintext")
    report = await run_sync(desktop, {}, use_memory=False)
    assert report.status in {"partial", "local-only"}
    assert any("allow_plaintext" in item.message for item in report.published)
    remote_head = Git(tmp_path).run(
        "--git-dir", str(bare_remote), "rev-parse", "--verify", "refs/heads/main"
    )
    assert remote_head.returncode != 0


async def test_encrypted_git_storage_roundtrip(tmp_path: Path, bare_remote: Path) -> None:
    desktop = make_encrypted_git_config(tmp_path, "desktop", bare_remote)
    phone = make_encrypted_git_config(tmp_path, "phone", bare_remote)
    write_file(desktop, "desktop.md", "desktop")
    report = await run_sync(desktop, {}, use_memory=False)
    assert report.status == "success", report.message
    storage_head = Git(tmp_path).run("--git-dir", str(bare_remote), "rev-parse", "refs/heads/main")
    assert storage_head.returncode == 0

    report = await run_sync(phone, {}, use_memory=False)
    assert report.status == "success", report.message
    assert (phone.vault / "desktop.md").read_text() == "desktop"

    write_file(phone, "phone.md", "phone")
    report = await run_sync(phone, {}, use_memory=False)
    assert report.status == "success", report.message

    report = await run_sync(desktop, {}, use_memory=False)
    assert report.status == "success", report.message
    assert (desktop.vault / "phone.md").read_text() == "phone"


async def test_mass_deletion_blocks_auto_commit(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    desktop = make_config(tmp_path, "desktop")
    names = ("a.md", "b.md", "c.md", "d.md")
    for name in names:
        write_file(desktop, name, name)
    report = await run_sync(desktop, store)
    assert report.status == "success", report.message
    uploads_before = len(store)
    head_before = Git(desktop.vault).head()

    # Simulate an unmounted phone or a wrong vault path: every tracked file
    # disappears at once.
    for name in names:
        (desktop.vault / name).unlink()

    report = await run_sync(desktop, store)
    assert report.status == "failed"
    assert "Refusing to commit" in report.message
    assert "4 of 4" in report.message
    assert len(store) == uploads_before
    assert Git(desktop.vault).head() == head_before

    # An explicit override still allows an intentional mass deletion.
    report = await run_sync(desktop, store, allow_mass_deletion=True)
    assert report.status == "success", report.message
    assert len(store) > uploads_before


async def test_mass_deletion_merge_is_blocked(tmp_path: Path) -> None:
    store: dict[str, bytes] = {}
    desktop = make_config(tmp_path, "desktop")
    phone = make_config(tmp_path, "phone")
    names = ("a.md", "b.md", "c.md", "d.md")
    for name in names:
        write_file(desktop, name, name)
    assert (await run_sync(desktop, store)).status == "success"
    assert (await run_sync(phone, store)).status == "success"

    # The phone loses its vault and publishes the deletion with the explicit
    # override, which is exactly the situation that must not silently reach
    # another device.
    for name in names:
        (phone.vault / name).unlink()
    report = await run_sync(phone, store, allow_mass_deletion=True)
    assert report.status == "success", report.message

    uploads_before = len(store)
    head_before = Git(desktop.vault).head()
    report = await run_sync(desktop, store)
    assert report.status in {"success", "partial"}
    assert any("Refusing to merge" in warning for warning in report.warnings)
    for name in names:
        assert (desktop.vault / name).exists()
    assert Git(desktop.vault).head() == head_before
    # The dangerous merge is skipped, but the safe local history is published
    # so the other device can recover from it.
    assert len(store) > uploads_before


async def test_mass_deletion_blocks_with_separate_git_dir(tmp_path: Path) -> None:
    from vaultsync.config import Config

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
    head_before = Git(vault, git_dir).head()

    for name in names:
        (vault / name).unlink()
    report = await run_sync(config, store)
    assert report.status == "failed"
    assert "Refusing to commit" in report.message
    assert Git(vault, git_dir).head() == head_before
    assert not (vault / ".git").exists()
