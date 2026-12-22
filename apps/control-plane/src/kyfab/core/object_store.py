"""S3-compatible object storage adapter."""

import asyncio
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.config import Config

from kyfab.core.config import Settings


@dataclass(slots=True)
class ObjectStore:
    """Thin async boundary over the synchronous boto3 client."""

    _client: Any
    bucket: str

    async def check(self) -> None:
        """Verify that the configured bucket exists and is accessible."""

        await asyncio.to_thread(self._client.head_bucket, Bucket=self.bucket)

    async def aclose(self) -> None:
        """Close the underlying HTTP client without blocking the event loop."""

        await asyncio.to_thread(self._client.close)


def create_object_store(settings: Settings) -> ObjectStore:
    """Create an S3-compatible client for MinIO or an external object store."""

    timeout = settings.infrastructure_timeout_seconds
    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
        region_name=settings.s3_region,
        config=Config(
            connect_timeout=timeout,
            read_timeout=timeout,
            retries={"max_attempts": 1},
        ),
    )
    return ObjectStore(_client=client, bucket=settings.s3_bucket)
