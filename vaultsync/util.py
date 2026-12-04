"""Small shared helpers used across VaultSync.

Nothing in this module imports a provider dependency, so it stays safe to use
from the configuration layer, the archive layer and the CLI.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def utcnow() -> datetime:
    """Return an aware UTC timestamp."""
    return datetime.now(UTC)


def utcnow_iso() -> str:
    """Return an ISO-8601 UTC timestamp with microsecond precision."""
    return utcnow().isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, tolerating a trailing ``Z``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("empty timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def is_android() -> bool:
    """Best-effort Android detection (Termux or a regular Android Python)."""
    if os.environ.get("TERMUX_VERSION") or os.environ.get("PREFIX", "").startswith(
        "/data/data/com.termux"
    ):
        return True
    if sys.platform.startswith("linux"):
        try:
            uname = os.uname()
        except AttributeError:  # pragma: no cover - Windows
            return False
        return "android" in uname.release.lower()
    return False


def is_termux() -> bool:
    """Whether VaultSync is running inside Termux."""
    return bool(os.environ.get("TERMUX_VERSION")) or os.environ.get("PREFIX", "").startswith(
        "/data/data/com.termux"
    )


def detect_device_id() -> str:
    """A stable, privacy-preserving default device identifier."""
    if is_android():
        return "mobile"
    if sys.platform == "win32":
        return "desktop"
    hostname = os.environ.get("HOSTNAME") or os.environ.get("COMPUTERNAME") or ""
    if not hostname:
        try:
            hostname = os.uname().nodename
        except AttributeError:  # pragma: no cover - Windows fallback
            hostname = ""
    slug = slugify(hostname, fallback="desktop", max_length=24)
    return slug or "desktop"


def slugify(value: str, fallback: str = "item", max_length: int = 60) -> str:
    """Turn arbitrary text into a filesystem/ref friendly slug.

    Persian and other non-ASCII characters are replaced rather than dropped so
    that source names can be localised without producing empty identifiers.
    """
    text = _SAFE_NAME.sub("-", str(value or "").strip()).strip("-._")
    text = re.sub(r"-{2,}", "-", text)
    if not text:
        text = fallback
    return text[:max_length].strip("-._") or fallback


def safe_filename_part(value: str, fallback: str = "device", max_length: int = 32) -> str:
    """A strict filename component for archive names."""
    return slugify(value, fallback=fallback, max_length=max_length).lower()


def mask_phone(phone: str) -> str:
    """Mask the middle of a phone number for display."""
    if not phone:
        return "(not set)"
    digits = re.sub(r"[^\d+]", "", phone)
    if len(digits) <= 6:
        return "*" * len(digits)
    return f"{digits[:4]}{'*' * max(3, len(digits) - 7)}{digits[-3:]}"


def mask_secret(value: str, visible: int = 4) -> str:
    """Show only the last few characters of a secret."""
    if not value:
        return "(not set)"
    if len(value) <= visible:
        return "*" * len(value)
    return "*" * (len(value) - visible) + value[-visible:]


def sha256_file(path: str | os.PathLike[str], chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ensure_private_dir(path: str | os.PathLike[str]) -> Path:
    """Create a directory and make it owner-only where the OS supports it."""
    directory = Path(path).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, stat.S_IRWXU)
    except OSError:  # pragma: no cover - Windows and unusual filesystems
        pass
    return directory


def atomic_write_text(path: str | os.PathLike[str], text: str, mode: int = 0o600) -> None:
    """Write a file atomically and restrict its permissions."""
    target = Path(path)
    ensure_private_dir(target.parent)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, mode)
        except OSError:  # pragma: no cover
            pass
        os.replace(temp, target)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass


def atomic_write_json(path: str | os.PathLike[str], data: Any, mode: int = 0o600) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=mode)


def secure_delete(path: str | os.PathLike[str]) -> None:
    """Overwrite a file with zeros (best effort) and unlink it.

    This is not a guarantee on journaling or flash filesystems, but it keeps
    plaintext Git bundles from lingering in ordinary temporary storage.
    """
    target = Path(path)
    if not target.exists():
        return
    try:
        if target.is_file() and not target.is_symlink():
            size = target.stat().st_size
            with open(target, "r+b", buffering=0) as handle:
                remaining = size
                zero = b"\0" * min(1024 * 1024, max(size, 1))
                while remaining > 0:
                    handle.write(zero[:remaining])
                    remaining -= len(zero)
                handle.flush()
                os.fsync(handle.fileno())
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            return
    except OSError:
        pass
    try:
        target.unlink(missing_ok=True)
    except OSError:  # pragma: no cover
        pass


def remove_tree(path: str | os.PathLike[str], secure: bool = True) -> None:
    """Remove a temporary tree, shredding regular files first."""
    root = Path(path)
    if not root.exists():
        return
    if secure:
        for child in sorted(root.rglob("*"), reverse=True):
            if child.is_file() and not child.is_symlink():
                secure_delete(child)
    shutil.rmtree(root, ignore_errors=True)


def human_size(num: int | float | None) -> str:
    if num is None:
        return "?"
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"  # pragma: no cover


def redact(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Remove known secrets and obvious token shapes from diagnostic output."""
    result = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4:
            result = result.replace(secret, "***REDACTED***")
    patterns = [
        (r"(?i)(api[_-]?hash\s*[=:]\s*)\S+", r"\1***"),
        (r"(?i)(api[_-]?id\s*[=:]\s*)\d+", r"\1***"),
        (r"(?i)(password\s*[=:]\s*)\S+", r"\1***"),
        (r"(?i)(token\s*[=:]\s*)\S+", r"\1***"),
        (r"(?i)(secret[_-]?access[_-]?key\s*[=:]\s*)\S+", r"\1***"),
        (r"(?i)(access[_-]?key[_-]?id\s*[=:]\s*)\S+", r"\1***"),
        (r"gh[opsu]_[A-Za-z0-9_]{20,}", "***GITHUB_TOKEN***"),
        (r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "***TELEGRAM_TOKEN***"),
    ]
    for pattern, replacement in patterns:
        result = re.sub(pattern, replacement, result)
    return result


def split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def looks_like_date(value: str) -> bool:
    return bool(_DATE_ONLY.match(value))


def chunked(iterable: list[Any], size: int) -> list[list[Any]]:
    return [iterable[index : index + size] for index in range(0, len(iterable), size)]
