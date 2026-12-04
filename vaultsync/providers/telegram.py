"""Telegram provider using Telethon and real MTProto user accounts."""

from __future__ import annotations

import getpass
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..archive import CAPTION_HEADER, caption_for, parse_caption
from ..config import Config, ConfigError
from ..util import (
    ensure_private_dir,
    mask_phone,
    slugify,
    utcnow_iso,
)
from . import (
    BaseProvider,
    ProgressCallback,
    ProviderCheck,
    ProviderError,
    ProviderUnavailable,
    RemoteArchive,
)

_TME_RE = re.compile(r"^(?:https?://)?(?:www\.)?t\.me/(?P<path>.+)$", re.IGNORECASE)
_TG_RE = re.compile(r"^tg://resolve\?domain=(?P<domain>[^&]+)", re.IGNORECASE)
_INVITE_RE = re.compile(
    r"^(?:https?://)?t\.me/(?:joinchat/|\+)(?P<hash>[A-Za-z0-9_-]+)$", re.IGNORECASE
)
_PRIVATE_LINK_RE = re.compile(r"^(?:https?://)?t\.me/c/(?P<chat>\d+)(?:/\d+)?$", re.IGNORECASE)


def telethon_available() -> bool:
    try:
        import telethon  # noqa: F401
    except ImportError:
        return False
    return True


def _load_telethon() -> Any:
    try:
        import telethon
        from telethon import errors
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise ProviderUnavailable(
            "Telethon is not installed. Install VaultSync with its normal dependencies: "
            "pip install vaultsync"
        ) from exc
    return telethon, errors


def normalize_phone(phone: str) -> str:
    """Normalise an international phone number for Telethon."""
    value = str(phone or "").strip()
    if not value:
        raise ProviderError("A phone number is required")
    value = re.sub(r"[\s().-]+", "", value)
    if not value.startswith("+"):
        value = "+" + value[2:] if value.startswith("00") else "+" + value
    if not re.fullmatch(r"\+\d{7,15}", value):
        raise ProviderError("Phone number must include a country code, for example +98912...")
    return value


def api_credentials(config: Config, profile_name: str) -> tuple[int, str]:
    profile = config.telegram_profile(profile_name)
    if profile is None:
        raise ProviderError(
            f"Unknown Telegram API profile: {profile_name}. "
            "Add it in Settings → Telegram API profiles."
        )
    api_id = profile.get("api_id") or 0
    api_hash = str(profile.get("api_hash") or "")
    if profile_name == config.get("telegram.active_profile", profile_name):
        env_id = os.environ.get("VAULTSYNC_TELEGRAM_API_ID")
        env_hash = os.environ.get("VAULTSYNC_TELEGRAM_API_HASH")
        if env_id:
            api_id = env_id
        if env_hash:
            api_hash = env_hash
    try:
        api_id_int = int(api_id)
    except (TypeError, ValueError):
        api_id_int = 0
    if api_id_int <= 0 or not api_hash:
        raise ProviderError(
            f"Telegram API profile {profile_name!r} has no API ID/hash. "
            "Create an application at https://my.telegram.org, then add the credentials "
            "in Settings. Public builds ship only empty placeholders."
        )
    return api_id_int, api_hash


def _proxy_tuple(config: Config, source: dict[str, Any] | None = None) -> Any:
    proxy = config.proxy_for(source)
    if not proxy:
        return None
    try:
        import socks
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise ProviderUnavailable("PySocks is required for proxy support") from exc
    kind = socks.SOCKS5 if proxy["type"] == "socks5" else socks.HTTP
    return (
        kind,
        proxy["host"],
        int(proxy["port"]),
        True,
        proxy.get("username") or None,
        proxy.get("password") or None,
    )


def build_client(
    config: Config,
    account_name: str,
    *,
    profile_name: str | None = None,
    source: dict[str, Any] | None = None,
    session_path: Path | None = None,
) -> Any:
    """Create a Telethon client for an existing account."""
    telethon, _ = _load_telethon()
    account = config.telegram_account(account_name)
    if account is None:
        raise ProviderError(f"Unknown Telegram account: {account_name}")
    profile = profile_name or str(account.get("api_profile") or "personal")
    api_id, api_hash = api_credentials(config, profile)
    session = session_path or config.telegram_session_path(account_name)
    ensure_private_dir(session.parent)
    return telethon.TelegramClient(
        str(session),
        api_id,
        api_hash,
        proxy=_proxy_tuple(config, source),
        timeout=config.connect_timeout,
        request_retries=max(1, config.retries),
        connection_retries=max(1, config.retries),
        auto_reconnect=True,
        receive_updates=False,
    )


