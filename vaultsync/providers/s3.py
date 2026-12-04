"""S3 and S3-compatible object storage provider (Boto3)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ..archive import parse_archive_filename
from ..config import Config
from ..util import utcnow_iso
from . import (
    BaseProvider,
    ProgressCallback,
    ProviderCheck,
    ProviderError,
    ProviderUnavailable,
    RemoteArchive,
)

_METADATA_KEYS = (
    "vaultsync-repository-id",
    "vaultsync-device",
    "vaultsync-commit",
    "vaultsync-created-at",
    "vaultsync-format",
)


def boto3_available() -> bool:
    try:
        import boto3  # noqa: F401
        import botocore  # noqa: F401
    except ImportError:
        return False
    return True


def _load_boto3() -> tuple[Any, Any, Any]:
    try:
        import boto3
        import botocore
        from botocore.config import Config as BotoConfig
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise ProviderUnavailable("Boto3 is not installed. Run: pip install vaultsync") from exc
    return boto3, botocore, BotoConfig


def _prefix(value: str) -> str:
    text = str(value or "").strip().lstrip("/")
    if not text:
        return "vaultsync/"
    return text if text.endswith("/") else text + "/"


class S3Provider(BaseProvider):
    type = "s3"
    display_name = "S3"

    def __init__(
        self,
        source: dict[str, Any],
        config: Config,
        console: Any = None,
        *,
        client: Any = None,
    ):
        super().__init__(source, config, console)
        self._client = client
        self._bucket = str(self.source.get("bucket") or "")
        self._prefix = _prefix(str(self.source.get("prefix") or "vaultsync/"))
        self._repository_id = config.repository_id

    # ------------------------------------------------------------------ client

    def _build_client(self) -> Any:
        boto3, _, BotoConfig = _load_boto3()
        session_kwargs: dict[str, Any] = {}
        profile = str(self.source.get("profile") or "")
        access_key = str(self.source.get("access_key_id") or "")
        secret_key = str(self.source.get("secret_access_key") or "")
        session_token = str(self.source.get("session_token") or "")
        if profile:
            session_kwargs["profile_name"] = profile
        if access_key:
            session_kwargs["aws_access_key_id"] = access_key
        if secret_key:
            session_kwargs["aws_secret_access_key"] = secret_key
        if session_token:
            session_kwargs["aws_session_token"] = session_token
        try:
            session = boto3.Session(**session_kwargs)
        except Exception as exc:
            raise ProviderError(f"Cannot load AWS credentials: {exc}") from exc

        addressing = str(self.source.get("addressing_style") or "path")
        if addressing not in {"path", "virtual", "auto"}:
            addressing = "path"
        config_kwargs: dict[str, Any] = {
            "connect_timeout": self.config.connect_timeout,
            "read_timeout": max(30, self.config.connect_timeout * 4),
            "retries": {"max_attempts": max(1, self.config.retries), "mode": "standard"},
            "s3": {"addressing_style": addressing},
        }
        proxy = self.config.proxy_for(self.source)
        if proxy:
            if proxy["type"] != "http":
                raise ProviderError(
                    "Boto3 supports HTTP/HTTPS proxies. For S3, configure an HTTP proxy "
                    "or connect directly."
                )
            auth = ""
            if proxy.get("username"):
                auth = f"{proxy['username']}:{proxy.get('password', '')}@"
            url = f"http://{auth}{proxy['host']}:{proxy['port']}"
            config_kwargs["proxies"] = {"http": url, "https": url}
        boto_config = BotoConfig(**config_kwargs)

        verify: Any = bool(self.source.get("verify_ssl", True))
        ca_bundle = str(self.source.get("ca_bundle") or "")
        if ca_bundle:
            verify = str(Path(ca_bundle).expanduser())
        endpoint = str(self.source.get("endpoint_url") or "").strip() or None
        region = str(self.source.get("region") or "").strip() or None
        try:
            return session.client(
                "s3",
                endpoint_url=endpoint,
                region_name=region,
                verify=verify,
                config=boto_config,
            )
        except Exception as exc:
            raise ProviderError(f"Cannot create S3 client: {exc}") from exc

    def client(self) -> Any:
        if self._client is None:
            if not self._bucket:
                raise ProviderError(f"S3 source {self.name!r} has no bucket configured")
            self._client = self._build_client()
        return self._client

    def _error(self, exc: BaseException, action: str) -> ProviderError:
        _, botocore, _ = _load_boto3()
        code = ""
        message = str(exc)
        if isinstance(exc, botocore.exceptions.ClientError):
            error = exc.response.get("Error", {})
            code = str(error.get("Code", ""))
            message = str(error.get("Message", message))
        mapping = {
            "NoSuchBucket": "The bucket does not exist",
            "AccessDenied": "Access denied (check the bucket policy and credentials)",
            "InvalidAccessKeyId": "The access key id is invalid",
            "SignatureDoesNotMatch": "The secret access key is incorrect",
            "ExpiredToken": "The session token has expired",
            "InvalidToken": "The session token is invalid",
            "NoSuchKey": "The object no longer exists",
            "PermanentRedirect": "The endpoint or region is incorrect",
        }
        detail = mapping.get(code, message)
        return ProviderError(
            f"{action}: {detail}" + (f" [{code}]" if code and code not in mapping else "")
        )

    # ------------------------------------------------------------------ keys

    def _base_prefix(self) -> str:
        if not self._repository_id:
            raise ProviderError("Local repository id is not configured")
        return f"{self._prefix}{self._repository_id}/"

    def _key_for(self, device: str, filename: str) -> str:
        return f"{self._base_prefix()}{device}/{filename}"

    def _parse_key(self, key: str) -> tuple[str, str] | None:
        base = self._base_prefix()
        if not key.startswith(base):
            return None
        rest = key[len(base) :]
        parts = rest.split("/")
        if len(parts) != 2:
            return None
        device, filename = parts
        if not filename.endswith(".zip"):
            return None
        if parse_archive_filename(filename) is None:
            return None
        return device, filename

    # ------------------------------------------------------------------ provider

    async def check(self) -> ProviderCheck:
        def _check() -> ProviderCheck:
            try:
                client = self.client()
                try:
                    client.head_bucket(Bucket=self._bucket)
                except Exception as exc:
                    _, botocore, _ = _load_boto3()
                    if isinstance(exc, botocore.exceptions.ClientError):
                        code = str(exc.response.get("Error", {}).get("Code", ""))
                        if code not in {"403", "AccessDenied"}:
                            raise
                    # Some S3-compatible servers deny HeadBucket but allow listing.
                    client.list_objects_v2(Bucket=self._bucket, MaxKeys=1, Prefix=self._prefix)
                return ProviderCheck(
                    True,
                    f"Bucket {self._bucket!r} is reachable",
                    detail=f"prefix: {self._prefix}",
                )
            except ProviderUnavailable as exc:
                return ProviderCheck(False, str(exc))
            except Exception as exc:
                return ProviderCheck(False, str(self._error(exc, "S3 check failed")))

        return await asyncio.to_thread(_check)

    async def list_archives(self) -> list[RemoteArchive]:
        def _list() -> list[RemoteArchive]:
            client = self.client()
            base = self._base_prefix()
            candidates: dict[str, dict[str, Any]] = {}
            try:
                paginator = client.get_paginator("list_objects_v2")
                for page in paginator.paginate(
                    Bucket=self._bucket,
                    Prefix=base,
                    PaginationConfig={"PageSize": 1000},
                ):
                    for item in page.get("Contents", []) or []:
                        key = str(item.get("Key", ""))
                        parsed = self._parse_key(key)
                        if parsed is None:
                            continue
                        device, filename = parsed
                        stamp = item.get("LastModified")
                        sort_stamp = stamp.isoformat() if stamp else ""
                        current = candidates.get(device)
                        if current is None or sort_stamp > current["sort_stamp"]:
                            candidates[device] = {
                                "key": key,
                                "device": device,
                                "filename": filename,
                                "size": int(item.get("Size", 0) or 0),
                                "sort_stamp": sort_stamp,
                            }
            except Exception as exc:
                raise self._error(exc, "S3 listing failed") from exc

            archives: list[RemoteArchive] = []
            for candidate in candidates.values():
                metadata: dict[str, str] = {}
                try:
                    head = client.head_object(Bucket=self._bucket, Key=candidate["key"])
                    metadata = {
                        str(k).lower(): str(v) for k, v in (head.get("Metadata") or {}).items()
                    }
                except Exception:
                    pass
                archives.append(
                    RemoteArchive(
                        source_name=self.name,
                        provider=self.type,
                        remote_id=candidate["key"],
                        device_id=metadata.get("vaultsync-device") or candidate["device"],
                        filename=candidate["filename"],
                        commit=metadata.get("vaultsync-commit", ""),
                        created_at=metadata.get("vaultsync-created-at")
                        or candidate["sort_stamp"]
                        or utcnow_iso(),
                        size=candidate["size"],
                        caption="",
                        raw=candidate["key"],
                    )
                )
            return sorted(archives, key=lambda item: item.sort_key(), reverse=True)

        return await asyncio.to_thread(_list)

    async def download(
        self,
        archive: RemoteArchive,
        destination: Path,
        progress: ProgressCallback | None = None,
    ) -> None:
        key = str(archive.raw or archive.remote_id)
        total = archive.size

        def _callback(transferred: int) -> None:
            if progress:
                progress(transferred, total)

        def _download() -> None:
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.client().download_file(
                    self._bucket,
                    key,
                    str(destination),
                    Callback=_callback if progress else None,
                )
            except Exception as exc:
                raise self._error(exc, "S3 download failed") from exc
            if not destination.exists() or destination.stat().st_size == 0:
                raise ProviderError("S3 returned an empty or missing archive file")

        await asyncio.to_thread(_download)

    async def upload(
        self,
        archive_path: Path,
        manifest: Any,
        progress: ProgressCallback | None = None,
    ) -> str:
        from boto3.s3.transfer import TransferConfig

        device = manifest.device_id
        filename = archive_path.name
        base_key = self._key_for(device, filename)
        key = base_key

        def _upload() -> str:
            client = self.client()
            nonlocal key
            # Keep every published archive immutable. If the exact key already
            # exists (for example a retry in the same second), add a suffix.
            counter = 1
            while True:
                try:
                    client.head_object(Bucket=self._bucket, Key=key)
                except Exception as exc:
                    _, botocore, _ = _load_boto3()
                    if isinstance(exc, botocore.exceptions.ClientError):
                        code = str(exc.response.get("Error", {}).get("Code", ""))
                        if code in {"404", "NoSuchKey", "NotFound"}:
                            break
                        raise self._error(exc, "S3 upload check failed") from exc
                    break
                key = base_key.replace(".zip", f"-{counter}.zip")
                counter += 1

            total = archive_path.stat().st_size
            transferred = 0

            def _callback(chunk: int) -> None:
                nonlocal transferred
                transferred += chunk
                if progress:
                    progress(min(transferred, total), total)

            metadata = {
                "vaultsync-repository-id": manifest.repository_id,
                "vaultsync-device": manifest.device_id,
                "vaultsync-commit": manifest.commit,
                "vaultsync-created-at": manifest.created_at,
                "vaultsync-format": str(manifest.format_version),
            }
            transfer = TransferConfig(
                multipart_threshold=8 * 1024 * 1024,
                multipart_chunksize=8 * 1024 * 1024,
                max_concurrency=4,
                use_threads=True,
            )
            try:
                client.upload_file(
                    str(archive_path),
                    self._bucket,
                    key,
                    ExtraArgs={"Metadata": metadata, "ContentType": "application/zip"},
                    Config=transfer,
                    Callback=_callback if progress else None,
                )
            except Exception as exc:
                raise self._error(exc, "S3 upload failed") from exc
            return key

        return await asyncio.to_thread(_upload)

    async def close(self) -> None:
        return None


def object_url(source: dict[str, Any], key: str) -> str:
    """A human-readable object reference for diagnostics (never a public URL)."""
    endpoint = str(source.get("endpoint_url") or "").rstrip("/")
    bucket = str(source.get("bucket") or "")
    if endpoint:
        return f"{endpoint}/{bucket}/{key}"
    return f"s3://{bucket}/{key}"
