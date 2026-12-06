"""Configuration loading, validation and safe persistence.

VaultSync uses one JSON file.  Environment variables override selected values
at runtime without ever being written back to disk.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .util import (
    detect_device_id,
    ensure_private_dir,
    is_termux,
    redact,
    slugify,
    utcnow_iso,
)

CONFIG_ENV = "VAULTSYNC_CONFIG"

TELEGRAM_PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "personal": {"api_id": 0, "api_hash": "", "label": "Personal API"},
    "desktop": {"api_id": 0, "api_hash": "", "label": "Telegram Desktop"},
    "telegram_x": {"api_id": 0, "api_hash": "", "label": "Telegram X"},
    "telegram_web": {"api_id": 0, "api_hash": "", "label": "Telegram Web"},
    "tdlib": {"api_id": 0, "api_hash": "", "label": "TDLib"},
    "telegram_cli": {"api_id": 0, "api_hash": "", "label": "Telegram CLI"},
    "plus_messenger": {"api_id": 0, "api_hash": "", "label": "Plus Messenger"},
    "telegram_swift": {"api_id": 0, "api_hash": "", "label": "Telegram Swift"},
    "macos_beta": {"api_id": 0, "api_hash": "", "label": "macOS Beta"},
    "windows_beta": {"api_id": 0, "api_hash": "", "label": "Windows Beta"},
}

DEFAULT_EXCLUDES = [
    ".obsidian/workspace.json",
    ".obsidian/workspace-mobile.json",
    ".obsidian/cache/",
    ".trash/",
    "vaultsync-*.zip",
    "*.session",
    "*.bale",
    "*.bundle",
]


def default_sources() -> list[dict[str, Any]]:
    """Source templates created by the first-run wizard.

    Every source starts disabled so a fresh installation never tries to upload
    anywhere until the user has authenticated and reviewed the settings.
    """
    return [
        {
            "name": "telegram-saved",
            "type": "telegram",
            "enabled": False,
            "account": "personal",
            "destination": "me",
        },
        {
            "name": "telegram-channel",
            "type": "telegram",
            "enabled": False,
            "account": "personal",
            "destination": "",
        },
        {
            "name": "github",
            "type": "github",
            "enabled": False,
            "account": "",
            "repository": "",
            "hostname": "github.com",
            "protocol": "https",
            "mode": "encrypted",
            "allow_plaintext": False,
        },
        {
            "name": "git-ssh",
            "type": "git",
            "enabled": False,
            "remote": "",
            "ssh_key": "~/.ssh/id_ed25519",
            "mode": "native",
            "allow_plaintext": False,
        },
        {
            "name": "s3",
            "type": "s3",
            "enabled": False,
            "endpoint_url": "",
            "bucket": "",
            "region": "us-east-1",
            "prefix": "vaultsync/",
            "access_key_id": "",
            "secret_access_key": "",
            "session_token": "",
            "profile": "",
            "addressing_style": "path",
            "verify_ssl": True,
            "ca_bundle": "",
        },
        {
            "name": "bale",
            "type": "bale",
            "enabled": False,
            "account": "personal",
            "destination": "",
        },
    ]


def default_config() -> dict[str, Any]:
    """The complete default configuration written on first run."""
    return {
        "vault": "",
        "git_dir": "",
        "repository_id": "",
        "device_id": detect_device_id(),
        "branch": "main",
        "auto_commit": True,
        "safety": {
            "mass_deletion_guard": True,
            "max_deleted_percent": 25,
            "min_deleted_files": 3,
        },
        "author": {"name": "", "email": ""},
        "encryption": {
            "enabled": True,
            "format": "zip-aes256",
            "remember_password": False,
            "password": "",
        },
        "telegram": {
            "active_account": "",
            "api_profiles": copy.deepcopy(TELEGRAM_PROFILE_DEFAULTS),
            "accounts": {},
        },
        "bale": {"active_account": "", "accounts": {}},
        "github": {"active_account": "", "hostname": "github.com", "protocol": "https"},
        "sources": default_sources(),
        "exclude": list(DEFAULT_EXCLUDES),
        "network": {"connect_timeout": 15, "retries": 3, "proxy": None},
        "proxy": {
            "enabled": False,
            "type": "socks5",
            "host": "127.0.0.1",
            "port": 1080,
            "username": "",
            "password": "",
        },
    }


def config_path_from_env() -> Path | None:
    value = os.environ.get(CONFIG_ENV)
    if value:
        return Path(value).expanduser()
    return None


def default_config_path() -> Path:
    """Platform-appropriate private configuration path."""
    explicit = config_path_from_env()
    if explicit is not None:
        return explicit
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "VaultSync" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    # Termux uses the same private home directory; /storage is never used for
    # configuration or session files.
    return base / "vaultsync" / "config.json"


def deep_merge(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge ``incoming`` over ``base`` without losing new default keys."""
    result = copy.deepcopy(base)
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


