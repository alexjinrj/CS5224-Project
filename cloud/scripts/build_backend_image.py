"""Package a pinned Git backend snapshot without modifying its source branch."""
import argparse
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import time
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--ref")
    source.add_argument('--workspace', action='store_true', help='Build the reviewed working tree and record its content hash')
    parser.add_argument("--repository", required=True)
    parser.add_argument("--profile", default="sandbox")
    parser.add_argument("--source-repo", type=Path)
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--tag-suffix", default="")
    parser.add_argument("--output", type=Path, default=Path("cloud/infra/backend-image.json"))
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    source_root = (args.source_repo or root).resolve()
    sha = subprocess.check_output(["git", "rev-parse", (args.ref or 'HEAD') + "^{commit}"], cwd=source_root, text=True).strip()
    workspace_files = []
    if args.workspace:
        for name in ('src', 'config', 'migrations', 'pyproject.toml', 'uv.lock', 'data/cleaned/public_esg_baseline.csv'):
            path = source_root/name
            workspace_files.extend([path] if path.is_file() else [p for p in path.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc'])
        fingerprint = hashlib.sha256()
        for path in sorted(workspace_files):
            fingerprint.update(str(path.relative_to(source_root)).encode()+b'\0'+path.read_bytes()+b'\0')
        sha = 'workspace-' + fingerprint.hexdigest()
    support_digest = hashlib.sha256(b"".join((root / "cloud/runtime" / name).read_bytes()
        for name in ("runtime.Dockerfile", "entrypoint.py", "operations.py"))).hexdigest()
    image_tag = sha + "-" + support_digest[:12]
    if args.tag_suffix:
        import re
        if not re.fullmatch(r"[a-z0-9-]{1,50}", args.tag_suffix):
            raise ValueError("Invalid immutable tag suffix")
        image_tag += "-" + args.tag_suffix
    tag = args.repository + ":" + image_tag
    with tempfile.TemporaryDirectory(prefix="spip-backend-") as directory:
        context = Path(directory)
        if args.workspace:
            for path in workspace_files:
                target = context/path.relative_to(source_root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            if args.test:
                # Test-only inputs: not in the image (the Dockerfile copies named paths) or the tag.
                shutil.copytree(source_root/'tests', context/'tests', ignore=shutil.ignore_patterns('__pycache__','output'))
                shutil.copytree(source_root/'data/raw', context/'data/raw')
        else:
            archive = subprocess.check_output(["git", "archive", sha], cwd=source_root)
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(context, filter="data")
        support = context / ".cloud"
        support.mkdir()
        for name in ("entrypoint.py", "operations.py"):
            shutil.copy(root / "cloud/runtime" / name, support / name)
        subprocess.run(["docker", "build", "--platform", "linux/amd64", "--build-arg", "BACKEND_COMMIT=" + sha,
            "-f", str(root / "cloud/runtime/runtime.Dockerfile"), "-t", tag, str(context)], check=True)
        if args.test:
            subprocess.run(["docker", "run", "--rm", "--platform", "linux/amd64",
                "--mount", f"type=bind,src={context / 'tests'},dst=/app/tests,readonly",
                "--mount", f"type=bind,src={context / 'data'},dst=/app/data,readonly",
                "--mount", f"type=bind,src={context / 'pyproject.toml'},dst=/app/pyproject.toml,readonly",
                tag, "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *(['tests/functional'] if args.workspace else [])], check=True)
    metadata = {"backend_commit": sha, "cloud_support_sha256": support_digest, "tag": tag}
    if args.build_only:
        args.output.write_text(json.dumps(metadata, indent=2) + "\n")
        return
    profile = ["--profile", args.profile] if args.profile else []
    region = args.repository.split(".")[3]
    password = subprocess.check_output(["aws", "ecr", "get-login-password", *profile, "--region", region])
    subprocess.run(["docker", "login", "--username", "AWS", "--password-stdin", args.repository.split("/")[0]],
                   input=password, check=True, stdout=subprocess.DEVNULL)
    for attempt in range(3):
        result = subprocess.run(["docker", "push", tag])
        if result.returncode == 0:
            break
        if attempt == 2:
            raise SystemExit("ECR push failed after three attempts; the remote tag was not selected for deployment.")
        time.sleep(2)
    repository_name = args.repository.split("/", 1)[1]
    digest = subprocess.check_output(["aws", "ecr", "describe-images", *profile, "--region", region,
        "--repository-name", repository_name, "--image-ids", "imageTag=" + image_tag,
        "--query", "imageDetails[0].imageDigest", "--output", "text"], text=True).strip()
    print("Immutable image:", args.repository + "@" + digest)
    args.output.write_text(json.dumps({**metadata, "image": args.repository + "@" + digest}, indent=2) + "\n")


if __name__ == "__main__":
    main()
