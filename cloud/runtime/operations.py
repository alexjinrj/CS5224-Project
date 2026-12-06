"""Operator-only migration/import/membership entrypoint; never an HTTP endpoint."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid
import psycopg
from entrypoint import database_url


def apply_migrations(public_url, tenant_url, directory):
    directory = Path(directory)
    for url, filenames in [
        (public_url, ["001_public.sql", "004_observation_upsert_key.sql", "005_measurement_boundaries.sql"]),
        (tenant_url, ["002_tenant.sql", "003_jobs.sql", "004_observation_upsert_key.sql", "005_measurement_boundaries.sql", "006_runtime.sql", "007_parent_group_index.sql", "008_cohort_member_collation.sql"]),
    ]:
        with psycopg.connect(url) as conn:
            conn.execute("SET LOCAL search_path TO app, public")
            conn.execute("SELECT pg_advisory_xact_lock(5224, 2)")
            conn.execute("CREATE TABLE IF NOT EXISTS app._cloud_migrations (name text PRIMARY KEY, sha256 text NOT NULL)")
            for filename in filenames:
                source = (directory / filename).read_bytes()
                digest = hashlib.sha256(source).hexdigest()
                previous = conn.execute("SELECT sha256 FROM app._cloud_migrations WHERE name=%s", (filename,)).fetchone()
                if previous:
                    if previous[0] != digest:
                        raise ValueError("Applied migration changed: " + filename)
                    continue
                conn.execute(source.decode())
                conn.execute("INSERT INTO app._cloud_migrations VALUES (%s,%s)", (filename, digest))
                print("Applied", filename, flush=True)
            if filenames[0] == "002_tenant.sql":
                conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA app FROM spip_tenant_app")
                conn.execute("GRANT SELECT, INSERT, UPDATE ON app.observation, app.ingestion_job TO spip_tenant_app")
                conn.execute("GRANT SELECT ON app.tenant_membership TO spip_tenant_app")
            else:
                conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA app FROM spip_public_reader, spip_public_writer")
                conn.execute("GRANT SELECT ON app.observation TO spip_public_reader")
                conn.execute("GRANT SELECT, INSERT, UPDATE ON app.observation TO spip_public_writer")
    print("Migrations and application grants ready.", flush=True)


def erase_tenant(tenant, confirm, dry_run, environ=None, s3_client=None):
    """Delete one tenant's database rows, then every S3 version under its prefix.

    Database rows go first, so a failed S3 step leaves no queryable data and a
    rerun finishes the objects. Output holds counts only, never tenant content.
    """
    from spip.tenant_erasure import erase_database, erase_objects, validate_tenant
    env = os.environ if environ is None else environ
    tenant = validate_tenant(tenant)
    if not dry_run and confirm != tenant:
        raise ValueError("Permanent erasure requires --confirm-tenant with the same tenant ID")
    bucket = env.get("SPIP_TENANT_DATA_BUCKET")
    if not bucket:
        raise ValueError("SPIP_TENANT_DATA_BUCKET is required to erase uploaded objects")
    if s3_client is None:
        import boto3
        s3_client = boto3.client("s3")
    result = {"tenant": tenant, "dry_run": dry_run}
    result.update(erase_database(env["SPIP_TENANT_DATABASE_URL"], tenant, dry_run=dry_run))
    result.update(erase_objects(s3_client, bucket, tenant, dry_run=dry_run))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["migrate", "import-baseline", "publish-runtime", "membership", "erase-tenant"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--sub")
    parser.add_argument("--tenant")
    parser.add_argument("--confirm-tenant", help="erase-tenant: repeat the tenant ID to permanently delete it")
    parser.add_argument('--service-client', action='store_true', help='Explicit Cognito machine client subject for operator acceptance tests')
    parser.add_argument('--deactivate', action='store_true')
    args = parser.parse_args()
    for label in ("PUBLIC", "TENANT"):
        key = f"SPIP_{label}_DB_CREDENTIALS"
        if key in os.environ:
            os.environ[f"SPIP_{label}_DATABASE_URL"] = database_url(
                os.environ["SPIP_DB_HOST"], os.environ.pop(key), os.environ["PGSSLROOTCERT"])
    if args.operation == "migrate":
        apply_migrations(os.environ["SPIP_PUBLIC_DATABASE_URL"], os.environ["SPIP_TENANT_DATABASE_URL"], "migrations")
    elif args.operation == 'publish-runtime':
        from spip.postgres_store import publish_runtime
        print(json.dumps(publish_runtime(os.environ['SPIP_TENANT_DATABASE_URL'], os.environ['SPIP_PUBLIC_DATABASE_URL'], 'data/cleaned/public_esg_baseline.csv')), flush=True)
    elif args.operation == "erase-tenant":
        print(json.dumps(erase_tenant(args.tenant, args.confirm_tenant, args.dry_run)), flush=True)
    elif args.operation == "import-baseline":
        command = [sys.executable, "-m", "spip.import_baseline", "--data", "data/cleaned/public_esg_baseline.csv"]
        if args.dry_run:
            command.append("--dry-run")
        subprocess.run(command, check=True)
    else:
        if args.service_client:
            if not re.fullmatch(r'[a-z0-9]{20,32}', args.sub or ''):
                raise ValueError('Invalid Cognito service client ID')
        else:
            uuid.UUID(args.sub or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.tenant or ""):
            raise ValueError("Provide an explicit reviewed tenant ID")
        with psycopg.connect(os.environ["SPIP_TENANT_DATABASE_URL"]) as conn:
            conn.execute("SELECT set_config('app.user_sub',%s,true)", (args.sub,))
            conn.execute("INSERT INTO app.tenant_membership(user_sub,tenant_id,active) VALUES (%s,%s,%s) "
                         "ON CONFLICT(user_sub) DO UPDATE SET tenant_id=excluded.tenant_id,active=excluded.active",
                         (args.sub, args.tenant, not args.deactivate))
        print("Membership assigned to the explicitly selected subject and tenant.", flush=True)


if __name__ == "__main__":
    main()
