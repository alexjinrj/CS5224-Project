"""Offline checks for the operator tenant-erasure command (no AWS, no database)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import operations  # noqa: E402
from spip import tenant_erasure  # noqa: E402
from spip.tenant_erasure import erase_objects, validate_tenant  # noqa: E402


class FakeS3:
    def __init__(self, pages):
        self.pages, self.deleted, self.listed = pages, [], []

    def get_paginator(self, name):
        assert name == "list_object_versions"
        return self

    def paginate(self, **request):
        self.listed.append(request)
        return iter(self.pages)

    def delete_objects(self, **request):
        self.deleted.append(request)
        return {}


PAGES = [
    {"Versions": [{"Key": "tenants/alpha/uploads/a.csv", "VersionId": "v1"},
                  {"Key": "tenants/alpha/uploads/a.csv", "VersionId": "v2"}],
     "DeleteMarkers": [{"Key": "tenants/alpha/jobs/j/result.json", "VersionId": "m1"}]},
    {"Versions": [{"Key": "tenants/alpha/uploads/b.csv", "VersionId": "v3"}]},
]


def test_every_version_and_marker_under_the_tenant_prefix_is_deleted():
    s3 = FakeS3(PAGES)
    assert erase_objects(s3, "bucket", "alpha") == {"s3.object_versions": 3, "s3.delete_markers": 1}
    assert s3.listed == [{"Bucket": "bucket", "Prefix": "tenants/alpha/"}]
    deleted = [o for request in s3.deleted for o in request["Delete"]["Objects"]]
    assert {(o["Key"], o["VersionId"]) for o in deleted} == {
        ("tenants/alpha/uploads/a.csv", "v1"), ("tenants/alpha/uploads/a.csv", "v2"),
        ("tenants/alpha/jobs/j/result.json", "m1"), ("tenants/alpha/uploads/b.csv", "v3")}


def test_dry_run_counts_without_deleting():
    s3 = FakeS3(PAGES)
    assert erase_objects(s3, "bucket", "alpha", dry_run=True)["s3.object_versions"] == 3
    assert s3.deleted == []


def test_keys_outside_the_prefix_and_s3_errors_stop_the_erasure():
    with pytest.raises(RuntimeError, match="outside"):
        erase_objects(FakeS3([{"Versions": [{"Key": "tenants/alphabet/x", "VersionId": "v"}]}]), "b", "alpha")
    failing = FakeS3(PAGES)
    failing.delete_objects = lambda **request: {"Errors": [{"Key": "k"}]}
    with pytest.raises(RuntimeError, match="rerun"):
        erase_objects(failing, "b", "alpha")


@pytest.mark.parametrize("tenant", [None, "", "PUBLIC", "public", "../alpha", "a/b", "x" * 65, "-alpha"])
def test_invalid_or_public_tenants_are_refused(tenant):
    with pytest.raises(ValueError):
        validate_tenant(tenant)


def test_permanent_erasure_requires_matching_confirmation(monkeypatch):
    calls = []
    monkeypatch.setattr(tenant_erasure, "erase_database",
                        lambda url, tenant, dry_run: calls.append((url, tenant, dry_run)) or {"runtime.observation": 2})
    env = {"SPIP_TENANT_DATA_BUCKET": "bucket", "SPIP_TENANT_DATABASE_URL": "postgresql://db"}
    for confirm in (None, "beta"):
        with pytest.raises(ValueError, match="confirm-tenant"):
            operations.erase_tenant("alpha", confirm, False, env, FakeS3(PAGES))
    assert calls == []
    with pytest.raises(ValueError, match="BUCKET"):
        operations.erase_tenant("alpha", "alpha", False, {"SPIP_TENANT_DATABASE_URL": "x"}, FakeS3(PAGES))
    preview = operations.erase_tenant("alpha", None, True, env, FakeS3(PAGES))
    assert preview == {"tenant": "alpha", "dry_run": True, "runtime.observation": 2,
                       "s3.object_versions": 3, "s3.delete_markers": 1}
    s3 = FakeS3(PAGES)
    operations.erase_tenant("alpha", "alpha", False, env, s3)
    assert calls[-1] == ("postgresql://db", "alpha", False) and s3.deleted


def test_local_wrapper_previews_by_default_and_requires_matching_confirmation():
    from cloud.scripts.erase_tenant import build_command
    assert build_command("alpha", None) == ["--tenant", "alpha", "--dry-run"]
    assert build_command("alpha", "alpha") == ["--tenant", "alpha", "--confirm-tenant", "alpha"]
    with pytest.raises(SystemExit):
        build_command("alpha", "beta")
    with pytest.raises(ValueError):
        build_command("PUBLIC", "PUBLIC")
