"""Experimental Bale provider backed by the optional ``balelink`` package.

Bale support is deliberately isolated: if ``balelink`` is missing or its
unofficial protocol changes, Telegram, Git, GitHub and S3 keep working.
"""

from __future__ import annotations

import getpass
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..archive import caption_for, parse_caption
from ..config import Config
from ..util import ensure_private_dir, mask_phone, slugify, utcnow_iso
from . import (
    BaseProvider,
    ProgressCallback,
    ProviderCheck,
    ProviderError,
    ProviderUnavailable,
    RemoteArchive,
)

EXPERIMENTAL_WARNING = (
    "Bale support is experimental and uses the unofficial balelink protocol. "
    "Bale may change it or restrict accounts. Use a number you can afford to lose."
)


def balelink_available() -> bool:
    try:
        import balelink  # noqa: F401
    except ImportError:
        return False
    return True


def _load_balelink() -> Any:
    try:
        import balelink
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise ProviderUnavailable(
            'Bale support is not installed. Run: pip install "vaultsync[bale]"'
        ) from exc
    return balelink


def bale_session_dir(config: Config) -> Path:
    return ensure_private_dir(config.sessions_dir / "bale")


def harden_sessions(config: Config) -> None:
    """Make Bale session files owner-only where the platform supports it."""
    directory = bale_session_dir(config)
    try:
        candidates = list(directory.iterdir())
    except OSError:  # pragma: no cover - unusual filesystem
        return
    for candidate in candidates:
        try:
            if candidate.is_file():
                os.chmod(candidate, 0o600)
        except OSError:  # pragma: no cover - Windows and unusual filesystems
            pass


def _client(config: Config, account_name: str) -> Any:
    balelink = _load_balelink()
    account = config.bale_account(account_name)
    if account is None:
        raise ProviderError(
            f"Unknown Bale account: {account_name}. Run 'vaultsync login bale' first."
        )
    session_name = config.bale_session_name(account_name)
    return balelink.BaleClient(session_name, directory=bale_session_dir(config))


def normalize_phone(phone: str) -> str:
    value = str(phone or "").strip()
    if not value:
        raise ProviderError("A phone number is required")
    value = value.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if not value.startswith("+"):
        value = "+" + value
    return value


def _friendly_error(exc: BaseException, action: str) -> str:
    name = type(exc).__name__
    mapping = {
        "WrongCode": "The login code was rejected.",
        "WrongPassword": "The two-step verification password was rejected.",
        "PasswordRequired": "This account has two-step verification enabled.",
        "RateLimited": "Bale rate-limited the request. Wait and try again.",
        "NumberBanned": "This phone number is banned from Bale.",
        "NotRegistered": "This phone number is not registered on Bale.",
        "InvalidPhone": "The phone number is not valid.",
        "ConnectionFailed": "Could not connect to Bale.",
        "RequestFailed": "Bale rejected the request.",
        "ChatNotFound": "The destination chat could not be found.",
        "UnsupportedFile": "Bale does not support this file type or size.",
        "NotLoggedIn": "The Bale session is not logged in.",
    }
    return f"{action}: {mapping.get(name, str(exc) or name)}"


async def login_account(
    config: Config,
    *,
    account_name: str = "",
    phone: str = "",
    code_prompt: Any = None,
    password_prompt: Any = None,
) -> dict[str, Any]:
    """Interactive Bale login using balelink's user-account API."""
    balelink = _load_balelink()
    if not account_name:
        account_name = "personal"
    accounts = config.get("bale.accounts", {})
    if not isinstance(accounts, dict):
        accounts = {}
    existing = accounts.get(account_name)
    if existing is not None and not isinstance(existing, dict):
        existing = None
    if not phone:
        phone = str((existing or {}).get("phone") or "")
    if not phone:
        phone = input("Phone number (international, e.g. +98912...): ").strip()
    phone = normalize_phone(phone)

    if code_prompt is None:
        code_prompt = lambda: input("Login code: ").strip()  # noqa: E731
    if password_prompt is None:
        password_prompt = lambda: getpass.getpass("Bale 2FA password: ")  # noqa: E731

    session_name = str((existing or {}).get("session") or f"bale-{slugify(account_name)}")
    client = balelink.BaleClient(session_name, directory=bale_session_dir(config))
    print("Sending login code...")
    try:
        me = await client.login(
            phone,
            code=lambda: code_prompt(),
            password=lambda: password_prompt(),
            attempts=3,
        )
    except Exception as exc:
        raise ProviderError(_friendly_error(exc, "Bale login failed")) from exc
    finally:
        try:
            await client.stop()
        except Exception:
            pass
        harden_sessions(config)

    account = existing or {
        "phone": "",
        "session": session_name,
        "username": "",
        "user_id": 0,
        "name": "",
        "authorized_at": "",
    }
    account.update(
        {
            "phone": phone,
            "session": session_name,
            "username": getattr(me, "name", "") or "",
            "user_id": int(getattr(me, "id", 0) or 0),
            "name": getattr(me, "name", "") or "",
            "authorized_at": utcnow_iso(),
        }
    )
    accounts[account_name] = account
    config.set("bale.accounts", accounts)
    if not config.get("bale.active_account"):
        config.set("bale.active_account", account_name)
    config.save()
    return account


