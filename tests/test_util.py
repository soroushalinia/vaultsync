"""Tests for shared helpers."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from vaultsync.util import (
    atomic_write_json,
    atomic_write_text,
    chunked,
    human_size,
    looks_like_date,
    mask_phone,
    mask_secret,
    parse_iso,
    redact,
    remove_tree,
    safe_filename_part,
    secure_delete,
    sha256_bytes,
    sha256_file,
    slugify,
    split_csv,
    utcnow_iso,
)


def test_slugify_handles_unicode_and_punctuation() -> None:
    assert slugify("  My Vault / Notes  ") == "My-Vault-Notes"
    assert slugify("یادداشت‌های من") == "item"
    assert slugify("a///b") == "a-b"
    assert slugify("", fallback="fallback") == "fallback"
    assert slugify("x" * 100, max_length=10) == "x" * 10


def test_safe_filename_part_lowercases_and_limits() -> None:
    assert safe_filename_part("My Phone!") == "my-phone"
    assert safe_filename_part("", fallback="device") == "device"
    assert len(safe_filename_part("a" * 80, max_length=12)) == 12


def test_mask_phone_and_secret() -> None:
    assert mask_phone("") == "(not set)"
    assert mask_phone("+989121234567").startswith("+989")
    assert "*" in mask_phone("+989121234567")
    assert mask_secret("supersecret", visible=3).endswith("ret")
    assert mask_secret("abc", visible=4) == "***"


def test_redact_known_secrets_and_patterns() -> None:
    text = (
        "password=hunter2 api_hash=deadbeef token=abc "
        "ghp_abcdefghijklmnopqrstuvwxyz123456 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    )
    cleaned = redact(text, ["hunter2"])
    assert "hunter2" not in cleaned
    assert "deadbeef" not in cleaned
    assert "ghp_" not in cleaned
    assert "123456:" not in cleaned
    assert "***" in cleaned


def test_parse_iso_tolerates_z_and_naive_values() -> None:
    parsed = parse_iso("2026-01-02T03:04:05Z")
    assert parsed.year == 2026 and parsed.tzinfo is not None
    assert parse_iso("2026-01-02T03:04:05").tzinfo is not None
    with pytest.raises(ValueError):
        parse_iso("")


def test_utcnow_iso_is_parseable() -> None:
    value = utcnow_iso()
    assert value.endswith("Z")
    assert parse_iso(value).tzinfo is not None


def test_human_size() -> None:
    assert human_size(0) == "0 B"
    assert human_size(1024) == "1.0 KiB"
    assert human_size(1024 * 1024) == "1.0 MiB"
    assert human_size(None) == "?"


def test_hash_helpers(tmp_path: Path) -> None:
    data = b"hello vaultsync"
    path = tmp_path / "data.bin"
    path.write_bytes(data)
    assert sha256_bytes(data) == sha256_file(path)


def test_atomic_write_sets_permissions(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "config.json"
    atomic_write_text(target, "hello")
    assert target.read_text() == "hello"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    atomic_write_json(target, {"a": 1})
    assert '"a": 1' in target.read_text()


def test_secure_delete_removes_file_and_tree(tmp_path: Path) -> None:
    file = tmp_path / "secret.txt"
    file.write_text("secret")
    secure_delete(file)
    assert not file.exists()

    tree = tmp_path / "tree"
    (tree / "nested").mkdir(parents=True)
    (tree / "nested" / "secret").write_text("secret")
    remove_tree(tree)
    assert not tree.exists()


def test_split_csv_and_dates() -> None:
    assert split_csv("a, b,,c ") == ["a", "b", "c"]
    assert looks_like_date("2026-12-04")
    assert not looks_like_date("2026-12-04T00:00:00Z")


def test_chunked() -> None:
    assert chunked([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    assert chunked([], 2) == []
