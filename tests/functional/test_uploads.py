"""Cloud upload reservations: presigned S3 PUTs bound to the caller's tenant and file size."""

import json

import pytest
from fastapi.testclient import TestClient

from spip import api
from spip.auth import Authenticator
from spip.jobs import JobQueue, S3Uploader

client = TestClient(api.app)


class FakeS3:
    def __init__(self):
        self.presigned = []

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        self.presigned.append((operation, Params, ExpiresIn))
        return "https://s3.example.invalid/presigned-put"


class CloudStore:
    cloud_uploads = True


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(api, "_uploader", S3Uploader("tenant-bucket", client=fake))
    monkeypatch.setattr(api, "_import_queue", object())
    monkeypatch.setattr(api, "_datasource", CloudStore())
    monkeypatch.setattr(api, "_authenticator", Authenticator(enabled=False, demo_tenant="tenant_a"))
    return fake


def test_uploads_presign_into_own_tenant_prefix(s3):
    r = client.post("/uploads", json={"size": 1234})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["method"] == "PUT" and body["content_type"] == "text/csv"
    assert body["key"].startswith("tenants/tenant_a/uploads/")
    operation, params, expires = s3.presigned[0]
    assert operation == "put_object" and expires == 300
    assert params["ContentType"] == "text/csv" and params["ContentLength"] == 1234


def test_uploads_need_the_cloud_upload_service(s3, monkeypatch):
    monkeypatch.setattr(api, "_uploader", None)
    assert client.post("/uploads", json={"size": 1234}).status_code == 503
    monkeypatch.setattr(api, "_datasource", object())  # local mode uploads with multipart /imports
    assert client.post("/uploads", json={"size": 1234}).status_code == 503


def test_declared_upload_size_is_bounded_and_signed(s3):
    for size in (0, 100 * 1024 * 1024 + 1):
        assert client.post("/uploads", json={"size": size}).status_code == 413
    assert s3.presigned == []  # nothing is signed for refused sizes
    for size in (1234, 50 * 1024 * 1024, 100 * 1024 * 1024):
        assert client.post("/uploads", json={"size": size}).status_code == 201
        assert s3.presigned[-1][1]["ContentLength"] == size  # S3 rejects any other body length
    signed = len(s3.presigned)
    # An unsized reservation would sign an unbounded PUT (up to 5 GiB per object).
    assert client.post("/uploads").status_code == 422
    assert client.post("/uploads", json={}).status_code == 422
    assert len(s3.presigned) == signed


def test_job_queue_sends_envelope_when_client_injected():
    sent = []

    class FakeClient:
        def send_message(self, QueueUrl, MessageBody):
            sent.append((QueueUrl, json.loads(MessageBody)))

    queue = JobQueue("https://queue.invalid", client=FakeClient())
    queue.send({"job_id": "j1"})
    assert sent == [("https://queue.invalid", {"job_id": "j1"})]