def _relative_session(config: Config, session_path: Path) -> str:
    try:
        return str(session_path.relative_to(config.private_dir))
    except ValueError:
        return str(session_path)


def _harden_session(path: Path) -> None:
    for candidate in (
        path,
        Path(str(path) + "-journal"),
        Path(str(path) + "-wal"),
        Path(str(path) + "-shm"),
    ):
        try:
            if candidate.exists():
                os.chmod(candidate, 0o600)
        except OSError:  # pragma: no cover
            pass


def _account_skeleton(name: str, phone: str, profile: str) -> dict[str, Any]:
    return {
        "phone": phone,
        "api_profile": profile,
        "session": f"sessions/telegram-{slugify(name)}.session",
        "username": "",
        "user_id": 0,
        "name": "",
        "authorized_at": "",
    }


def _friendly_rpc_error(exc: BaseException, *, action: str) -> str:
    text = str(exc)
    name = type(exc).__name__
    mapping = {
        "PhoneCodeInvalidError": "The login code was rejected. Check the code and try again.",
        "PhoneCodeExpiredError": "The login code expired. Run the login again to request a new code.",
        "PhoneCodeEmptyError": "No login code was entered.",
        "PasswordHashInvalidError": "The two-step verification password was rejected.",
        "SessionPasswordNeededError": "This account has two-step verification enabled.",
        "AuthKeyUnregisteredError": "This session was revoked. Run 'vaultsync login telegram' again.",
        "SessionRevokedError": "This session was revoked. Run 'vaultsync login telegram' again.",
        "UserDeactivatedBanError": "This Telegram account has been deactivated or banned.",
        "FloodWaitError": "Telegram asked VaultSync to wait before trying again.",
        "ChatWriteForbiddenError": "This account cannot send files to the selected destination.",
        "ChannelPrivateError": "The destination channel is private or the account is not a member.",
        "UsernameNotOccupiedError": "That Telegram username does not exist.",
        "UsernameInvalidError": "That Telegram username is invalid.",
    }
    message = mapping.get(name, text or name)
    return f"{action}: {message}"


