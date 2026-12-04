"""Portable encrypted archive format built on Git bundles.

An archive is a real AES-256 ZIP containing exactly two entries:

    repository.bundle   complete Git bundle of the synchronization branch
    manifest.json       format version, repository identity and bundle hash

Only generic entry names are used.  Personal note names, paths and commit
messages never appear in the outer archive name or in provider captions.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyzipper

from .config import Config
from .git import Git
from .util import (
    ensure_private_dir,
    human_size,
    parse_iso,
    remove_tree,
    safe_filename_part,
    secure_delete,
    sha256_file,
    utcnow_iso,
)

FORMAT_VERSION = 1
BUNDLE_NAME = "repository.bundle"
MANIFEST_NAME = "manifest.json"
ARCHIVE_SUFFIX = ".zip"
CAPTION_HEADER = "#vaultsync"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_BUNDLE_BYTES = 8 * 1024 * 1024 * 1024  # generous, providers enforce their own limits

_FILENAME_RE = re.compile(
    r"^vaultsync-(?P<repo>[0-9a-fA-F]{6,36})-(?P<device>[A-Za-z0-9._-]{1,64})-"
    r"(?P<stamp>\d{8}T\d{6,20}Z)-(?P<commit>[0-9a-fA-F]{7,40})(?:-(?P<counter>\d+))?\.zip$"
)
_OLD_FILENAME_RE = re.compile(
    r"^vaultsync-(?P<repo>[0-9a-fA-F]{6,36})-(?P<device>[A-Za-z0-9._-]{1,64})-"
    r"(?P<date>\d{8})\.zip$"
)
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_DEVICE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class ArchiveError(RuntimeError):
    """Base class for archive failures."""


class ArchivePasswordError(ArchiveError):
    """The password is missing or wrong."""


class ArchiveIntegrityError(ArchiveError):
    """The archive is malformed, truncated or has been tampered with."""


class ArchiveIdentityError(ArchiveError):
    """The archive belongs to a different vault repository or branch."""


@dataclass(frozen=True)
class Manifest:
    format_version: int
    repository_id: str
    device_id: str
    branch: str
    commit: str
    created_at: str
    bundle_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "repository_id": self.repository_id,
            "device_id": self.device_id,
            "branch": self.branch,
            "commit": self.commit,
            "created_at": self.created_at,
            "bundle_sha256": self.bundle_sha256,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Manifest:
        if not isinstance(raw, dict):
            raise ArchiveIntegrityError("manifest.json is not a JSON object")
        required = {
            "format_version",
            "repository_id",
            "device_id",
            "branch",
            "commit",
            "created_at",
            "bundle_sha256",
        }
        missing = required - set(raw)
        if missing:
            raise ArchiveIntegrityError(
                f"manifest.json is missing fields: {', '.join(sorted(missing))}"
            )
        try:
            manifest = cls(
                format_version=int(raw["format_version"]),
                repository_id=str(raw["repository_id"]).strip(),
                device_id=str(raw["device_id"]).strip(),
                branch=str(raw["branch"]).strip(),
                commit=str(raw["commit"]).strip().lower(),
                created_at=str(raw["created_at"]).strip(),
                bundle_sha256=str(raw["bundle_sha256"]).strip().lower(),
            )
        except (TypeError, ValueError) as exc:
            raise ArchiveIntegrityError(f"Invalid manifest value: {exc}") from exc
        manifest.validate()
        return manifest

    def validate(self) -> None:
        if self.format_version != FORMAT_VERSION:
            raise ArchiveIntegrityError(
                f"Unsupported archive format version: {self.format_version} (expected {FORMAT_VERSION})"
            )
        if not self.repository_id or len(self.repository_id) > 64:
            raise ArchiveIntegrityError("Invalid repository id in manifest")
        if not _DEVICE_RE.match(self.device_id):
            raise ArchiveIntegrityError("Invalid device id in manifest")
        if not self.branch or any(char.isspace() for char in self.branch):
            raise ArchiveIntegrityError("Invalid branch in manifest")
        if not _COMMIT_RE.match(self.commit):
            raise ArchiveIntegrityError("Invalid commit hash in manifest")
        if not _SHA_RE.match(self.bundle_sha256):
            raise ArchiveIntegrityError("Invalid bundle hash in manifest")
        try:
            parse_iso(self.created_at)
        except ValueError as exc:
            raise ArchiveIntegrityError(f"Invalid created_at timestamp: {self.created_at}") from exc

    def check_identity(self, repository_id: str, branch: str) -> None:
        if not repository_id:
            raise ArchiveIdentityError("Local repository id is not configured")
        if self.repository_id != repository_id:
            raise ArchiveIdentityError(
                "Archive belongs to a different vault repository "
                f"({self.repository_id[:8]}… != {repository_id[:8]}…)"
            )
        if self.branch != branch:
            raise ArchiveIdentityError(
                f"Archive branch {self.branch!r} does not match local branch {branch!r}"
            )


@dataclass
class CreatedArchive:
    path: Path
    manifest: Manifest
    size: int
    sha256: str


@dataclass
class OpenedArchive:
    manifest: Manifest
    bundle_path: Path
    archive_path: Path


@contextmanager
def secure_tempdir(config: Config, prefix: str = "vs-") -> Iterator[Path]:
    """A private temporary directory that is shredded on exit."""
    ensure_private_dir(config.tmp_dir)
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=config.tmp_dir))
    try:
        os.chmod(directory, 0o700)
    except OSError:  # pragma: no cover
        pass
    try:
        yield directory
    finally:
        remove_tree(directory, secure=True)


def archive_filename(manifest: Manifest) -> str:
    created = parse_iso(manifest.created_at)
    stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
    repo = manifest.repository_id.replace("-", "")[:6].lower() or "unknown"
    device = safe_filename_part(manifest.device_id, fallback="device")
    return f"vaultsync-{repo}-{device}-{stamp}-{manifest.commit[:7]}{ARCHIVE_SUFFIX}"


def parse_archive_filename(filename: str) -> dict[str, str] | None:
    """Extract only opaque metadata from an archive filename."""
    name = Path(filename).name
    match = _FILENAME_RE.match(name)
    if match:
        return match.groupdict()
    match = _OLD_FILENAME_RE.match(name)
    if match:
        return match.groupdict()
    return None


def caption_for(manifest: Manifest) -> str:
    repo = manifest.repository_id.replace("-", "")[:6].lower()
    return (
        f"{CAPTION_HEADER}\n"
        f"repo={repo}\n"
        f"device={manifest.device_id}\n"
        f"format={manifest.format_version}"
    )


def parse_caption(caption: str, repository_id: str) -> dict[str, str] | None:
    """Parse a VaultSync caption and filter by repository.

    Returns ``None`` for unrelated messages.  The caller still verifies the
    encrypted manifest before trusting anything in the caption.
    """
    if not caption or CAPTION_HEADER not in caption:
        return None
    values: dict[str, str] = {}
    for line in caption.splitlines():
        line = line.strip()
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip().lower()] = value.strip()
    repo = values.get("repo", "").replace("-", "").lower()
    expected = repository_id.replace("-", "").lower()
    if not repo or not expected:
        return None
    if not (repo == expected or expected.startswith(repo) or repo.startswith(expected[:6])):
        return None
    device = values.get("device", "")
    if not _DEVICE_RE.match(device):
        return None
    try:
        version = int(values.get("format", "0"))
    except ValueError:
        return None
    if version != FORMAT_VERSION:
        return None
    return {"repo": repo, "device": device, "format": str(version)}


def build_manifest(git: Git, config: Config) -> Manifest:
    if not config.repository_id:
        raise ArchiveIdentityError("Local repository id is not configured")
    head = git.head()
    if not head:
        raise ArchiveError("The vault has no commits yet")
    branch = git.current_branch() or config.branch
    return Manifest(
        format_version=FORMAT_VERSION,
        repository_id=config.repository_id,
        device_id=config.device_id,
        branch=branch,
        commit=head,
        created_at=utcnow_iso(),
        bundle_sha256="0" * 64,
    )


def _is_aes_entry(info: zipfile.ZipInfo) -> bool:
    """WinZip AES entries carry extra field 0x9901 and the encrypted flag."""
    if not (info.flag_bits & 0x1):
        return False
    extra = info.extra or b""
    index = 0
    while index + 4 <= len(extra):
        header_id = int.from_bytes(extra[index : index + 2], "little")
        size = int.from_bytes(extra[index + 2 : index + 4], "little")
        if header_id == 0x9901:
            return True
        index += 4 + size
    return False


def create_archive(
    git: Git,
    config: Config,
    password: str,
    *,
    output_dir: str | Path | None = None,
) -> CreatedArchive:
    """Create an encrypted archive from the current synchronization branch."""
    if not password:
        raise ArchivePasswordError("An archive password is required")
    if not config.encryption_enabled:
        raise ArchiveError("Archive providers require encryption. Enable encryption in settings.")
    if config.get("encryption.format") != "zip-aes256":
        raise ArchiveError("Only the zip-aes256 archive format is supported")
    manifest_base = build_manifest(git, config)
    destination_dir = Path(output_dir).expanduser() if output_dir else config.archives_dir
    ensure_private_dir(destination_dir)

    with secure_tempdir(config, prefix="vs-build-") as work:
        bundle_path = work / BUNDLE_NAME
        git.create_bundle(bundle_path, manifest_base.branch)
        bundle_hash = sha256_file(bundle_path)
        manifest = Manifest(
            format_version=FORMAT_VERSION,
            repository_id=manifest_base.repository_id,
            device_id=manifest_base.device_id,
            branch=manifest_base.branch,
            commit=manifest_base.commit,
            created_at=manifest_base.created_at,
            bundle_sha256=bundle_hash,
        )
        manifest_bytes = json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False).encode(
            "utf-8"
        )

        filename = archive_filename(manifest)
        target = destination_dir / filename
        counter = 1
        while target.exists():
            target = destination_dir / filename.replace(
                ARCHIVE_SUFFIX, f"-{counter}{ARCHIVE_SUFFIX}"
            )
            counter += 1

        try:
            with pyzipper.AESZipFile(
                target,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                encryption=pyzipper.WZ_AES,
                allowZip64=True,
            ) as archive:
                archive.setpassword(password.encode("utf-8"))
                archive.writestr(MANIFEST_NAME, manifest_bytes)
                archive.write(bundle_path, BUNDLE_NAME)
        except Exception as exc:
            secure_delete(target)
            raise ArchiveError(f"Could not create encrypted archive: {exc}") from exc
        finally:
            # The plaintext bundle must never outlive this function.
            secure_delete(bundle_path)

    size = target.stat().st_size
    return CreatedArchive(path=target, manifest=manifest, size=size, sha256=sha256_file(target))


def _read_limited(handle: Any, limit: int, name: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        block = handle.read(1024 * 1024)
        if not block:
            break
        total += len(block)
        if total > limit:
            raise ArchiveIntegrityError(f"{name} exceeds the allowed size")
        chunks.append(block)
    return b"".join(chunks)


@contextmanager
def open_archive(
    path: str | Path,
    password: str,
    *,
    repository_id: str,
    branch: str,
    git: Git | None = None,
    verify_bundle: bool = True,
) -> Iterator[OpenedArchive]:
    """Authenticate, validate and safely unpack an archive.

    Only the two expected entries are ever read.  No archive path is extracted
    into the filesystem: the bundle is streamed into a private temporary
    directory and removed afterwards.
    """
    archive_path = Path(path)
    if not archive_path.is_file():
        raise ArchiveError(f"Archive not found: {archive_path}")
    if not password:
        raise ArchivePasswordError("An archive password is required")

    with secure_tempdir_for_archive(archive_path) as work:
        bundle_path = work / BUNDLE_NAME
        try:
            with pyzipper.AESZipFile(archive_path) as archive:
                names = archive.namelist()
                if sorted(names) != sorted([BUNDLE_NAME, MANIFEST_NAME]):
                    raise ArchiveIntegrityError(
                        "Archive must contain exactly repository.bundle and manifest.json"
                    )
                if len(set(names)) != len(names):
                    raise ArchiveIntegrityError("Archive contains duplicate entries")
                infos = {info.filename: info for info in archive.infolist()}
                for name, info in infos.items():
                    if name.startswith("/") or ".." in Path(name).parts:
                        raise ArchiveIntegrityError(f"Unsafe archive entry: {name!r}")
                    if not _is_aes_entry(info):
                        raise ArchiveIntegrityError(
                            "Archive is not AES-256 encrypted (legacy ZipCrypto is not accepted)"
                        )
                    if info.file_size > MAX_BUNDLE_BYTES:
                        raise ArchiveIntegrityError(f"Archive entry is too large: {name}")
                manifest_info = infos[MANIFEST_NAME]
                if manifest_info.file_size > MAX_MANIFEST_BYTES:
                    raise ArchiveIntegrityError("manifest.json is too large")

                archive.setpassword(password.encode("utf-8"))
                try:
                    with archive.open(MANIFEST_NAME) as handle:
                        manifest_bytes = _read_limited(handle, MAX_MANIFEST_BYTES, "manifest.json")
                except RuntimeError as exc:
                    raise ArchivePasswordError("Incorrect archive password") from exc
                except (zipfile.BadZipFile, EOFError) as exc:
                    raise ArchiveIntegrityError(f"Corrupt archive: {exc}") from exc

                try:
                    raw_manifest = json.loads(manifest_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ArchiveIntegrityError("manifest.json is not valid UTF-8 JSON") from exc
                manifest = Manifest.from_dict(raw_manifest)
                manifest.check_identity(repository_id, branch)

                digest = hashlib.sha256()
                total = 0
                try:
                    with archive.open(BUNDLE_NAME) as source, open(bundle_path, "wb") as target:
                        while True:
                            block = source.read(1024 * 1024)
                            if not block:
                                break
                            total += len(block)
                            if total > MAX_BUNDLE_BYTES:
                                raise ArchiveIntegrityError("repository.bundle is too large")
                            digest.update(block)
                            target.write(block)
                        target.flush()
                        os.fsync(target.fileno())
                except RuntimeError as exc:
                    raise ArchivePasswordError("Incorrect archive password") from exc
                except (zipfile.BadZipFile, EOFError) as exc:
                    raise ArchiveIntegrityError(f"Corrupt archive: {exc}") from exc

                if digest.hexdigest() != manifest.bundle_sha256:
                    raise ArchiveIntegrityError("Bundle SHA-256 does not match the manifest")

                if verify_bundle:
                    verifier = git or Git(Path.cwd())
                    verifier.verify_bundle(bundle_path)
                    heads = verifier.bundle_heads(bundle_path)
                    expected_ref = f"refs/heads/{manifest.branch}"
                    head_sha = heads.get(expected_ref)
                    if not head_sha:
                        raise ArchiveIntegrityError(
                            f"Bundle does not contain branch {manifest.branch!r}"
                        )
                    if head_sha != manifest.commit:
                        raise ArchiveIntegrityError(
                            "Bundle head does not match the commit recorded in the manifest"
                        )

                yield OpenedArchive(
                    manifest=manifest,
                    bundle_path=bundle_path,
                    archive_path=archive_path,
                )
        finally:
            secure_delete(bundle_path)


@contextmanager
def secure_tempdir_for_archive(archive_path: Path) -> Iterator[Path]:
    """Create a private temp directory next to the archive's private root."""
    base = Path(tempfile.gettempdir()) / "vaultsync"
    ensure_private_dir(base)
    directory = Path(tempfile.mkdtemp(prefix="vs-open-", dir=base))
    try:
        os.chmod(directory, 0o700)
    except OSError:  # pragma: no cover
        pass
    try:
        yield directory
    finally:
        remove_tree(directory, secure=True)


