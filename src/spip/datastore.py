"""Tenant-scoped data source for the analytics API.

Keeps the engine's no-database boundary: callers get a DataFrame in the team's
long format (``metric_code`` / ``standardised_value`` / ``reporting_scope``).
Data sources, selected by environment or explicitly by tests:

* ``LocalStore`` — local SQLite, seeded from ``SPIP_DATA``.
* ``CsvDataSource`` — read-only fixtures and examples.
* ``PostgresStore`` — ``SPIP_RUNTIME_POSTGRES=1``: unified PostgreSQL with RLS.
* ``PostgresDataSource`` — legacy, read-only two-database adapter.

A tenant always sees the public baseline plus its own private rows. Rows owned by
another tenant are never returned, which is what makes entity reads authorisable.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol

import pandas as pd

from .boundaries import BOUNDARY_COLUMNS

PUBLIC_TENANT = "PUBLIC"

#: Columns the adapter expects (team long format, PR #1).
FRAME_COLUMNS = (
    "tenant_id",
    "entity_id",
    "entity_name",
    "postal_code",
    "property_type",
    "region",
    "reporting_scope",
    "reporting_year",
    "metric_code",
    "standardised_value",
    "canonical_unit",
    "comparability_status",
    "source_reference",
    "gross_floor_area_sqm",
    *BOUNDARY_COLUMNS,
)

#: Columns selected from PostgreSQL; same names as the team CSV.
_SQL_COLUMNS = ", ".join(FRAME_COLUMNS)


class DataSource(Protocol):
    """Loads the records a tenant is allowed to analyse."""

    def load(self, tenant_id: str) -> pd.DataFrame: ...


@dataclass(frozen=True)
class _Entry:
    expires_at: float
    frame: pd.DataFrame


class KeyedGates:
    """Per-key locks so concurrent cache misses of one key compute it once.

    Without this, N requests arriving at a cold task each rebuild the same
    tenant frame or report at once and starve the CPU (a cache stampede).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._gates: dict = {}

    @contextmanager
    def hold(self, key):
        with self._lock:
            gate, users = self._gates.get(key, (None, 0))
            gate = gate or threading.Lock()
            self._gates[key] = (gate, users + 1)
        try:
            with gate:
                yield
        finally:
            with self._lock:
                users = self._gates[key][1] - 1
                if users:
                    self._gates[key] = (gate, users)
                else:
                    del self._gates[key]


class _TtlCache:
    """Small process-local cache; PostgreSQL loads are expensive per request."""

    def __init__(self, ttl_seconds: float, max_entries: int = 128):
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._entries: dict[tuple, _Entry] = {}
        self._lock = threading.Lock()
        self._gates = KeyedGates()

    def get(self, key: tuple) -> Optional[pd.DataFrame]:
        with self._lock:
            hit = self._entries.get(key)
            if hit and hit.expires_at > time.monotonic():
                return hit.frame
            self._entries.pop(key, None)
            return None

    def put(self, key: tuple, frame: pd.DataFrame) -> pd.DataFrame:
        with self._lock:
            # Revisions/CSV mtimes change over time; do not retain old frames forever.
            expired = [k for k, entry in self._entries.items() if entry.expires_at <= time.monotonic()]
            for old_key in expired:
                self._entries.pop(old_key, None)
            while len(self._entries) >= self.max_entries:
                self._entries.pop(next(iter(self._entries)))
            self._entries[key] = _Entry(time.monotonic() + self.ttl, frame)
        return frame

    def get_or_load(self, key: tuple, loader) -> pd.DataFrame:
        """Return the cached value, or run ``loader`` once while other callers wait."""
        hit = self.get(key)
        if hit is not None:
            return hit
        with self._gates.hold(key):
            hit = self.get(key)
            return hit if hit is not None else self.put(key, loader())


def _normalise(df: pd.DataFrame) -> pd.DataFrame:
    """Coerce dtypes the adapter relies on and fill absent optional columns."""
    out = df.copy()
    for col in FRAME_COLUMNS:
        if col not in out.columns:
            out[col] = None
    return out[list(FRAME_COLUMNS)]