async def logout_account(
    config: Config,
    account_name: str,
    *,
    remove_session: bool = False,
    remove_account: bool = False,
) -> None:
    balelink = _load_balelink()
    account = config.bale_account(account_name)
    if account is None:
        raise ProviderError(f"Unknown Bale account: {account_name}")
    session_name = config.bale_session_name(account_name)
    client = balelink.BaleClient(session_name, directory=bale_session_dir(config))
    try:
        if client.is_logged_in:
            await client.logout()
    except Exception:
        pass
    if remove_session or remove_account:
        balelink.SessionStore(bale_session_dir(config)).delete(session_name)
    if remove_account:
        accounts = config.get("bale.accounts", {})
        if isinstance(accounts, dict):
            accounts.pop(account_name, None)
            config.set("bale.accounts", accounts)
        if config.get("bale.active_account") == account_name:
            remaining = list(accounts) if isinstance(accounts, dict) else []
            config.set("bale.active_account", remaining[0] if remaining else "")
        config.save()


def account_rows(config: Config) -> list[dict[str, Any]]:
    balelink = _load_balelink()
    accounts = config.get("bale.accounts", {})
    if not isinstance(accounts, dict):
        return []
    store = balelink.SessionStore(bale_session_dir(config))
    active = config.bale_active_account()
    rows: list[dict[str, Any]] = []
    for name, account in accounts.items():
        if not isinstance(account, dict):
            continue
        session_name = str(account.get("session") or f"bale-{slugify(name)}")
        rows.append(
            {
                "name": name,
                "phone": mask_phone(str(account.get("phone") or "")),
                "session": "authorized" if store.exists(session_name) else "missing",
                "active": name == active,
                "experimental": True,
            }
        )
    return rows


