"""Object storage against a real RustFS, in buckets that end in -test."""

import hashlib
import os
import secrets
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from cloud.core import storage
from cloud.core.config import ConfigError, Secret, StorageConfig
from cloud.core.storage import Bucket, Storage
from storage_support import (
    chunks_of,
    create_test_buckets,
    read_all,
    storage_config_for_tests,
    storage_for_tests,
)

# Every test here is async.
pytestmark = pytest.mark.asyncio

MAX = 1024 * 1024


@pytest.fixture(scope="session")
def config() -> StorageConfig:
    # Fail, never skip: a skipped storage test looks green while testing nothing.
    try:
        config = storage_config_for_tests(os.environ)
    except ConfigError as error:
        pytest.fail(f"{error} (see .env.example)")
    create_test_buckets(config)
    return config


@pytest_asyncio.fixture
async def store(config: StorageConfig) -> AsyncIterator[Storage]:
    yield storage_for_tests(config)


async def test_what_is_put_comes_back(store: Storage) -> None:
    key = uuid.uuid7()
    data = secrets.token_bytes(200_000)

    stored = await store.put(Bucket.DRIVE, key, chunks_of(data), max_size=MAX)

    assert stored == storage.StoredObject(len(data), hashlib.sha256(data).hexdigest())
    stream = await store.open(Bucket.DRIVE, key)
    assert stream.size == len(data)
    assert await read_all(stream) == data


async def test_an_empty_object_is_fine(store: Storage) -> None:
    key = uuid.uuid7()

    stored = await store.put(Bucket.PHOTOS, key, chunks_of(b""), max_size=MAX)

    assert stored.size == 0
    assert await read_all(await store.open(Bucket.PHOTOS, key)) == b""


async def test_a_large_object_goes_up_in_parts(store: Storage) -> None:
    # Above boto3's multipart threshold (8 MiB): RustFS must accept that too.
    key = uuid.uuid7()
    data = secrets.token_bytes(9 * 1024 * 1024)

    stored = await store.put(
        Bucket.DRIVE, key, chunks_of(data, 1024 * 1024), max_size=10 * 1024 * 1024
    )

    assert stored.sha256 == hashlib.sha256(data).hexdigest()
    assert await read_all(await store.open(Bucket.DRIVE, key)) == data
    await store.delete(Bucket.DRIVE, key)


async def test_too_large_is_refused_and_nothing_is_stored(store: Storage) -> None:
    key = uuid.uuid7()

    with pytest.raises(storage.ObjectTooLargeError):
        await store.put(Bucket.DRIVE, key, chunks_of(b"x" * 101), max_size=100)

    assert not await store.exists(Bucket.DRIVE, key)


async def test_exactly_the_maximum_is_allowed(store: Storage) -> None:
    key = uuid.uuid7()

    stored = await store.put(Bucket.DRIVE, key, chunks_of(b"x" * 100), max_size=100)

    assert stored.size == 100


async def test_a_missing_object_is_not_found(store: Storage) -> None:
    key = uuid.uuid7()

    assert not await store.exists(Bucket.DRIVE, key)
    with pytest.raises(storage.ObjectNotFoundError):
        await store.open(Bucket.DRIVE, key)


async def test_delete_removes_and_may_be_repeated(store: Storage) -> None:
    key = uuid.uuid7()
    await store.put(Bucket.DRIVE, key, chunks_of(b"data"), max_size=MAX)
    assert await store.exists(Bucket.DRIVE, key)

    await store.delete(Bucket.DRIVE, key)
    await store.delete(Bucket.DRIVE, key)  # already gone: no error

    assert not await store.exists(Bucket.DRIVE, key)


async def test_buckets_are_separate(store: Storage) -> None:
    key = uuid.uuid7()
    await store.put(Bucket.DRIVE, key, chunks_of(b"data"), max_size=MAX)

    assert not await store.exists(Bucket.PHOTOS, key)


async def test_a_stream_can_be_closed_unread(store: Storage) -> None:
    key = uuid.uuid7()
    await store.put(Bucket.DRIVE, key, chunks_of(b"data"), max_size=MAX)

    stream = await store.open(Bucket.DRIVE, key)
    await stream.close()


# --- misuse ------------------------------------------------------------------


@pytest.mark.parametrize("key", ["../../etc/passwd", "notes/a.txt", 42])
async def test_a_key_is_always_a_uuid(store: Storage, key: object) -> None:
    # Keys come from the server, never from a user's path or file name.
    with pytest.raises(TypeError):
        await store.exists(Bucket.DRIVE, key)  # type: ignore[arg-type]  # misuse on purpose


async def test_a_bucket_is_always_one_of_ours(store: Storage) -> None:
    with pytest.raises(TypeError):
        await store.exists("drive", uuid.uuid7())  # type: ignore[arg-type]  # misuse on purpose


async def test_the_maximum_must_be_positive(store: Storage) -> None:
    with pytest.raises(ValueError, match="max_size"):
        await store.put(Bucket.DRIVE, uuid.uuid7(), chunks_of(b""), max_size=0)


async def test_wrong_credentials_fail_without_details(config: StorageConfig) -> None:
    wrong = StorageConfig(
        endpoint=config.endpoint,
        access_key=config.access_key,
        secret_key=Secret("not-the-secret-key"),
    )
    store = storage_for_tests(wrong)

    with pytest.raises(storage.StorageError) as error:
        await store.exists(Bucket.DRIVE, uuid.uuid7())

    # Nothing from the server's answer or the request reaches the caller.
    assert str(error.value) == "object storage failed"
    assert error.value.__cause__ is None


async def test_an_unreachable_server_fails_without_details(
    config: StorageConfig,
) -> None:
    # Port 1 on loopback: refused at once, so the retries take no time.
    down = StorageConfig(
        endpoint="http://127.0.0.1:1",
        access_key=config.access_key,
        secret_key=config.secret_key,
    )
    store = storage_for_tests(down)

    with pytest.raises(storage.StorageError) as error:
        await store.exists(Bucket.DRIVE, uuid.uuid7())

    assert str(error.value) == "object storage failed"
    assert error.value.__cause__ is None
