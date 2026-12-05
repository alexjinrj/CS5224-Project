"""Deploy reviewed sandbox infrastructure with all routing context enabled."""
import argparse
import json
import os
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["diff", "deploy"], default="diff", nargs="?")
    parser.add_argument("--profile", default="sandbox")
    args = parser.parse_args()
    env = dict(os.environ, AWS_PROFILE=args.profile, AWS_REGION="ap-southeast-1", AWS_DEFAULT_REGION="ap-southeast-1")
    infra = Path(__file__).resolve().parents[1] / "infra"
    command = ["npx", "cdk", "synth", "--strict", "--all", "-c", "backend_config=backend.sandbox.json", "-c", "runtime_stack_name=BackendRuntimeV2Stack", "-c", "auth_local_origin=http://localhost:5173", "-c", "check_compliance=true"]
    for flag in ("enable_auth", "enable_backend", "enable_backend_operations", "enable_backend_runtime"):
        command += ["-c", flag + "=true"]
    subprocess.run(command, cwd=infra, env=env, check=True)
    subprocess.run(["npx","cdk","diff","--all","--app","cdk.out"], cwd=infra, env=env, check=True)
    if args.action == 'deploy':
        config = json.loads((infra/'backend.sandbox.json').read_text())
        deploy = ["npx","cdk","deploy","--all","--app","cdk.out","--strict"]
        for role in ('api','worker'):
            deploy += ['--parameters', 'BackendRuntimeV2Stack:'+role.title()+'ImageDigest='+config[role+'_image'].split('@')[1]]
        subprocess.run(deploy, cwd=infra, env=env, check=True)


if __name__ == "__main__":
    main()