async def fetch_dialogs(
    config: Config,
    account_name: str,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    client = _client(config, account_name)
    try:
        await client.start()
        await client.wait_until_connected(timeout=config.connect_timeout)
        rows: list[dict[str, Any]] = []
        for chat in await client.dialogs(limit=limit):
            title = ""
            try:
                if getattr(chat, "is_private", False):
                    user = await client.get_user(chat)
                    title = getattr(user, "name", "") if user else ""
                else:
                    group = await client.group_info(chat)
                    title = getattr(group, "title", "") if group else ""
            except Exception:
                title = ""
            rows.append(
                {
                    "id": int(getattr(chat, "id", 0) or 0),
                    "title": title or f"Chat {getattr(chat, 'id', '?')}",
                    "kind": getattr(getattr(chat, "kind", None), "value", "chat"),
                    "value": str(getattr(chat, "id", "")),
                }
            )
        return rows
    except Exception as exc:
        raise ProviderError(_friendly_error(exc, "Cannot list Bale chats")) from exc
    finally:
        try:
            await client.stop()
        except Exception:
            pass
        harden_sessions(config)


async def validate_destination(
    config: Config,
    account_name: str,
    destination: str,
) -> tuple[bool, str]:
    client = _client(config, account_name)
    try:
        await client.start()
        await client.wait_until_connected(timeout=config.connect_timeout)
        value: Any = destination.strip()
        if not value or value.lower() in {"me", "saved", "self"}:
            me = client.me
            if me is None:
                return False, "Bale did not report the signed-in account"
            value = int(me.id)
        elif value.lstrip("-").isdigit():
            value = int(value)
        target = await client.resolve(value)
        await client.history(target, limit=1)
        return True, f"chat {getattr(target, 'id', '?')}"
    except Exception as exc:
        return False, _friendly_error(exc, "Destination check failed")
    finally:
        try:
            await client.stop()
        except Exception:
            pass
        harden_sessions(config)


class BaleProvider(BaseProvider):
    type = "bale"
    display_name = "Bale (Experimental)"

    def __init__(self, source: dict[str, Any], config: Config, console: Any = None):
        super().__init__(source, config, console)
        self._client: Any = None
        self._target: Any = None
        self._account_name = str(source.get("account") or config.bale_active_account())
        self.destination = str(source.get("destination") or "")

    @property
    def account(self) -> dict[str, Any]:
        account = self.config.bale_account(self._account_name)
        if account is None:
            raise ProviderError(
                f"Bale source {self.name!r} references unknown account {self._account_name!r}"
            )
        return account

    async def _connect(self) -> Any:
        if self._client is not None:
            return self._client
        client = _client(self.config, self._account_name)
        if not client.is_logged_in:
            raise ProviderError(
                f"No saved Bale session for {self._account_name!r}. "
                f"Run: vaultsync login bale --account {self._account_name}"
            )
        try:
            await client.start()
            harden_sessions(self.config)
            if not await client.wait_until_connected(timeout=self.config.connect_timeout):
                raise ProviderError("Timed out connecting to Bale")
        except Exception as exc:
            try:
                await client.stop()
            except Exception:
                pass
            raise ProviderError(_friendly_error(exc, "Bale connection failed")) from exc
        self._client = client
        return client

    async def _target_entity(self) -> Any:
        if self._target is not None:
            return self._target
        client = await self._connect()
        value: Any = self.destination.strip()
        if not value or value.lower() in {"me", "saved", "self"}:
            me = client.me
            if me is None:
                raise ProviderError("Bale did not report the signed-in account")
            value = int(me.id)
        elif value.lstrip("-").isdigit():
            value = int(value)
        try:
            self._target = await client.resolve(value)
        except Exception as exc:
            raise ProviderError(_friendly_error(exc, "Cannot resolve Bale destination")) from exc
        return self._target

    async def check(self) -> ProviderCheck:
        try:
            client = await self._connect()
            target = await self._target_entity()
            await client.history(target, limit=1)
            me = client.me
            return ProviderCheck(
                True,
                f"Authorized as {getattr(me, 'name', None) or self._account_name}; "
                f"destination: {getattr(target, 'id', '?')}",
            )
        except ProviderUnavailable as exc:
            return ProviderCheck(False, str(exc))
        except Exception as exc:
            return ProviderCheck(False, _friendly_error(exc, "Bale check failed"))

    async def list_archives(self) -> list[RemoteArchive]:
        client = await self._connect()
        target = await self._target_entity()
        found: dict[str, RemoteArchive] = {}
        limit = int(self.source.get("scan_limit") or 5000)
        count = 0
        try:
            async for message in client.iter_history(target, max_messages=limit):
                count += 1
                if count > limit:
                    break
                attachment = getattr(message, "attachment", None)
                if attachment is None:
                    continue
                caption = (
                    getattr(attachment, "caption", None) or getattr(message, "text", None) or ""
                )
                parsed = parse_caption(caption, self.config.repository_id)
                if parsed is None:
                    continue
                filename = str(getattr(attachment, "name", None) or f"bale-{message.id}.zip")
                date = getattr(message, "date", None)
                created = (
                    date.astimezone(UTC).isoformat() if isinstance(date, datetime) else utcnow_iso()
                )
                archive = RemoteArchive(
                    source_name=self.name,
                    provider=self.type,
                    remote_id=str(message.id),
                    device_id=parsed["device"],
                    filename=filename,
                    created_at=created,
                    size=getattr(attachment, "size", None),
                    caption=caption,
                    raw=message,
                )
                found.setdefault(archive.remote_id, archive)
        except Exception as exc:
            raise ProviderError(_friendly_error(exc, "Cannot read Bale history")) from exc
        return sorted(found.values(), key=lambda item: item.sort_key(), reverse=True)

    async def download(
        self,
        archive: RemoteArchive,
        destination: Path,
        progress: ProgressCallback | None = None,
    ) -> None:
        client = await self._connect()
        message = archive.raw
        if message is None or getattr(message, "attachment", None) is None:
            raise ProviderError("The Bale archive message is unavailable")
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = await client.download(message.attachment, destination)
        except Exception as exc:
            raise ProviderError(_friendly_error(exc, "Bale download failed")) from exc
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
        if not destination.exists() or destination.stat().st_size == 0:
            raise ProviderError("Bale returned an empty or missing archive file")
        if progress:
            progress(destination.stat().st_size, destination.stat().st_size)

    async def upload(
        self,
        archive_path: Path,
        manifest: Any,
        progress: ProgressCallback | None = None,
    ) -> str:
        client = await self._connect()
        target = await self._target_entity()
        caption = caption_for(manifest)
        try:
            message = await client.send_file(
                target,
                str(archive_path),
                caption=caption,
                file_name=archive_path.name,
            )
        except Exception as exc:
            raise ProviderError(_friendly_error(exc, "Bale upload failed")) from exc
        if progress:
            size = archive_path.stat().st_size
            progress(size, size)
        return f"message:{getattr(message, 'id', 'unknown')}"

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.stop()
            except Exception:
                pass
            self._client = None
            harden_sessions(self.config)
            self._target = None