async def login_account(
    config: Config,
    *,
    account_name: str = "",
    phone: str = "",
    profile_name: str = "",
    code_prompt: Any = None,
    password_prompt: Any = None,
    force_profile: bool = False,
) -> dict[str, Any]:
    """Run the complete interactive Telegram login flow.

    Login codes and 2FA passwords are used once and never written anywhere.
    """
    telethon, errors = _load_telethon()
    accounts = config.get("telegram.accounts", {})
    if not isinstance(accounts, dict):
        accounts = {}
    existing = accounts.get(account_name) if account_name else None
    if existing is not None and not isinstance(existing, dict):
        existing = None

    if existing is not None:
        stored_profile = str(existing.get("api_profile") or "personal")
        if profile_name and profile_name != stored_profile and not force_profile:
            raise ProviderError(
                f"Account {account_name!r} already uses API profile {stored_profile!r}. "
                "Changing the profile would invalidate its session. Create a new account "
                "instead, or remove the local session first."
            )
        profile_name = stored_profile
    if not profile_name:
        profile_name = "personal"

    if existing is None:
        if not account_name:
            account_name = "personal"
        if not phone:
            phone = input("Phone number (international, e.g. +98912...): ").strip()
        phone = normalize_phone(phone)
    else:
        phone = normalize_phone(phone or str(existing.get("phone") or ""))
        account_name = account_name

    if not account_name:
        account_name = "personal"

    session_path = config.private_dir / f"sessions/telegram-{slugify(account_name)}.session"
    ensure_private_dir(session_path.parent)
    api_id, api_hash = api_credentials(config, profile_name)
    client = telethon.TelegramClient(
        str(session_path),
        api_id,
        api_hash,
        proxy=_proxy_tuple(config),
        timeout=config.connect_timeout,
        request_retries=max(1, config.retries),
        connection_retries=max(1, config.retries),
        receive_updates=False,
    )

    if code_prompt is None:
        code_prompt = lambda: input("Login code: ").strip()  # noqa: E731
    if password_prompt is None:
        password_prompt = lambda: getpass.getpass("Telegram 2FA password: ")  # noqa: E731

    try:
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            account = existing or _account_skeleton(account_name, phone, profile_name)
            account.update(
                {
                    "phone": phone,
                    "api_profile": profile_name,
                    "session": _relative_session(config, session_path),
                    "username": getattr(me, "username", "") or "",
                    "user_id": int(getattr(me, "id", 0) or 0),
                    "name": " ".join(
                        part
                        for part in [
                            getattr(me, "first_name", "") or "",
                            getattr(me, "last_name", "") or "",
                        ]
                        if part
                    ),
                    "authorized_at": utcnow_iso(),
                }
            )
            accounts[account_name] = account
            config.set("telegram.accounts", accounts)
            if not config.get("telegram.active_account"):
                config.set("telegram.active_account", account_name)
            config.save()
            _harden_session(session_path)
            return account

        try:
            sent = await client.send_code_request(phone)
        except errors.FloodWaitError as exc:
            wait = getattr(exc, "seconds", 0)
            raise ProviderError(f"Telegram FloodWait: try again in {wait} seconds.") from exc
        except Exception as exc:
            raise ProviderError(
                _friendly_rpc_error(exc, action="Could not send the login code")
            ) from exc

        print("Sending login code...")
        code = ""
        for attempt in range(3):
            code = str(code_prompt()).strip()
            if not code:
                continue
            try:
                await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
                break
            except errors.SessionPasswordNeededError:
                password = ""
                for _ in range(3):
                    password = str(password_prompt())
                    if not password:
                        continue
                    try:
                        await client.sign_in(password=password)
                        break
                    except errors.PasswordHashInvalidError:
                        print("The two-step verification password was rejected.")
                        continue
                    except errors.FloodWaitError as exc:
                        raise ProviderError(
                            f"Telegram FloodWait: try again in {getattr(exc, 'seconds', 0)} seconds."
                        ) from exc
                else:
                    raise ProviderError("Too many incorrect two-step verification passwords")
                if not password:
                    raise ProviderError("A two-step verification password is required") from None
                break
            except errors.PhoneCodeInvalidError:
                if attempt < 2:
                    print("The login code was rejected. Try again.")
                continue
            except errors.PhoneCodeExpiredError as exc:
                raise ProviderError(
                    "The login code expired. Run the login again to request a new code."
                ) from exc
            except errors.FloodWaitError as exc:
                raise ProviderError(
                    f"Telegram FloodWait: try again in {getattr(exc, 'seconds', 0)} seconds."
                ) from exc
            except Exception as exc:
                raise ProviderError(_friendly_rpc_error(exc, action="Login failed")) from exc
        else:
            raise ProviderError("Too many invalid login codes")

        if not await client.is_user_authorized():
            raise ProviderError("Telegram did not authorize this session. Try logging in again.")
        me = await client.get_me()
        account = existing or _account_skeleton(account_name, phone, profile_name)
        account.update(
            {
                "phone": phone,
                "api_profile": profile_name,
                "session": _relative_session(config, session_path),
                "username": getattr(me, "username", "") or "",
                "user_id": int(getattr(me, "id", 0) or 0),
                "name": " ".join(
                    part
                    for part in [
                        getattr(me, "first_name", "") or "",
                        getattr(me, "last_name", "") or "",
                    ]
                    if part
                ),
                "authorized_at": utcnow_iso(),
            }
        )
        accounts[account_name] = account
        config.set("telegram.accounts", accounts)
        if not config.get("telegram.active_account"):
            config.set("telegram.active_account", account_name)
        config.save()
        _harden_session(session_path)
        return account
    except (TimeoutError, ConnectionError, OSError) as exc:
        raise ProviderError(f"Network error while contacting Telegram: {exc}") from exc
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def logout_account(
    config: Config,
    account_name: str,
    *,
    remove_session: bool = False,
    remove_account: bool = False,
) -> None:
    account = config.telegram_account(account_name)
    if account is None:
        raise ProviderError(f"Unknown Telegram account: {account_name}")
    session_path = config.telegram_session_path(account_name)
    if session_path.exists():
        try:
            client = build_client(config, account_name)
            await client.connect()
            await client.log_out()
            await client.disconnect()
        except Exception:
            # Local deletion is still useful when the session is already dead.
            pass
    if remove_session or remove_account:
        for candidate in (
            session_path,
            Path(str(session_path) + "-journal"),
            Path(str(session_path) + "-wal"),
            Path(str(session_path) + "-shm"),
        ):
            candidate.unlink(missing_ok=True)
    if remove_account:
        accounts = config.get("telegram.accounts", {})
        if isinstance(accounts, dict):
            accounts.pop(account_name, None)
            config.set("telegram.accounts", accounts)
        if config.get("telegram.active_account") == account_name:
            remaining = list(accounts) if isinstance(accounts, dict) else []
            config.set("telegram.active_account", remaining[0] if remaining else "")
        config.save()


