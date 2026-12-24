"""Object storage: the S3 API of RustFS, behind a small interface.

A key is always a UUID that the server chose, and a bucket always one of a
fixed list: a user's path or file name can never become a location here.
Names, owners and types belong in the database of the module that stores
the object.

Data passes through the app rather than via presigned URLs: RustFS is not
reachable from the internet, and so every read can be authorized (and
audited) by the module that asks for it.

boto3 is synchronous, so each call runs in a thread. Its client is
thread-safe (its "resource" objects are not, and are not used).
"""

import asyncio
import hashlib
import logging
import tempfile
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from cloud.core.config import StorageConfig

logger = logging.getLogger("cloud.storage")

# SigV4 signs with a region; RustFS accepts any, this is the usual one.
REGION = "us-east-1"
# An upload is kept in memory up to this size, then on disk: the size limit
# and the hash are checked before anything reaches the storage server.
SPOOL_IN_MEMORY = 8 * 1024 * 1024
READ_CHUNK = 64 * 1024
NOT_FOUND = frozenset({"404", "NoSuchKey", "NotFound"})


class Bucket(StrEnum):
    # Only buckets a phase 1 module will use; they are made by an admin.
    DRIVE = "drive"
    PHOTOS = "photos"
    NOTES = "notes"  # attachments of notes (ADR-0006, N5)


class StorageError(Exception):
    """Object storage failed. Deliberately without details: the server's
    answer may name buckets, keys or the request."""


class ObjectNotFoundError(StorageError):
    pass


class ObjectTooLargeError(StorageError):
    pass


@dataclass(frozen=True, slots=True)
class StoredObject:
    size: int
    sha256: str  # hex; lets a client check what it synced (ADR-0002)


class ObjectStream:
    """An object being read, chunk by chunk; closed when fully read.

    Close it yourself when stopping early, or the connection stays open.
    """

    # The body is botocore's StreamingBody: boto3 has no type information.
    def __init__(self, body: Any, size: int) -> None:
        self._body = body
        self.size = size

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks()

    async def _chunks(self) -> AsyncIterator[bytes]:
        try:
            while chunk := await _in_thread(lambda: bytes(self._body.read(READ_CHUNK))):
                yield chunk
        finally:
            await self.close()

    async def close(self) -> None:
        await asyncio.to_thread(self._body.close)


def create_storage(config: StorageConfig, *, bucket_suffix: str = "") -> Storage:
    """The app's storage. `bucket_suffix` is for tests only ("-test")."""
    client = boto3.client(
        "s3",
        endpoint_url=config.endpoint,
        aws_access_key_id=config.access_key.reveal(),
        aws_secret_access_key=config.secret_key.reveal(),
        region_name=REGION,
        config=BotoConfig(
            signature_version="s3v4",
            # Bucket in the path, not in the host name: no DNS per bucket.
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=60,
            retries={"mode": "standard", "max_attempts": 3},
        ),
    )
    return Storage(client, bucket_suffix=bucket_suffix)


class Storage:
    # The client is a boto3 S3 client; boto3 has no type information, so
    # every result is converted to a plain type right where it is read.
    def __init__(self, client: Any, *, bucket_suffix: str = "") -> None:
        self._client = client
        self._suffix = bucket_suffix

    async def put(
        self,
        bucket: Bucket,
        key: uuid.UUID,
        chunks: AsyncIterable[bytes],
        *,
        max_size: int,
    ) -> StoredObject:
        """Store all chunks as one object, refusing more than `max_size` bytes."""
        name, object_key = self._location(bucket, key)
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        digest = hashlib.sha256()
        size = 0
        with tempfile.SpooledTemporaryFile(max_size=SPOOL_IN_MEMORY) as spool:
            async for chunk in chunks:
                size += len(chunk)
                if size > max_size:
                    raise ObjectTooLargeError("object too large")
                digest.update(chunk)
                spool.write(chunk)
            spool.seek(0)
            # upload_fileobj sends a large object in parts by itself.
            await _in_thread(
                lambda: self._client.upload_fileobj(spool, name, object_key)
            )
        return StoredObject(size, digest.hexdigest())

    async def open(self, bucket: Bucket, key: uuid.UUID) -> ObjectStream:
        name, object_key = self._location(bucket, key)
        response = await _in_thread(
            lambda: self._client.get_object(Bucket=name, Key=object_key)
        )
        return ObjectStream(response["Body"], int(response["ContentLength"]))

    async def exists(self, bucket: Bucket, key: uuid.UUID) -> bool:
        name, object_key = self._location(bucket, key)
        try:
            await _in_thread(
                lambda: self._client.head_object(Bucket=name, Key=object_key)
            )
        except ObjectNotFoundError:
            return False
        return True

    async def delete(self, bucket: Bucket, key: uuid.UUID) -> None:
        """Remove the object; an object that is already gone is no error."""
        name, object_key = self._location(bucket, key)
        await _in_thread(
            lambda: self._client.delete_object(Bucket=name, Key=object_key)
        )

    def _location(self, bucket: Bucket, key: uuid.UUID) -> tuple[str, str]:
        # Checked at run time too: a str from a route must never get here.
        if not isinstance(bucket, Bucket):
            raise TypeError("bucket must be a Bucket")
        if not isinstance(key, uuid.UUID):
            raise TypeError("key must be a UUID")
        return f"{bucket.value}{self._suffix}", str(key)


async def _in_thread[T](call: Callable[[], T]) -> T:
    """Run a boto3 call in a thread, turning its errors into ours."""
    try:
        return await asyncio.to_thread(call)
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code", ""))
        if code in NOT_FOUND:
            raise ObjectNotFoundError("object not found") from None
        # Only the error code: the message may quote the bucket or the key.
        logger.error("object storage failed: %s", code)
        raise StorageError("object storage failed") from None
    except BotoCoreError as error:
        logger.error("object storage failed: %s", type(error).__name__)
        raise StorageError("object storage failed") from None