class CsvDataSource:
    """Local CSV source; tenant rows are filtered by the ``tenant_id`` column."""

    def __init__(self, path: str | Path, ttl_seconds: float = 60.0):
        self.path = Path(path)
        self._cache = _TtlCache(ttl_seconds)

    def load(self, tenant_id: str) -> pd.DataFrame:
        # mtime is part of the key, so editing the CSV invalidates immediately.
        mtime = self.path.stat().st_mtime if self.path.exists() else 0.0
        key = ("csv", str(self.path), mtime, tenant_id)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        df = _normalise(pd.read_csv(self.path))
        visible = df[
            df["tenant_id"].isna()
            | (df["tenant_id"].astype(str) == PUBLIC_TENANT)
            | (df["tenant_id"].astype(str) == tenant_id)
        ]
        return self._cache.put(key, visible.reset_index(drop=True))


class PostgresDataSource:
    """Reads the public baseline and the current tenant's private rows.

    The two logical databases cannot be joined server-side, so both frames are
    concatenated here. Tenant tables are additionally guarded by row-level
    security; ``SET LOCAL app.tenant_id`` supplies the trusted context.
    """

    def __init__(
        self,
        public_url: str,
        tenant_url: str | None,
        ttl_seconds: float = 30.0,
    ):
        self.public_url = public_url
        self.tenant_url = tenant_url
        self._cache = _TtlCache(ttl_seconds)

    def load(self, tenant_id: str) -> pd.DataFrame:
        key = ("pg", tenant_id)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        frames = [
            self._query(
                self.public_url,
                f"SELECT {_SQL_COLUMNS} FROM observation WHERE tenant_id = %s",
                (PUBLIC_TENANT,),
            )
        ]
        if self.tenant_url:
            frames.append(
                self._query(
                    self.tenant_url,
                    f"SELECT {_SQL_COLUMNS} FROM observation WHERE tenant_id = %s",
                    (tenant_id,),
                    tenant_id=tenant_id,
                )
            )
        visible = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        return self._cache.put(key, _normalise(visible).reset_index(drop=True))

    @staticmethod
    def _query(
        url: str,
        sql: str,
        params: tuple,
        tenant_id: str | None = None,
    ) -> pd.DataFrame:
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - configuration error
            raise RuntimeError(
                "psycopg is required when SPIP_PUBLIC_DATABASE_URL is set"
            ) from exc

        with psycopg.connect(url) as conn:
            with conn.cursor() as cur:
                if tenant_id:
                    # Trusted tenant context for row-level security; LOCAL keeps it
                    # scoped to this transaction only.
                    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
                cur.execute(sql, params)
                rows = cur.fetchall()
                columns = [c.name for c in cur.description]
        return pd.DataFrame(rows, columns=columns)


def build_data_source(environ: dict[str, str] | None = None) -> DataSource:
    """PostgreSQL when configured (cloud), otherwise persistent local SQLite."""
    env = os.environ if environ is None else environ
    public_url = env.get("SPIP_PUBLIC_DATABASE_URL")
    if env.get('SPIP_RUNTIME_POSTGRES') == '1':
        from .postgres_store import PostgresStore
        if not env.get('SPIP_TENANT_DATABASE_URL'):
            raise RuntimeError('SPIP_RUNTIME_POSTGRES requires SPIP_TENANT_DATABASE_URL')
        return PostgresStore(env['SPIP_TENANT_DATABASE_URL'])
    if public_url:
        return PostgresDataSource(
            public_url=public_url,
            tenant_url=env.get("SPIP_TENANT_DATABASE_URL"),
            ttl_seconds=float(env.get("SPIP_CACHE_TTL_SECONDS", 30)),
        )
    from .local_store import LocalStore
    return LocalStore(
        path=env.get("SPIP_LOCAL_DATABASE", "data/local/spip.sqlite3"),
        baseline=env.get("SPIP_DATA", "data/cleaned/public_esg_baseline.csv"),
    )
