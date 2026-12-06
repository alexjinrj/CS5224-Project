"""S3 upload presigning and the SQS sender used by the import pipeline.

``POST /uploads`` returns a short-lived presigned PUT for
``tenants/<tenant>/uploads/<uuid>.csv``; bytes never pass through the API.
boto3 is imported lazily so local runs do not need it.
"""

from __future__ import annotations

import os
import uuid
from typing import Optional

UPLOAD_PREFIX = "tenants/{tenant_id}/uploads/"


def upload_key(tenant_id: str) -> str:
    return f"{UPLOAD_PREFIX.format(tenant_id=tenant_id)}{uuid.uuid4().hex}.csv"


def owns_upload_key(tenant_id: str, key: str) -> bool:
    """Reject keys outside the caller's own upload prefix (cross-tenant reads)."""
    return bool(key) and key.startswith(UPLOAD_PREFIX.format(tenant_id=tenant_id)) and ".." not in key


class IdempotencyConflict(Exception):
    """Same idempotency key reused with a different request body -> 409."""


class S3Uploader:
    """Presigns browser PUTs into the tenant bucket; no bytes via the API."""

    def __init__(
        self,
        bucket: str,
        ttl_seconds: int = 300,
        client=None,
    ):
        self.bucket = bucket
        self.ttl_seconds = ttl_seconds
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import boto3  # lazy: local runs do not need AWS SDK
            from botocore.config import Config

            # Signature V4 is mandatory: the tenant bucket uses SSE-KMS, and S3 rejects
            # SigV2 presigned PUTs against KMS-encrypted buckets with
            # "Requests specifying Server Side Encryption with AWS KMS managed keys
            # require AWS Signature Version 4".
            self._client = boto3.client(
                "s3",
                region_name=os.environ.get("AWS_REGION"),
                config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
            )
        return self._client

    def presign(self, tenant_id: str, size: int) -> dict:
        """Presign one PUT. Content-Length is part of the signature, so S3 itself
        rejects any body of a different length (no oversized objects)."""
        key = upload_key(tenant_id)
        params = {"Bucket": self.bucket, "Key": key, "ContentType": "text/csv", "ContentLength": size}
        url = self.client.generate_presigned_url("put_object", Params=params, ExpiresIn=self.ttl_seconds)
        return {
            "upload_url": url,
            "method": "PUT",
            "key": key,
            "expires_in": self.ttl_seconds,
            "content_type": "text/csv",
        }


class JobQueue:
    """Thin SQS sender; the worker reads messages itself."""

    def __init__(self, queue_url: str, client=None):
        self.queue_url = queue_url
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client("sqs", region_name=os.environ.get("AWS_REGION"),
                config=Config(connect_timeout=3, read_timeout=25,
                              retries={"mode": "standard", "total_max_attempts": 2}))
        return self._client

    def send(self, envelope: dict) -> None:
        import json

        self.client.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps(envelope))


def build_uploader(environ: dict[str, str] | None = None) -> Optional[S3Uploader]:
    """The cloud deployment sets the tenant bucket; local development has none."""
    env = os.environ if environ is None else environ
    bucket = env.get("SPIP_TENANT_DATA_BUCKET")
    if not bucket:
        return None
    return S3Uploader(bucket=bucket, ttl_seconds=int(env.get("SPIP_UPLOAD_URL_TTL_SECONDS", 300)))