def get_archive_password(
    config: Config,
    *,
    confirm: bool = False,
    prompt: bool = True,
    console: Any = None,
    save: bool = True,
) -> str:
    """Resolve the shared archive password.

    ``confirm=True`` is used when setting a new password and asks twice.  When
    ``remember_password`` is enabled the value is saved to the private config
    file with an explicit warning.  ``save=False`` is used by dry runs.
    """
    import getpass

    password = config.archive_password
    if password and not confirm:
        return password

    if not prompt:
        raise ArchivePasswordError("Archive password is not configured")

    if console is not None:
        console.print(
            "[yellow]Archives are encrypted with AES-256. "
            "Use the same password on every device.[/yellow]"
        )
    try:
        entered = getpass.getpass("Archive password: ")
        if confirm:
            again = getpass.getpass("Confirm archive password: ")
            if entered != again:
                raise ArchivePasswordError("Passwords do not match")
    except (EOFError, KeyboardInterrupt) as exc:
        raise ArchivePasswordError("Password entry cancelled") from exc

    if not entered:
        raise ArchivePasswordError("Archive password cannot be empty")
    if len(entered) < 8 and console is not None:
        console.print("[yellow]Warning: a password shorter than 8 characters is weak.[/yellow]")

    if save and config.remember_password:
        config.set("encryption.password", entered)
        config.save()
        if console is not None:
            console.print(
                "[yellow]Warning: the archive password is now stored in plaintext in "
                f"{config.path}. Anyone who can read that file can decrypt your archives.[/yellow]"
            )
    return entered


def describe_archive(path: Path) -> str:
    try:
        return f"{path.name} ({human_size(path.stat().st_size)})"
    except OSError:
        return path.name