def account_rows(config: Config) -> list[dict[str, Any]]:
    accounts = config.get("telegram.accounts", {})
    if not isinstance(accounts, dict):
        return []
    rows: list[dict[str, Any]] = []
    active = config.telegram_active_account()
    for name, account in accounts.items():
        if not isinstance(account, dict):
            continue
        try:
            session = config.telegram_session_path(name)
            exists = session.exists() and session.stat().st_size > 0
        except ConfigError:
            exists = False
            session = Path()
        rows.append(
            {
                "name": name,
                "phone": mask_phone(str(account.get("phone") or "")),
                "profile": account.get("api_profile") or "personal",
                "username": account.get("username") or "",
                "session": "authorized" if exists else "missing",
                "active": name == active,
                "session_path": str(session),
            }
        )
    return rows


def destination_kind(value: str) -> str:
    raw = str(value or "").strip()
    if not raw or raw.lower() in {"me", "saved", "saved messages", "self"}:
        return "saved"
    if _INVITE_RE.match(raw):
        return "invite"
    if _PRIVATE_LINK_RE.match(raw):
        return "private-link"
    if _TME_RE.match(raw) or _TG_RE.match(raw):
        return "url"
    if re.fullmatch(r"-?\d+", raw):
        return "numeric"
    return "username"


def _entity_title(entity: Any) -> str:
    for attr in ("title", "username", "first_name"):
        value = getattr(entity, attr, None)
        if value:
            return str(value)
    return str(getattr(entity, "id", "unknown"))


async def resolve_destination(client: Any, value: str) -> Any:
    """Resolve a saved-message target, username, numeric id or t.me URL."""
    _load_telethon()
    raw = str(value or "").strip()
    if not raw or raw.lower() in {"me", "saved", "saved messages", "self"}:
        return await client.get_me()

    invite = _INVITE_RE.match(raw)
    if invite:
        from telethon.tl.functions.messages import CheckChatInviteRequest

        try:
            result = await client(CheckChatInviteRequest(invite.group("hash")))
        except Exception as exc:
            raise ProviderError(f"Cannot resolve invite link: {exc}") from exc
        chat = getattr(result, "chat", None)
        if chat is None:
            raise ProviderError(
                "This invite link points to a channel you have not joined. "
                "Join it in Telegram first, then select it from your dialogs."
            )
        return chat

    private = _PRIVATE_LINK_RE.match(raw)
    if private:
        chat_id = int(private.group("chat"))
        for candidate in (-1000000000000 - chat_id, -chat_id, chat_id):
            try:
                return await client.get_entity(candidate)
            except Exception:
                continue
        return await _resolve_from_dialogs(client, -chat_id)

    url = _TME_RE.match(raw) or _TG_RE.match(raw)
    if url:
        value_part = url.group("path") if "path" in url.groupdict() else url.group("domain")
        value_part = value_part.split("?", 1)[0].strip("/")
        if value_part.startswith("+") or value_part.startswith("joinchat/"):
            return await resolve_destination(client, f"https://t.me/{value_part}")
        raw = value_part

    if re.fullmatch(r"-?\d+", raw):
        number = int(raw)
        try:
            return await client.get_entity(number)
        except Exception:
            return await _resolve_from_dialogs(client, number)

    username = raw.lstrip("@")
    try:
        return await client.get_entity(username)
    except Exception as exc:
        raise ProviderError(
            f"Cannot resolve Telegram destination {raw!r}. "
            "Check the username, or select the chat from your dialogs."
        ) from exc


