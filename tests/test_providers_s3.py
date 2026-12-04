"""S3 provider tests using a deterministic in-memory Boto3 client."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from vaultsync.archive import create_archive
from vaultsync.git import Git
from vaultsync.providers.s3 import S3Provider, object_url

from tests.helpers import make_config, write_file


class _Paginator:
    def __init__(self, client: FakeS3):
        self.client = client

    def paginate(self, **kwargs: Any):
        prefix = str(kwargs.get("Prefix", ""))
        contents = []
        for key, (data, _metadata) in self.client.objects.items():
            if key.startswith(prefix):
                contents.append(
                    {
                        "Key": key,
                        "Size": len(data),
                        "LastModified": datetime.now(UTC),
                    }
                )
        yield {"Contents": contents}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.head_bucket_error = False

    def head_bucket(self, Bucket: str) -> dict[str, Any]:
        if self.head_bucket_error:
            raise RuntimeError("bucket unavailable")
        return {}

    def get_paginator(self, name: str) -> _Paginator:
        assert name == "list_objects_v2"
        return _Paginator(self)

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise RuntimeError("404 NoSuchKey")
        data, metadata = self.objects[Key]
        return {"Metadata": metadata, "ContentLength": len(data)}

    def download_file(self, bucket: str, key: str, destination: str, **kwargs: Any) -> None:
        data, _ = self.objects[key]
        Path(destination).write_bytes(data)
        callback = kwargs.get("Callback")
        if callback:
            callback(len(data))

    def upload_file(
        self,
        source: str,
        bucket: str,
        key: str,
        **kwargs: Any,
    ) -> None:
        data = Path(source).read_bytes()
        metadata = dict((kwargs.get("ExtraArgs") or {}).get("Metadata") or {})
        self.objects[key] = (data, metadata)
        callback = kwargs.get("Callback")
        if callback:
            callback(len(data))


@pytest.fixture
def s3_config(tmp_path: Path):
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "hello s3")
    git = Git(config.vault)
    assert git.commit_all("s3")
    return config


async def test_s3_upload_list_download(s3_config, tmp_path: Path) -> None:
    client = FakeS3()
    provider = S3Provider(s3_config.data["sources"][0], s3_config, client=client)
    check = await provider.check()
    assert check.ok

    created = create_archive(Git(s3_config.vault), s3_config, "correct horse battery staple")
    key = await provider.upload(created.path, created.manifest)
    assert key == (f"vaultsync/{s3_config.repository_id}/desktop/{created.path.name}")
    assert key in client.objects

    archives = await provider.list_archives()
    assert len(archives) == 1
    archive = archives[0]
    assert archive.device_id == "desktop"
    assert archive.commit == created.manifest.commit
    assert archive.filename == created.path.name
    assert archive.created_at == created.manifest.created_at

    destination = tmp_path / "downloaded.zip"
    await provider.download(archive, destination)
    assert destination.read_bytes() == created.path.read_bytes()


async def test_s3_upload_is_immutable(s3_config) -> None:
    client = FakeS3()
    provider = S3Provider(s3_config.data["sources"][0], s3_config, client=client)
    created = create_archive(Git(s3_config.vault), s3_config, "correct horse battery staple")
    first = await provider.upload(created.path, created.manifest)
    second = await provider.upload(created.path, created.manifest)
    assert first != second
    assert second.endswith("-1.zip")
    assert len(client.objects) == 2


async def test_s3_check_failure(s3_config) -> None:
    client = FakeS3()
    client.head_bucket_error = True
    provider = S3Provider(s3_config.data["sources"][0], s3_config, client=client)
    check = await provider.check()
    assert not check.ok
    assert "S3 check failed" in check.message


async def test_s3_missing_bucket() -> None:
    from vaultsync.config import Config

    config = Config()
    provider = S3Provider({"name": "x", "type": "s3", "bucket": ""}, config)
    with pytest.raises(Exception):
        await provider.list_archives()


def test_object_url() -> None:
    assert object_url({"bucket": "b", "endpoint_url": "https://s3.example"}, "k") == (
        "https://s3.example/b/k"
    )
    assert object_url({"bucket": "b"}, "k") == "s3://b/k"
