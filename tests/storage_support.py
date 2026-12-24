"""Object storage for tests: real RustFS, but only buckets ending in -test.

Tests write and delete objects; the suffix keeps them away from the real
buckets on the same server, whatever the environment says.
"""

from collections.abc import AsyncIterator, Mapping

import boto3

from cloud.core import storage
from cloud.core.config import Secret, StorageConfig, load_storage_config

TEST_BUCKET_SUFFIX = "-test"


def storage_config_for_tests(environ: Mapping[str, str]) -> StorageConfig:
    # Development rules: the dev server is plain http on the private network.
    return load_storage_config({**environ, "CLOUD_ENV": "development"})


def storage_for_tests(config: StorageConfig) -> storage.Storage:
    # The suffix is fixed here, not read from the environment: no setting
    # can point a test at a real bucket.
    return storage.create_storage(config, bucket_suffix=TEST_BUCKET_SUFFIX)


def storage_nowhere() -> storage.Storage:
    """For an app whose test never stores anything: a client is made, but
    nothing ever connects to this address (a closed port on localhost)."""
    config = StorageConfig(
        endpoint="http://127.0.0.1:9",
        access_key=Secret("not-a-key"),
        secret_key=Secret("not-a-key"),
    )
    return storage.create_storage(config, bucket_suffix=TEST_BUCKET_SUFFIX)


def create_test_buckets(config: StorageConfig) -> None:
    """The app never creates buckets (they exist, made by an admin); tests
    make their own, once."""
    client = boto3.client(
        "s3",
        endpoint_url=config.endpoint,
        aws_access_key_id=config.access_key.reveal(),
        aws_secret_access_key=config.secret_key.reveal(),
        region_name=storage.REGION,
    )
    existing = {b["Name"] for b in client.list_buckets()["Buckets"]}
    for bucket in storage.Bucket:
        name = f"{bucket.value}{TEST_BUCKET_SUFFIX}"
        if name not in existing:
            client.create_bucket(Bucket=name)


async def chunks_of(data: bytes, size: int = 64 * 1024) -> AsyncIterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


async def read_all(stream: storage.ObjectStream) -> bytes:
    parts = [chunk async for chunk in stream]
    return b"".join(parts)