async def _resolve_from_dialogs(client: Any, wanted: int) -> Any:
    wanted_variants = {wanted, -wanted, -1000000000000 - abs(wanted)}
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        entity_id = int(getattr(entity, "id", 0) or 0)
        if entity_id in wanted_variants or -entity_id in wanted_variants:
            return entity
    raise ProviderError(
        "Numeric Telegram id could not be resolved from your dialogs. "
        "Telegram requires an access hash; open the chat in Telegram or select it "
        "from 'Select from my chats'."
    )


async def fetch_dialogs(
    config: Config,
    account_name: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    client = build_client(config, account_name)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise ProviderError("Telegram session is not authorized")
        rows: list[dict[str, Any]] = []
        async for dialog in client.iter_dialogs(limit=limit):
            entity = dialog.entity
            username = getattr(entity, "username", None)
            if getattr(entity, "bot", False):
                continue
            if getattr(entity, "is_user", False):
                kind = "user"
            elif getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False):
                kind = "group"
            elif getattr(entity, "broadcast", False):
                kind = "channel"
            else:
                kind = "group"
            rows.append(
                {
                    "id": int(getattr(entity, "id", 0) or 0),
                    "title": dialog.name or _entity_title(entity),
                    "username": username or "",
                    "kind": kind,
                    "value": f"@{username}" if username else str(getattr(entity, "id", 0)),
                }
            )
        return rows
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def validate_destination(
    config: Config,
    account_name: str,
    destination: str,
) -> tuple[bool, str]:
    """Resolve and read-check a destination before saving it."""
    client = build_client(config, account_name)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return False, "Telegram session is not authorized"
        entity = await resolve_destination(client, destination)
        await client.get_messages(entity, limit=1)
        return True, _entity_title(entity)
    except Exception as exc:
        return False, _friendly_rpc_error(exc, action="Destination check failed")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def profile_rows(config: Config) -> list[dict[str, Any]]:
    profiles = config.get("telegram.api_profiles", {})
    if not isinstance(profiles, dict):
        return []
    rows: list[dict[str, Any]] = []
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        try:
            api_id = int(profile.get("api_id") or 0)
        except (TypeError, ValueError):
            api_id = 0
        rows.append(
            {
                "name": name,
                "label": profile.get("label") or name,
                "api_id": api_id,
                "api_hash_set": bool(profile.get("api_hash")),
                "configured": api_id > 0 and bool(profile.get("api_hash")),
            }
        )
    return rows


