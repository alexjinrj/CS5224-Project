"""Operator-only erasure of one private tenant (database rows and S3 object versions).

Runs as ``spip_tenant_migrator`` from ``cloud/runtime/operations.py``; it is never an
HTTP endpoint. Every location below holds data for exactly one tenant, so erasure
never changes PUBLIC rows or another tenant's statistics (tenant cohorts contain
only PUBLIC plus that tenant's own observations).

The command is idempotent: run it again after the presigned-URL lifetime to remove
anything an in-flight request created while the memberships were being removed.
"""
from __future__ import annotations

import re

TENANT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"

# (label, statement). The runtime tables allow the migrator through RLS; the legacy
# app.* tables use FORCE RLS keyed on app.tenant_id, which is set for this tenant.
_TENANT_ROWS = [
    ("runtime.observation", "FROM runtime.observation WHERE tenant_id=%(tenant)s"),
    ("runtime.cohort_value", "FROM runtime.cohort_value WHERE owner=%(tenant)s"),
    ("runtime.cohort_stats", "FROM runtime.cohort_stats WHERE owner=%(tenant)s"),
    ("runtime.upload_job", "FROM runtime.upload_job WHERE tenant_id=%(tenant)s"),
    ("runtime.data_import", "FROM runtime.data_import WHERE tenant_id=%(tenant)s"),
    # Legacy copies: publish_runtime once copied private rows from app.observation.
    ("app.observation", "FROM app.observation WHERE tenant_id=%(tenant)s"),
    ("app.ingestion_job", "FROM app.ingestion_job WHERE tenant_id=%(tenant)s"),
]


class ErasureRefused(RuntimeError):
    """The tenant cannot be erased safely right now."""


def validate_tenant(tenant: str | None) -> str:
    if not tenant or not re.fullmatch(TENANT_PATTERN, tenant):
        raise ValueError("Provide an explicit reviewed tenant ID")
    if tenant.upper() == "PUBLIC":
        raise ValueError("The PUBLIC baseline is not a tenant and cannot be erased")
    return tenant


def erase_database(url: str, tenant: str, *, dry_run: bool = False) -> dict[str, int]:
    """Delete every row owned by ``tenant`` in one transaction; return row counts."""
    import psycopg

    tenant = validate_tenant(tenant)
    with psycopg.connect(url) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        # Exclusive form of the lock every import write and dispatch holds shared:
        # no job can be claimed, dispatched or committed while rows are removed.
        conn.execute("SELECT pg_advisory_xact_lock(5224,3)")
        running = conn.execute(
            "SELECT COUNT(*) FROM runtime.upload_job WHERE tenant_id=%s AND status='RUNNING'",
            (tenant,)).fetchone()[0]
        if running:
            raise ErasureRefused(f"{running} import(s) are RUNNING; wait for them to finish or expire")
        counts = {}
        for label, source in _TENANT_ROWS:
            counts[label] = conn.execute("SELECT COUNT(*) " + source, {"tenant": tenant}).fetchone()[0]
            if not dry_run:
                conn.execute("DELETE " + source, {"tenant": tenant})
        # Keep the revision counter and advance it instead of deleting it. Caches are keyed by
        # (tenant, revision); a reused tenant ID restarting at 1 would hit frames cached before
        # the erasure. The row holds only the tenant ID and a number, no tenant data.
        if not dry_run:
            conn.execute("INSERT INTO runtime.state(key,value) VALUES ('revision:'||%s,'1') "
                         "ON CONFLICT (key) DO UPDATE SET value=(runtime.state.value::bigint+1)::text",
                         (tenant,))
        subjects = [row[0] for row in conn.execute(
            "SELECT user_sub FROM app.tenant_membership WHERE tenant_id=%s", (tenant,))]
        counts["app.tenant_membership"] = len(subjects)
        if not dry_run:
            for subject in subjects:  # the membership policy is keyed on app.user_sub
                conn.execute("SELECT set_config('app.user_sub', %s, true)", (subject,))
                conn.execute("DELETE FROM app.tenant_membership WHERE user_sub=%s AND tenant_id=%s",
                             (subject, tenant))
        if dry_run:
            conn.rollback()
    return counts


def erase_objects(client, bucket: str, tenant: str, *, dry_run: bool = False) -> dict[str, int]:
    """Permanently delete every version and delete marker under ``tenants/<tenant>/``."""
    tenant = validate_tenant(tenant)
    prefix = f"tenants/{tenant}/"  # trailing slash: tenant "a" never matches "ab"
    versions = markers = 0
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        batch = []
        for kind in ("Versions", "DeleteMarkers"):
            for item in page.get(kind, []):
                if not item["Key"].startswith(prefix):
                    raise RuntimeError("S3 returned a key outside the tenant prefix")
                batch.append({"Key": item["Key"], "VersionId": item["VersionId"]})
            if kind == "Versions":
                versions += len(page.get(kind, []))
            else:
                markers += len(page.get(kind, []))
        if batch and not dry_run:
            response = client.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
            if response.get("Errors"):
                raise RuntimeError(f"S3 refused {len(response['Errors'])} deletion(s); rerun the erasure")
    return {"s3.object_versions": versions, "s3.delete_markers": markers}
