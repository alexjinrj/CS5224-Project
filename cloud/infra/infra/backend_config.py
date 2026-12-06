"""Explicit opt-in backend configuration; never start placeholder images."""
from dataclasses import dataclass
import json
import os
import re
from urllib.parse import urlsplit

_PLACEHOLDER = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


def expand_environment(value, environ=None):
    """Replace ${NAME} in every JSON string with the environment value.

    Account-specific identifiers (account ID, Cognito IDs, frontend origin) live
    in the environment, not in tracked files. A missing variable is an error, so a
    deployment never silently uses an empty value.
    """
    environ = os.environ if environ is None else environ
    if isinstance(value, dict):
        return {key: expand_environment(item, environ) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_environment(item, environ) for item in value]
    if not isinstance(value, str):
        return value
    def substitute(match):
        name = match.group(1)
        if not environ.get(name):
            raise ValueError(f"Set environment variable {name} (see cloud/.env.example)")
        return environ[name]
    return _PLACEHOLDER.sub(substitute, value)


def load_config_file(path, environ=None):
    with open(path, encoding="utf-8") as handle:
        return BackendConfig.from_dict(expand_environment(json.load(handle), environ))


@dataclass(frozen=True)
class BackendConfig:
    postgres_version: str = "18.6"  # Available in ap-southeast-1 on 2026-10-23.
    multi_az: bool = True
    persist_uploads: bool = False
    autoscaling_enabled: bool = False
    api_max_tasks: int = 3
    api_min_tasks: int = 1
    api_cpu: int = 256
    api_memory_mib: int = 512
    # Per-process PostgreSQL pool caps; (api_max * api_pool + worker_max * worker_pool)
    # must stay below the RDS max_connections of the instance class.
    api_db_pool_size: int = 8
    worker_db_pool_size: int = 4
    worker_max_tasks: int = 4
    worker_min_tasks: int = 1
    import_queue_name: str | None = None
    import_dlq_name: str | None = None
    worker_cpu: int = 512
    worker_memory_mib: int = 1024
    api_requests_per_target: int = 300
    api_cpu_target_percent: int = 60
    visibility_seconds: int = 900
    job_lease_seconds: int = 840
    max_receive_count: int = 5
    upload_url_ttl_seconds: int = 300
    # Raw tenant uploads are only needed until their import finishes; the SQL rows remain.
    upload_retention_days: int = 30
    api_image: str | None = None
    worker_image: str | None = None
    worker_command: tuple[str, ...] = ()
    jwt_issuer: str | None = None
    jwt_audience: tuple[str, ...] = ()
    authorization_scopes: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    alert_emails: tuple[str, ...] = ()

    def __post_init__(self):
        if not re.fullmatch(r"\d+\.\d+", self.postgres_version):
            raise ValueError("postgres_version must be an available major.minor release")
        if int(self.postgres_version.split(".")[0]) < 16:
            raise ValueError("Database bootstrap requires PostgreSQL 16 or later")
        if type(self.autoscaling_enabled) is not bool:
            raise ValueError("autoscaling_enabled must be a JSON boolean")
        if type(self.worker_min_tasks) is not int or not 0 <= self.worker_min_tasks <= self.worker_max_tasks:
            raise ValueError('Invalid worker_min_tasks')
        for queue_name in (self.import_queue_name, self.import_dlq_name):
            if queue_name is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', queue_name):
                raise ValueError('Import queues must be explicit Standard queue names')
        if bool(self.import_queue_name) != bool(self.import_dlq_name):
            raise ValueError('Configure both import queue names together')
        for name, value, low, high in [
            ("api_max_tasks", self.api_max_tasks, 1, 10),
            ("worker_max_tasks", self.worker_max_tasks, 1, 10),
            ("api_requests_per_target", self.api_requests_per_target, 1, 100000),
            ("api_cpu_target_percent", self.api_cpu_target_percent, 10, 90),
        ]:
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid {name}")
        sizes = {256: (512, 1024, 2048), 512: range(1024, 4097, 1024), 1024: range(2048, 8193, 1024), 2048: range(4096, 16385, 1024), 4096: range(8192, 30721, 1024)}
        if type(self.worker_cpu) is not int or type(self.worker_memory_mib) is not int or self.worker_memory_mib not in sizes.get(self.worker_cpu, ()):
            raise ValueError("Unsupported worker CPU/memory combination")
        if type(self.api_cpu) is not int or type(self.api_memory_mib) is not int or self.api_memory_mib not in sizes.get(self.api_cpu, ()):
            raise ValueError("Unsupported API CPU/memory combination")
        if type(self.api_min_tasks) is not int or not 1 <= self.api_min_tasks <= self.api_max_tasks:
            raise ValueError("Invalid api_min_tasks")
        for name, value in (("api_db_pool_size", self.api_db_pool_size), ("worker_db_pool_size", self.worker_db_pool_size)):
            if type(value) is not int or not 1 <= value <= 50:
                raise ValueError(f"Invalid {name}")
        if type(self.persist_uploads) is not bool:
            raise ValueError("persist_uploads must be a JSON boolean")
        if type(self.multi_az) is not bool:
            raise ValueError("multi_az must be a JSON boolean")
        for value, low, high, name in [
            (self.visibility_seconds, 30, 43200, "visibility_seconds"),
            (self.max_receive_count, 1, 1000, "max_receive_count"),
            (self.upload_url_ttl_seconds, 60, 900, "upload_url_ttl_seconds"),
            # At least a week, so a paused worker can still read queued uploads.
            (self.upload_retention_days, 7, 3650, "upload_retention_days"),
        ]:
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid {name}")
        if type(self.job_lease_seconds) is not int or not 1 <= self.job_lease_seconds <= self.visibility_seconds - 30:
            raise ValueError("job_lease_seconds must leave at least 30 seconds before queue visibility expires")
        for email in self.alert_emails:
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                raise ValueError("alert_emails must contain valid email addresses")
        for origin in self.allowed_origins:
            parsed = urlsplit(origin)
            if parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username:
                raise ValueError("allowed_origins must contain explicit HTTPS origins")

    def validate_runtime(self):
        image_pattern = r"\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9._/-]+@sha256:[a-f0-9]{64}"
        for name, image in [("api_image", self.api_image), ("worker_image", self.worker_image)]:
            if not image or not re.fullmatch(image_pattern, image):
                raise ValueError(f"{name} must be an immutable private ECR digest URI")
        if not self.import_queue_name or not self.import_dlq_name:
            raise ValueError('The PostgreSQL runtime requires explicit dedicated import queues')
        if self.worker_command not in (('python','-m','spip.import_worker'), ('spip-worker',)):
            raise ValueError('The PostgreSQL runtime requires the new import worker command')
        if not self.jwt_issuer or urlsplit(self.jwt_issuer).scheme != "https" or not urlsplit(self.jwt_issuer).netloc:
            raise ValueError("An HTTPS jwt_issuer is required")
        if not self.jwt_audience or not self.authorization_scopes:
            raise ValueError("jwt_audience and access-token authorization_scopes are required")
        if not self.allowed_origins or not self.worker_command or not all(isinstance(x, str) and x for x in self.worker_command):
            raise ValueError("allowed_origins and a real worker_command are required")

    @classmethod
    def from_dict(cls, data):
        data = dict(data)
        for key in ("worker_command", "jwt_audience", "authorization_scopes", "allowed_origins", "alert_emails"):
            if key in data:
                if not isinstance(data[key], list) or not all(isinstance(x, str) for x in data[key]):
                    raise ValueError(f"{key} must be a JSON string array")
                data[key] = tuple(data[key])
        return cls(**data)