class TelegramProvider(BaseProvider):
    type = "telegram"
    display_name = "Telegram"

    def __init__(self, source: dict[str, Any], config: Config, console: Any = None):
        super().__init__(source, config, console)
        self._client: Any = None
        self._entity: Any = None
        self._account_name = str(source.get("account") or config.telegram_active_account())
        self.destination = str(source.get("destination") or "me")

    @property
    def account(self) -> dict[str, Any]:
        account = self.config.telegram_account(self._account_name)
        if account is None:
            raise ProviderError(
                f"Telegram source {self.name!r} references unknown account "
                f"{self._account_name!r}. Run 'vaultsync login telegram'."
            )
        return account

    async def _connect(self) -> Any:
        if self._client is not None:
            return self._client
        _load_telethon()
        session = self.config.telegram_session_path(self._account_name)
        if not session.exists() or session.stat().st_size == 0:
            raise ProviderError(
                f"No saved Telegram session for {self._account_name!r}. "
                f"Run: vaultsync login telegram --account {self._account_name}"
            )
        client = build_client(
            self.config,
            self._account_name,
            source=self.source,
            session_path=session,
        )
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                raise ProviderError(
                    f"Telegram session for {self._account_name!r} is expired or revoked. "
                    f"Run: vaultsync login telegram --account {self._account_name}"
                )
        except Exception:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise
        self._client = client
        return client

    async def _target(self) -> Any:
        if self._entity is not None:
            return self._entity
        client = await self._connect()
        self._entity = await resolve_destination(client, self.destination)
        return self._entity

    async def check(self) -> ProviderCheck:
        try:
            client = await self._connect()
            me = await client.get_me()
            entity = await self._target()
            await client.get_messages(entity, limit=1)
            username = getattr(me, "username", None)
            identity = f"@{username}" if username else str(getattr(me, "id", ""))
            return ProviderCheck(
                True,
                f"Authorized as {identity}; destination: {_entity_title(entity)}",
            )
        except ProviderUnavailable as exc:
            return ProviderCheck(False, str(exc))
        except Exception as exc:
            return ProviderCheck(False, _friendly_rpc_error(exc, action="Telegram check failed"))

    def _message_to_archive(self, message: Any) -> RemoteArchive | None:
        caption = getattr(message, "message", "") or ""
        parsed = parse_caption(caption, self.config.repository_id)
        if parsed is None:
            return None
        document = getattr(message, "document", None)
        if document is None:
            return None
        filename = ""
        try:
            filename = message.file.name or ""
        except Exception:
            filename = ""
        if not filename:
            for attribute in getattr(document, "attributes", []) or []:
                name = getattr(attribute, "file_name", None)
                if name:
                    filename = str(name)
                    break
        if not filename:
            filename = f"telegram-{message.id}.zip"
        date = getattr(message, "date", None)
        created = date.astimezone(UTC).isoformat() if isinstance(date, datetime) else utcnow_iso()
        size = None
        try:
            size = int(message.file.size) if message.file and message.file.size else None
        except Exception:
            size = None
        return RemoteArchive(
            source_name=self.name,
            provider=self.type,
            remote_id=str(message.id),
            device_id=parsed["device"],
            filename=filename,
            created_at=created,
            size=size,
            caption=caption,
            raw=message,
        )

    async def list_archives(self) -> list[RemoteArchive]:
        client = await self._connect()
        entity = await self._target()
        found: dict[str, RemoteArchive] = {}
        search_limit = int(self.source.get("search_limit") or 2000)
        scan_limit = int(self.source.get("scan_limit") or 5000)

        async def consume(iterator: Any, limit: int) -> int:
            count = 0
            async for message in iterator:
                count += 1
                if count > limit:
                    break
                archive = self._message_to_archive(message)
                if archive is not None:
                    found.setdefault(archive.remote_id, archive)
            return count

        try:
            await consume(
                client.iter_messages(entity, search=CAPTION_HEADER, limit=search_limit),
                search_limit,
            )
        except Exception:
            # Some chat types do not support server-side search. Fall back to
            # an ordinary history scan below.
            pass

        if not found:
            try:
                await consume(client.iter_messages(entity, limit=scan_limit), scan_limit)
            except Exception as exc:
                raise ProviderError(
                    _friendly_rpc_error(exc, action="Cannot read Telegram history")
                ) from exc

        return sorted(found.values(), key=lambda item: item.sort_key(), reverse=True)

    async def download(
        self,
        archive: RemoteArchive,
        destination: Path,
        progress: ProgressCallback | None = None,
    ) -> None:
        client = await self._connect()
        entity = await self._target()
        message = archive.raw
        if message is None:
            try:
                message = await client.get_messages(entity, ids=int(archive.remote_id))
            except Exception as exc:
                raise ProviderError(f"Cannot fetch Telegram message: {exc}") from exc
        if message is None:
            raise ProviderError("The Telegram archive message was deleted")
        destination.parent.mkdir(parents=True, exist_ok=True)
        callback = (lambda done, total: progress(done, total)) if progress else None
        try:
            result = await client.download_media(
                message,
                file=str(destination),
                progress_callback=callback,
            )
        except Exception as exc:
            raise ProviderError(
                _friendly_rpc_error(exc, action="Telegram download failed")
            ) from exc
        if not result or not destination.exists() or destination.stat().st_size == 0:
            raise ProviderError("Telegram returned an empty or missing archive file")

    async def upload(
        self,
        archive_path: Path,
        manifest: Any,
        progress: ProgressCallback | None = None,
    ) -> str:
        client = await self._connect()
        entity = await self._target()
        caption = caption_for(manifest)
        callback = (lambda done, total: progress(done, total)) if progress else None
        try:
            message = await client.send_file(
                entity,
                str(archive_path),
                caption=caption,
                force_document=True,
                progress_callback=callback,
            )
        except Exception as exc:
            raise ProviderError(_friendly_rpc_error(exc, action="Telegram upload failed")) from exc
        return f"message:{getattr(message, 'id', 'unknown')}"

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None
            self._entity = None