class ConfigError(RuntimeError):
    """Raised when the configuration cannot be read or is unusable."""


class Config:
    """A loaded VaultSync configuration file."""

    def __init__(self, path: str | Path | None = None, data: dict[str, Any] | None = None):
        self.path = Path(path).expanduser() if path else default_config_path()
        self.data: dict[str, Any] = deep_merge(default_config(), data or {})

    # ------------------------------------------------------------------ loading

    @classmethod
    def load(cls, path: str | Path | None = None, *, allow_missing: bool = False) -> Config:
        target = Path(path).expanduser() if path else default_config_path()
        if not target.exists():
            if allow_missing:
                return cls(target)
            raise ConfigError(f"Configuration file not found: {target}")
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON in {target}: {exc}") from exc
        except OSError as exc:
            raise ConfigError(f"Cannot read {target}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"Configuration root must be a JSON object: {target}")
        config = cls(target, raw)
        config._harden_permissions()
        return config

    @classmethod
    def create_default(cls, path: str | Path | None = None) -> Config:
        config = cls(path)
        config.save()
        return config

    # ------------------------------------------------------------------ saving

    def save(self) -> None:
        ensure_private_dir(self.path.parent)
        serialised = json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"
        temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            with open(temp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(serialised)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp, 0o600)
            except OSError:  # pragma: no cover - Windows
                pass
            os.replace(temp, self.path)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                pass
        self._harden_permissions()

    def _harden_permissions(self) -> None:
        try:
            if self.path.exists():
                os.chmod(self.path, 0o600)
        except OSError:  # pragma: no cover - Windows
            pass
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:  # pragma: no cover
            pass

    # ------------------------------------------------------------------ access

    def get(self, dotted: str, default: Any = None) -> Any:
        current: Any = self.data
        for part in dotted.split("."):
            if not isinstance(current, dict) or part not in current:
                return default
            current = current[part]
        return current

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        current = self.data
        for part in parts[:-1]:
            child = current.get(part)
            if not isinstance(child, dict):
                child = {}
                current[part] = child
            current = child
        current[parts[-1]] = value

    # ------------------------------------------------------------------ paths

    @property
    def vault(self) -> Path:
        value = os.environ.get("VAULTSYNC_VAULT") or self.data.get("vault") or ""
        return Path(value).expanduser() if value else Path()

    @property
    def vault_display(self) -> str:
        vault = self.vault
        if not str(vault):
            return "(not configured)"
        home = Path.home()
        try:
            return "~/" + str(vault.relative_to(home))
        except ValueError:
            return str(vault)

    @property
    def git_dir(self) -> Path | None:
        value = self.data.get("git_dir") or ""
        return Path(value).expanduser() if value else None

    @property
    def private_dir(self) -> Path:
        return self.path.parent

    @property
    def sessions_dir(self) -> Path:
        return self.private_dir / "sessions"

    @property
    def cache_dir(self) -> Path:
        return self.private_dir / "cache"

    @property
    def tmp_dir(self) -> Path:
        return self.private_dir / "tmp"

    @property
    def archives_dir(self) -> Path:
        return self.private_dir / "archives"

    @property
    def lock_path(self) -> Path:
        return self.private_dir / "sync.lock"

    def prepare_private_dirs(self) -> None:
        for directory in (
            self.private_dir,
            self.sessions_dir,
            self.cache_dir,
            self.tmp_dir,
            self.archives_dir,
        ):
            ensure_private_dir(directory)

    # ------------------------------------------------------------------ values

    @property
    def device_id(self) -> str:
        value = os.environ.get("VAULTSYNC_DEVICE_ID") or self.data.get("device_id") or "desktop"
        return slugify(value, fallback="desktop", max_length=32)

    @property
    def branch(self) -> str:
        value = os.environ.get("VAULTSYNC_BRANCH") or self.data.get("branch") or "main"
        return str(value).strip() or "main"

    @property
    def repository_id(self) -> str:
        value = os.environ.get("VAULTSYNC_REPOSITORY_ID") or self.data.get("repository_id") or ""
        return str(value).strip()

    @property
    def repository_short(self) -> str:
        raw = self.repository_id.replace("-", "")
        return raw[:6] if raw else "unknown"

    def ensure_repository_id(self) -> str:
        if not self.repository_id:
            self.data["repository_id"] = str(uuid.uuid4())
            self.save()
        return self.repository_id

    @property
    def auto_commit(self) -> bool:
        return bool(self.data.get("auto_commit", True))

    @property
    def encryption_enabled(self) -> bool:
        return bool(self.get("encryption.enabled", True))

    @property
    def archive_password(self) -> str:
        return os.environ.get("VAULTSYNC_PASSWORD") or str(
            self.get("encryption.password", "") or ""
        )

    @property
    def remember_password(self) -> bool:
        return bool(self.get("encryption.remember_password", False))

    @property
    def author_name(self) -> str:
        return str(self.get("author.name", "") or "")

    @property
    def author_email(self) -> str:
        return str(self.get("author.email", "") or "")

    @property
    def excludes(self) -> list[str]:
        value = self.data.get("exclude")
        if isinstance(value, list):
            return [str(item) for item in value if str(item).strip()]
        return list(DEFAULT_EXCLUDES)

    @property
    def network(self) -> dict[str, Any]:
        value = self.data.get("network")
        return value if isinstance(value, dict) else {}

    @property
    def connect_timeout(self) -> int:
        try:
            return max(3, int(self.network.get("connect_timeout", 15)))
        except (TypeError, ValueError):
            return 15

    @property
    def retries(self) -> int:
        try:
            return max(0, int(self.network.get("retries", 3)))
        except (TypeError, ValueError):
            return 3

    # ------------------------------------------------------------------ sources

    @property
    def sources(self) -> list[dict[str, Any]]:
        value = self.data.get("sources")
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict) and item.get("name")]

    def source(self, name: str) -> dict[str, Any] | None:
        target = str(name).strip()
        for source in self.sources:
            if str(source.get("name")) == target:
                return source
        lowered = target.lower()
        for source in self.sources:
            if str(source.get("name", "")).lower() == lowered:
                return source
        return None

    def sources_of_type(self, source_type: str) -> list[dict[str, Any]]:
        return [s for s in self.sources if s.get("type") == source_type]

    def enabled_sources(self) -> list[dict[str, Any]]:
        return [s for s in self.sources if s.get("enabled")]

    def add_source(self, source: dict[str, Any]) -> None:
        name = str(source.get("name", "")).strip()
        if not name:
            raise ConfigError("A source needs a name")
        if self.source(name):
            raise ConfigError(f"A source named {name!r} already exists")
        self.data.setdefault("sources", []).append(source)
        self.save()

    def remove_source(self, name: str) -> bool:
        source = self.source(name)
        if source is None:
            return False
        self.data["sources"] = [s for s in self.sources if s is not source]
        self.save()
        return True

    def update_source(self, name: str, updates: dict[str, Any]) -> bool:
        source = self.source(name)
        if source is None:
            return False
        source.update(updates)
        self.save()
        return True

    # ------------------------------------------------------------------ accounts

    def telegram_account(self, name: str) -> dict[str, Any] | None:
        accounts = self.get("telegram.accounts", {})
        if not isinstance(accounts, dict):
            return None
        account = accounts.get(name)
        return account if isinstance(account, dict) else None

    def telegram_active_account(self) -> str:
        active = str(self.get("telegram.active_account", "") or "")
        if active and self.telegram_account(active):
            return active
        accounts = self.get("telegram.accounts", {})
        if isinstance(accounts, dict) and accounts:
            return str(next(iter(accounts)))
        return ""

    def telegram_profile(self, name: str) -> dict[str, Any] | None:
        profiles = self.get("telegram.api_profiles", {})
        if not isinstance(profiles, dict):
            return None
        profile = profiles.get(name)
        return profile if isinstance(profile, dict) else None

    def bale_account(self, name: str) -> dict[str, Any] | None:
        accounts = self.get("bale.accounts", {})
        if not isinstance(accounts, dict):
            return None
        account = accounts.get(name)
        return account if isinstance(account, dict) else None

    def bale_active_account(self) -> str:
        active = str(self.get("bale.active_account", "") or "")
        if active and self.bale_account(active):
            return active
        accounts = self.get("bale.accounts", {})
        if isinstance(accounts, dict) and accounts:
            return str(next(iter(accounts)))
        return ""

    # ------------------------------------------------------------------ sessions

    def _private_session_path(self, relative: str) -> Path:
        raw = str(relative or "").strip()
        if not raw:
            raise ConfigError("Session path is empty")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = self.private_dir / candidate
        candidate = candidate.resolve()
        private_root = self.private_dir.resolve()
        vault = self.vault.resolve() if str(self.vault) else None
        try:
            candidate.relative_to(private_root)
        except ValueError as exc:
            raise ConfigError(
                "Session files must live inside the private VaultSync configuration directory"
            ) from exc
        if vault is not None:
            try:
                candidate.relative_to(vault)
            except ValueError:
                pass
            else:
                raise ConfigError("Session files must never be stored inside the vault")
        return candidate

    def telegram_session_path(self, account_name: str) -> Path:
        account = self.telegram_account(account_name)
        if account is None:
            raise ConfigError(f"Unknown Telegram account: {account_name}")
        relative = account.get("session") or f"sessions/telegram-{slugify(account_name)}.session"
        return self._private_session_path(str(relative))

    def bale_session_name(self, account_name: str) -> str:
        account = self.bale_account(account_name)
        if account is None:
            raise ConfigError(f"Unknown Bale account: {account_name}")
        return str(account.get("session") or f"bale-{slugify(account_name)}")

    # ------------------------------------------------------------------ proxy

    def proxy_for(self, source: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Resolve the effective proxy for a source.

        ``source["proxy"]`` may be ``False`` to force a direct connection,
        ``True`` to inherit the global proxy, or a dict to override it.
        """
        value: Any = None
        if source is not None and "proxy" in source:
            value = source.get("proxy")
            if value is False or value is None:
                return None
            if value is True:
                value = self.data.get("proxy")
            elif not isinstance(value, dict):
                value = None
        else:
            value = self.data.get("proxy")

        env_proxy = os.environ.get("VAULTSYNC_PROXY")
        if env_proxy and (source is None or "proxy" not in source):
            parsed = self.parse_proxy_url(env_proxy)
            if parsed:
                return parsed

        if not isinstance(value, dict) or not value.get("enabled"):
            return None
        proxy_type = str(value.get("type", "socks5")).lower()
        host = str(value.get("host", "")).strip()
        try:
            port = int(value.get("port", 0))
        except (TypeError, ValueError):
            port = 0
        if not host or not (0 < port < 65536):
            return None
        return {
            "type": proxy_type,
            "host": host,
            "port": port,
            "username": str(value.get("username", "") or ""),
            "password": str(value.get("password", "") or ""),
        }

    @staticmethod
    def parse_proxy_url(url: str) -> dict[str, Any] | None:
        try:
            parsed = urlparse(url if "://" in url else f"socks5://{url}")
        except ValueError:
            return None
        if not parsed.hostname or not parsed.port:
            return None
        scheme = parsed.scheme.lower()
        if scheme not in {"socks5", "socks5h", "http", "https"}:
            return None
        return {
            "type": "socks5" if scheme.startswith("socks5") else "http",
            "host": parsed.hostname,
            "port": parsed.port,
            "username": unquote(parsed.username or ""),
            "password": unquote(parsed.password or ""),
        }

    # ------------------------------------------------------------------ validation

    def validate(self, *, require_vault: bool = True) -> list[str]:
        issues: list[str] = []
        if require_vault:
            if not str(self.data.get("vault", "")).strip():
                issues.append("vault path is not configured")
            elif not self.vault.exists():
                issues.append(f"vault directory does not exist: {self.vault}")
            elif not self.vault.is_dir():
                issues.append(f"vault path is not a directory: {self.vault}")
        branch = self.branch
        if not branch or branch.startswith("-") or re.search(r"\s", branch):
            issues.append(f"invalid branch name: {branch!r}")
        if not self.device_id:
            issues.append("device_id is empty")
        repository_id = self.repository_id
        if repository_id:
            try:
                uuid.UUID(repository_id)
            except ValueError:
                issues.append("repository_id must be a UUID")
        if self.encryption_enabled and self.get("encryption.format") != "zip-aes256":
            issues.append("encryption.format must be 'zip-aes256'")
        names: set[str] = set()
        for source in self.sources:
            name = str(source.get("name", ""))
            if name in names:
                issues.append(f"duplicate source name: {name}")
            names.add(name)
            if source.get("type") not in {"telegram", "bale", "git", "github", "s3"}:
                issues.append(f"source {name!r} has an unknown type: {source.get('type')!r}")
            mode = source.get("mode")
            if source.get("type") in {"git", "github"} and mode not in {
                None,
                "native",
                "encrypted",
            }:
                issues.append(f"source {name!r} has an invalid mode: {mode!r}")
        return issues

    # ------------------------------------------------------------------ secrets

    def secret_values(self) -> list[str]:
        """All secret strings, used to redact diagnostic output."""
        values: list[str] = []
        password = self.archive_password
        if password:
            values.append(password)
        profiles = self.get("telegram.api_profiles", {})
        if isinstance(profiles, dict):
            for profile in profiles.values():
                if isinstance(profile, dict) and profile.get("api_hash"):
                    values.append(str(profile["api_hash"]))
        for source in self.sources:
            for key in ("secret_access_key", "session_token", "password"):
                if source.get(key):
                    values.append(str(source[key]))
            if source.get("access_key_id"):
                values.append(str(source["access_key_id"]))
        proxy = self.data.get("proxy", {})
        if isinstance(proxy, dict) and proxy.get("password"):
            values.append(str(proxy["password"]))
        return values

    def plaintext_secret_labels(self) -> list[str]:
        """Labels for secrets currently stored unencrypted in config.json."""
        labels: list[str] = []
        if self.get("encryption.password"):
            labels.append("archive password (encryption.password)")
        for source in self.sources:
            if source.get("secret_access_key"):
                labels.append(f"S3 secret key ({source.get('name')})")
            if source.get("session_token"):
                labels.append(f"S3 session token ({source.get('name')})")
            if source.get("access_key_id"):
                labels.append(f"S3 access key ({source.get('name')})")
        profiles = self.get("telegram.api_profiles", {})
        if isinstance(profiles, dict):
            for name, profile in profiles.items():
                if isinstance(profile, dict) and profile.get("api_hash"):
                    labels.append(f"Telegram API hash ({name})")
        proxy = self.data.get("proxy", {})
        if isinstance(proxy, dict) and proxy.get("password"):
            labels.append("proxy password")
        return labels

    def redacted_json(self) -> str:
        return redact(json.dumps(self.data, indent=2, ensure_ascii=False), self.secret_values())

    # ------------------------------------------------------------------ diagnostics

    def summary(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "vault": str(self.vault) if str(self.vault) else "",
            "device_id": self.device_id,
            "branch": self.branch,
            "repository_id": self.repository_id,
            "sources": len(self.sources),
            "enabled_sources": len(self.enabled_sources()),
            "telegram_accounts": len(self.get("telegram.accounts", {}) or {}),
            "bale_accounts": len(self.get("bale.accounts", {}) or {}),
            "termux": is_termux(),
            "loaded_at": utcnow_iso(),
        }
