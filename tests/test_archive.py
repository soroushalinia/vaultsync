"""Encrypted archive format, manifest and integrity tests."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
import pyzipper
from vaultsync.archive import (
    ARCHIVE_SUFFIX,
    BUNDLE_NAME,
    MANIFEST_NAME,
    ArchiveError,
    ArchiveIdentityError,
    ArchiveIntegrityError,
    ArchivePasswordError,
    Manifest,
    _is_aes_entry,
    archive_filename,
    build_manifest,
    caption_for,
    create_archive,
    get_archive_password,
    open_archive,
    parse_archive_filename,
    parse_caption,
)
from vaultsync.config import Config
from vaultsync.git import Git
from vaultsync.util import parse_iso

PASSWORD = "correct horse battery staple"
REPO_ID = "11111111-2222-3333-4444-555555555555"


def _commit(config: Config, name: str = "note.md", text: str = "hello") -> str:
    path = config.vault / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    commit = Git(config.vault, config.git_dir).commit_all("initial")
    assert commit
    return commit


def _entries(path: Path, password: str = PASSWORD) -> dict[str, bytes]:
    with pyzipper.AESZipFile(path) as archive:
        archive.setpassword(password.encode("utf-8"))
        return {name: archive.read(name) for name in archive.namelist()}


def _write_archive(path: Path, entries: dict[str, bytes], password: str = PASSWORD) -> None:
    with pyzipper.AESZipFile(
        path, "w", compression=zipfile.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
    ) as archive:
        archive.setpassword(password.encode("utf-8"))
        for name, data in entries.items():
            archive.writestr(name, data)


def test_archive_roundtrip(config: Config) -> None:
    head = _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    assert created.path.exists()
    assert created.path.suffix == ARCHIVE_SUFFIX
    assert created.size == created.path.stat().st_size
    assert created.manifest.commit == head
    assert created.manifest.repository_id == REPO_ID
    assert created.manifest.device_id == "desktop"
    assert created.manifest.branch == "main"
    assert parse_iso(created.manifest.created_at)

    with pyzipper.AESZipFile(created.path) as archive:
        assert sorted(archive.namelist()) == sorted([BUNDLE_NAME, MANIFEST_NAME])
        infos = {info.filename: info for info in archive.infolist()}
        assert all(_is_aes_entry(info) for info in infos.values())
        assert all(info.flag_bits & 0x1 for info in infos.values())
        for info in infos.values():
            assert b"\x01\x99" in info.extra  # WinZip AES extra header 0x9901

    with open_archive(
        created.path,
        PASSWORD,
        repository_id=REPO_ID,
        branch="main",
        git=Git(config.vault, config.git_dir),
    ) as opened:
        assert opened.manifest == created.manifest
        assert opened.bundle_path.exists()
        assert opened.archive_path == created.path


def test_archive_does_not_leak_note_names_or_content(config: Config) -> None:
    _commit(config, "ultra-secret-note-name.md", "top secret phrase")
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    raw = created.path.read_bytes()
    assert b"ultra-secret-note-name" not in raw
    assert b"top secret phrase" not in raw
    assert b"ultra-secret-note-name" not in created.path.name.encode()
    manifest = json.loads(_entries(created.path)[MANIFEST_NAME])
    assert "ultra-secret-note-name" not in json.dumps(manifest)
    assert manifest["commit"] == created.manifest.commit


def test_wrong_password_is_rejected(config: Config) -> None:
    _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    with (
        pytest.raises(ArchivePasswordError),
        open_archive(
            created.path,
            "wrong password",
            repository_id=REPO_ID,
            branch="main",
            git=Git(config.vault, config.git_dir),
        ),
    ):
        pass


def test_identity_and_branch_mismatch_are_rejected(config: Config) -> None:
    _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    with (
        pytest.raises(ArchiveIdentityError),
        open_archive(
            created.path,
            PASSWORD,
            repository_id="99999999-2222-3333-4444-555555555555",
            branch="main",
            git=Git(config.vault, config.git_dir),
        ),
    ):
        pass
    with (
        pytest.raises(ArchiveIdentityError),
        open_archive(
            created.path,
            PASSWORD,
            repository_id=REPO_ID,
            branch="other",
            git=Git(config.vault, config.git_dir),
        ),
    ):
        pass


def test_plain_zip_is_rejected(config: Config) -> None:
    _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    entries = _entries(created.path)
    plain = config.path.parent / "plain.zip"
    with zipfile.ZipFile(plain, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    with (
        pytest.raises(ArchiveIntegrityError),
        open_archive(
            plain,
            PASSWORD,
            repository_id=REPO_ID,
            branch="main",
            git=Git(config.vault, config.git_dir),
        ),
    ):
        pass


def test_extra_entries_are_rejected(config: Config) -> None:
    _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    entries = _entries(created.path)
    entries["extra.txt"] = b"extra"
    tampered = config.path.parent / "extra.zip"
    _write_archive(tampered, entries)
    with (
        pytest.raises(ArchiveIntegrityError),
        open_archive(
            tampered,
            PASSWORD,
            repository_id=REPO_ID,
            branch="main",
            git=Git(config.vault, config.git_dir),
        ),
    ):
        pass


def test_manifest_hash_tampering_is_rejected(config: Config) -> None:
    _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    entries = _entries(created.path)
    manifest = json.loads(entries[MANIFEST_NAME])
    manifest["bundle_sha256"] = "0" * 64
    entries[MANIFEST_NAME] = json.dumps(manifest).encode("utf-8")
    tampered = config.path.parent / "tampered.zip"
    _write_archive(tampered, entries)
    with (
        pytest.raises(ArchiveIntegrityError),
        open_archive(
            tampered,
            PASSWORD,
            repository_id=REPO_ID,
            branch="main",
            git=Git(config.vault, config.git_dir),
        ),
    ):
        pass


def test_create_archive_requires_encryption_and_password(config: Config) -> None:
    _commit(config)
    git = Git(config.vault, config.git_dir)
    with pytest.raises(ArchivePasswordError):
        create_archive(git, config, "")
    config.set("encryption.enabled", False)
    with pytest.raises(ArchiveError):
        create_archive(git, config, PASSWORD)
    config.set("encryption.enabled", True)
    config.set("encryption.format", "zipcrypto")
    with pytest.raises(ArchiveError):
        create_archive(git, config, PASSWORD)


def test_build_manifest_requires_a_commit(config: Config) -> None:
    with pytest.raises(ArchiveError):
        build_manifest(Git(config.vault, config.git_dir), config)


def test_archive_filename_and_parsing(config: Config) -> None:
    _commit(config)
    created = create_archive(Git(config.vault, config.git_dir), config, PASSWORD)
    parsed = parse_archive_filename(created.path.name)
    assert parsed is not None
    assert parsed["repo"] == "111111"
    assert parsed["device"] == "desktop"
    assert parsed["commit"] == created.manifest.commit[:7]
    assert archive_filename(created.manifest) == created.path.name

    old = "vaultsync-111111-desktop-20261204.zip"
    parsed_old = parse_archive_filename(old)
    assert parsed_old is not None
    assert parsed_old["date"] == "20261204"
    assert parse_archive_filename("random.zip") is None
    assert parse_archive_filename("vaultsync-zzzz-desktop-20261204T000000Z-abcdef0.zip") is None


def test_caption_roundtrip_and_filtering(config: Config) -> None:
    _commit(config)
    manifest = build_manifest(Git(config.vault, config.git_dir), config)
    manifest = Manifest(
        format_version=manifest.format_version,
        repository_id=manifest.repository_id,
        device_id=manifest.device_id,
        branch=manifest.branch,
        commit=manifest.commit,
        created_at=manifest.created_at,
        bundle_sha256="a" * 64,
    )
    caption = caption_for(manifest)
    parsed = parse_caption(caption, REPO_ID)
    assert parsed == {"repo": "111111", "device": "desktop", "format": "1"}
    assert parse_caption(caption, "99999999-2222-3333-4444-555555555555") is None
    assert parse_caption("ordinary message", REPO_ID) is None
    assert parse_caption("#vaultsync\nrepo=111111\ndevice=../evil\nformat=1", REPO_ID) is None
    assert parse_caption("#vaultsync\nrepo=111111\ndevice=phone\nformat=2", REPO_ID) is None


def test_manifest_validation() -> None:
    valid = {
        "format_version": 1,
        "repository_id": REPO_ID,
        "device_id": "desktop",
        "branch": "main",
        "commit": "a" * 40,
        "created_at": "2026-12-04T00:00:00Z",
        "bundle_sha256": "b" * 64,
    }
    assert Manifest.from_dict(valid).commit == "a" * 40
    for key in list(valid):
        broken = dict(valid)
        broken.pop(key)
        with pytest.raises(ArchiveIntegrityError):
            Manifest.from_dict(broken)
    with pytest.raises(ArchiveIntegrityError):
        Manifest.from_dict([])
    for key, value in (
        ("format_version", 2),
        ("repository_id", ""),
        ("device_id", "../bad"),
        ("branch", "bad branch"),
        ("commit", "xyz"),
        ("bundle_sha256", "xyz"),
        ("created_at", "not a date"),
    ):
        broken = dict(valid)
        broken[key] = value
        with pytest.raises(ArchiveIntegrityError):
            Manifest.from_dict(broken)


def test_get_archive_password(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_archive_password(config, prompt=False) == PASSWORD
    config.set("encryption.password", "")
    config.set("encryption.remember_password", False)
    with pytest.raises(ArchivePasswordError):
        get_archive_password(config, prompt=False)

    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSWORD)
    assert get_archive_password(config, prompt=True, save=False) == PASSWORD

    values = iter([PASSWORD, "different"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(values))
    with pytest.raises(ArchivePasswordError):
        get_archive_password(config, confirm=True, prompt=True, save=False)

    values = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(values))
    config.set("encryption.remember_password", True)
    assert get_archive_password(config, confirm=True, prompt=True, save=True) == PASSWORD
    assert config.get("encryption.password") == PASSWORD
