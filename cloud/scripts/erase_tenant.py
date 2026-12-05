"""Erase one private tenant's database rows and S3 object versions via an ECS operator task.

Preview first (the default), then repeat the tenant ID to delete permanently:

    uv run python cloud/scripts/erase_tenant.py --tenant spip-demo
    uv run python cloud/scripts/erase_tenant.py --tenant spip-demo --confirm-tenant spip-demo

Counts are written to the TenantErasure CloudWatch log group. The command is
idempotent; run it again after the presigned-URL lifetime (5 minutes) to remove
anything an in-flight upload created during the first run.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from spip.tenant_erasure import validate_tenant  # noqa: E402


def build_command(tenant, confirm):
    tenant = validate_tenant(tenant)
    if confirm is None:
        return ["--tenant", tenant, "--dry-run"]
    if confirm != tenant:
        raise SystemExit("--confirm-tenant must repeat the same tenant ID")
    return ["--tenant", tenant, "--confirm-tenant", confirm]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--confirm-tenant", help="Repeat the tenant ID to delete permanently; omit to preview")
    parser.add_argument("--profile", default="sandbox")
    args = parser.parse_args()
    command = build_command(args.tenant, args.confirm_tenant)
    env = dict(os.environ, AWS_PROFILE=args.profile)

    def outputs(name):
        stack = json.loads(subprocess.check_output(["aws", "cloudformation", "describe-stacks", "--stack-name", name,
            "--region", "ap-southeast-1", "--output", "json", "--no-cli-pager"], text=True, env=env))["Stacks"][0]
        return {v["OutputKey"]: v["OutputValue"] for v in stack["Outputs"]}

    task = outputs("BackendOperationsStack")["TenantErasureTaskDefinitionArn"]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "outputs.json"
        path.write_text(json.dumps({"BackendDataStack": outputs("BackendDataStack")}))
        subprocess.run([sys.executable, str(Path(__file__).with_name("run_backend_task.py")), str(path),
            "--task-definition", task, "--container", "TenantErasure", "--command", json.dumps(command)],
            env=env, check=True)
    print("Done. Read the counts in the BackendOperationsStack TenantErasure log group.", flush=True)


if __name__ == "__main__":
    main()
