"""Local SQL runtime: observations, original imports and analysis job results.

The separate SQS worker maintains observations and exact indexed statistics.
HTTP reads only project targets and summaries, never reload the full dataset.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid

import pandas as pd

from .boundaries import BOUNDARY_COLUMNS, text
from .import_baseline import ImportError_
from .datastore import FRAME_COLUMNS, PUBLIC_TENANT, _normalise, _TtlCache
from .import_baseline import UPSERT_KEY, identity_key, normalise_observations
from .cohort_store import SCHEMA as COHORT_SCHEMA, CohortStore, group_key
from .metrics import MetricRegistry
from .peers import load_peer_rules, PeerSelector

_COLUMNS = ", ".join(FRAME_COLUMNS)
_METADATA = {"entity_name", "postal_code", "property_type", "region"}
_UPSERT = f"""INSERT INTO observation ({_COLUMNS}) VALUES ({', '.join('?' for _ in FRAME_COLUMNS)})
ON CONFLICT ({', '.join(UPSERT_KEY)}) DO UPDATE SET """ + ", ".join(
    f"{c} = COALESCE(excluded.{c}, observation.{c})" if c in _METADATA else f"{c} = excluded.{c}"
    for c in FRAME_COLUMNS if c not in UPSERT_KEY
)


def _enable_wal(conn, timeout=30.0):
    """Switch to WAL, retrying while another process holds the file.

    Changing the journal mode needs an exclusive lock and SQLite reports
    SQLITE_BUSY immediately instead of honouring the connection busy timeout,
    so an API and a Worker opening the same file together could crash on start.
    """
    deadline = time.monotonic() + timeout
    delay = 0.01
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as error:
            if 'locked' not in str(error) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


SUMMARY_TARGETS = 20  # targets kept in a stored import summary


class LocalStore:
    def __init__(self, path: str | Path, baseline: str | Path):
        self.path = Path(path)
        self.baseline = Path(baseline)
        self._ready = False
        self._lock = threading.Lock()
        self._cache = _TtlCache(60)

    @contextmanager
    def connection(self, tenant_id=None, write_scope='queue'):
        self._initialise()
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialise(self):
        with self._lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=30)
            try:
                _enable_wal(conn)
                with conn:
                    conn.executescript(f"""
                        CREATE TABLE IF NOT EXISTS observation (
                            {', '.join(c + (' REAL' if c in {'standardised_value', 'gross_floor_area_sqm'} else ' INTEGER' if c == 'reporting_year' else ' TEXT') for c in FRAME_COLUMNS)},
                            PRIMARY KEY ({', '.join(UPSERT_KEY)})
                        );
                        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                        INSERT OR IGNORE INTO state VALUES ('revision', '0');
                        CREATE TABLE IF NOT EXISTS data_import (
                            import_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                            filename TEXT NOT NULL, original_csv BLOB NOT NULL,
                            summary TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
                        );
                        CREATE TABLE IF NOT EXISTS analysis_job (
                            job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                            idempotency_key TEXT NOT NULL, payload TEXT NOT NULL,
                            status TEXT NOT NULL, result TEXT, error TEXT, data_revision INTEGER,
                            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE (tenant_id, idempotency_key)
                        );
                    """)
                    conn.executescript(COHORT_SCHEMA)
                    from .import_pipeline import SCHEMA as UPLOAD_SCHEMA
                    conn.executescript(UPLOAD_SCHEMA)
                    conn.execute('BEGIN IMMEDIATE')
                    upload_columns = {row[1] for row in conn.execute('PRAGMA table_info(upload_job)')}
                    for column, sql_type in [('dispatch_token', 'TEXT'), ('dispatch_until', 'REAL NOT NULL DEFAULT 0')]:
                        if column not in upload_columns:
                            conn.execute(f'ALTER TABLE upload_job ADD COLUMN {column} {sql_type}')
                    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(observation)")}
                    for column in FRAME_COLUMNS:
                        if column not in existing_columns:
                            sql_type = 'REAL' if column == 'gross_floor_area_sqm' else 'TEXT'
                            conn.execute(f"ALTER TABLE observation ADD COLUMN {column} {sql_type}")
                    conn.execute("CREATE INDEX IF NOT EXISTS observation_measurement_group ON observation (tenant_id,reporting_scope,reporting_year,metric_code,COALESCE(NULLIF(parent_entity_id,''),entity_id))")
                    conn.execute('CREATE INDEX IF NOT EXISTS observation_identity ON observation(tenant_id,entity_id,reporting_scope,reporting_year,metric_code)')
                    # Seed only public rows, once per baseline content version. Never
                    # copy private fixture/source rows into the public cohort.
                    body = self.baseline.read_bytes()
                    fingerprint = hashlib.sha256(body).hexdigest()
                    previous = conn.execute("SELECT value FROM state WHERE key='baseline'").fetchone()
                    if not previous or previous[0] != fingerprint:
                        frame = _normalise(pd.read_csv(self.baseline, dtype={"entity_id": str, "postal_code": str}))
                        frame = frame[frame.tenant_id.isna() | frame.tenant_id.eq(PUBLIC_TENANT)].copy()
                        frame["tenant_id"] = PUBLIC_TENANT
                        frame["reporting_scope"] = frame.reporting_scope.str.lower()
                        frame = frame.astype(object).where(pd.notna(frame), None)
                        conn.execute("DELETE FROM observation WHERE tenant_id=?", (PUBLIC_TENANT,))
                        conn.executemany(_UPSERT, frame.itertuples(index=False, name=None))
                        conn.execute("INSERT OR REPLACE INTO state VALUES ('baseline', ?)", (fingerprint,))
                        conn.execute("UPDATE state SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
                        conn.execute('DELETE FROM cohort_meta')
                self._ready = True
            finally:
                conn.close()

    @staticmethod
    def _visible(conn, tenant_id, scope=None, year=None):
        sql = f"SELECT {_COLUMNS} FROM observation WHERE tenant_id IN (?, ?)"
        params = [PUBLIC_TENANT, tenant_id]
        if scope is not None:
            sql += " AND reporting_scope=?"
            params.append(scope)
        if year is not None:
            sql += " AND reporting_year=?"
            params.append(year)
        # Private corrections override the same public observation, so there is
        # one value per entity/year/scope/metric in the analytical view.
        sql += " ORDER BY CASE WHEN tenant_id=? THEN 1 ELSE 0 END"
        params.append(tenant_id)
        frame = pd.read_sql_query(sql, conn, params=params)
        frame = frame.drop_duplicates([k for k in UPSERT_KEY if k != "tenant_id"], keep="last")
        priority = frame.tenant_id.eq(tenant_id).astype(int)
        return frame.loc[priority.sort_values(ascending=False, kind="stable").index].reset_index(drop=True)

    def load(self, tenant_id):
        with self.connection(tenant_id) as conn:
            revision = conn.execute("SELECT value FROM state WHERE key='revision'").fetchone()[0]
            return self._cache.get_or_load((tenant_id, revision), lambda: self._visible(conn, tenant_id))

    def import_csv(self, frame, body, filename, tenant_id, metrics_path, rules_path='config/peer_rules.yaml', upload_job=None):
        if tenant_id == PUBLIC_TENANT:
            raise ValueError("Use a private development tenant to import data (SPIP_DEMO_TENANT=LOCAL).")
        prepared = normalise_observations(frame, tenant_id, metrics_path)
        self.prepare_statistics(metrics_path, rules_path)
        import_id = str(uuid.uuid4())
        with self.connection(tenant_id, write_scope='observations') as conn:
            conn.execute("BEGIN IMMEDIATE")
            if upload_job:
                job_id, token = upload_job
                from .import_pipeline import clock
                current = conn.execute('SELECT status,lease_token,lease_until FROM upload_job WHERE job_id=? AND tenant_id=?', (job_id, tenant_id)).fetchone()
                if not current or current['status'] != 'RUNNING' or current['lease_token'] != token or (current['lease_until'] or 0) <= clock(conn):
                    raise RuntimeError('Upload lease was superseded')
            before = self._affected(conn, tenant_id, prepared)
            # Existing ambiguous source assets cannot silently become independent
            # comparable assets through an upload that omits boundary metadata.
            # One chunked lookup per 500 identities instead of one query per entity.
            identities = list(prepared[['entity_id', 'reporting_scope']].drop_duplicates().itertuples(index=False, name=None))
            ambiguous = self._lookup_boundaries(
                conn, tenant_id, identities,
                "AND measurement_boundary IN ('UNRESOLVED','COMBINED_COMPONENT','AGGREGATED_DEVELOPMENT')")
            if ambiguous:
                # Both the boundary type and its evidence are required; either one
                # missing (or its column absent) leaves the row unexplained.
                unexplained = pd.Series(False, index=frame.index)
                for column in ('measurement_boundary', 'boundary_note'):
                    if column in frame:
                        unexplained |= ~frame[column].map(lambda v: bool(text(v)))
                    else:
                        unexplained[:] = True
                row_keys = [identity_key(e, s) for e, s in zip(frame.entity_id, frame.reporting_scope)]
                missing = {key for key, bad in zip(row_keys, unexplained) if bad}
                for entity_id, scope in sorted(ambiguous):
                    if (entity_id, scope) in missing:
                        raise ImportError_(f'{entity_id}: existing source boundary is {ambiguous[(entity_id, scope)]}; explicitly supply measurement_boundary and boundary_note with evidence before replacing its observations')
            # Validate declared parents against the tenant-visible reporting units.
            # Parents in this upload win; otherwise the tenant's stored row beats PUBLIC.
            uploaded_kind = {}
            for entity_id, scope, kind in zip(prepared.entity_id, prepared.reporting_scope, prepared.measurement_boundary):
                uploaded_kind.setdefault((entity_id, scope), kind)
            declared = [(text(p), s) for p, s in zip(prepared.parent_entity_id, prepared.reporting_scope) if text(p)]
            stored_kind = self._lookup_boundaries(
                conn, tenant_id, list(dict.fromkeys(k for k in declared if k not in uploaded_kind)))
            for key in declared:
                parent_kind = uploaded_kind[key] if key in uploaded_kind else stored_kind.get(key)
                if parent_kind != 'AGGREGATED_DEVELOPMENT':
                    raise ImportError_(f'parent_entity_id {key[0]!r} is not a visible, explicitly aggregated reporting unit')
            keys = {tuple(r[k] for k in UPSERT_KEY) for r in before if r['tenant_id'] == tenant_id}
            updated = sum(tuple(row[k] for k in UPSERT_KEY) in keys for row in prepared.to_dict('records'))
            # Reuse already-read old metadata. Avoid four SQL lookups and four
            # DataFrame assignments for every property in a large upload.
            inherited = {}
            for row in before:
                fields = inherited.setdefault((row['entity_id'], row['reporting_scope']), {})
                for column in _METADATA:
                    if row[column] is not None:
                        fields.setdefault(column, row[column])
            identities = list(zip(prepared.entity_id, prepared.reporting_scope))
            columns = sorted(_METADATA)
            for column in columns:
                prepared[column] = [value if pd.notna(value) else inherited.get(key, {}).get(column)
                                    for key, value in zip(identities, prepared[column])]
            meta_updates = prepared[['entity_id', 'reporting_scope', *columns]].drop_duplicates(['entity_id','reporting_scope'])
            # COALESCE(new, old) only changes a stored tenant row when a non-null
            # new value differs. `before` holds every tenant row of the uploaded
            # entities, so skip the round trip for unchanged or brand-new entities.
            stored = {}
            for row in before:
                if row['tenant_id'] == tenant_id:
                    stored.setdefault((row['entity_id'], row['reporting_scope']), []).append(row)
            meta_updates = meta_updates[[
                any(value is not None and pd.notna(value) and old[c] != value
                    for old in stored.get((r['entity_id'], r['reporting_scope']), ())
                    for c, value in ((c, r[c]) for c in columns))
                for r in meta_updates.to_dict('records')]]
            conn.executemany('UPDATE observation SET ' + ','.join(f'{c}=COALESCE(?,{c})' for c in columns)
                             + ' WHERE tenant_id=? AND entity_id=? AND reporting_scope=?',
                             [(*[r[c] for c in columns], tenant_id, r['entity_id'], r['reporting_scope'])
                              for r in meta_updates.to_dict('records')])
            records = prepared.astype(object).where(pd.notna(prepared), None)
            targets = prepared[["entity_id", "entity_name", "reporting_scope", "reporting_year"]].drop_duplicates()
            targets = targets.astype(object).where(pd.notna(targets), None).to_dict('records')
            # Store the count and a short sample; the catalogue lists every target.
            summary = {"import_id": import_id, "inserted": len(prepared)-updated, "updated": updated,
                       "duplicates": len(frame)-len(prepared), "rejected": 0,
                       "target_count": len(targets), "targets": targets[:SUMMARY_TARGETS]}
            conn.executemany(_UPSERT, records.itertuples(index=False, name=None))
            natural = [k for k in UPSERT_KEY if k != 'tenant_id']
            after = {tuple(r[k] for k in natural): dict(r) for r in before}
            metadata = {(r['entity_id'], r['reporting_scope']): {c: r[c] for c in _METADATA if r[c] is not None}
                        for r in records.to_dict('records')}
            for row in after.values():
                if row['tenant_id'] == tenant_id:
                    row.update(metadata.get((row['entity_id'], row['reporting_scope']), {}))
            after.update({tuple(r[k] for k in natural): r for r in records.to_dict('records')})
            ordered_after = sorted(after.values(), key=lambda r: r['tenant_id'] != tenant_id)
            CohortStore(conn, tenant_id).update(before, ordered_after, MetricRegistry.from_yaml(metrics_path), load_peer_rules(rules_path))
            self.archive_import(conn, import_id, tenant_id, filename, body, summary, upload_job)
            conn.execute("UPDATE state SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
            conn.execute("INSERT INTO state(key,value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value=CAST(state.value AS INTEGER)+1",
                         ('revision:' + tenant_id,))
            if upload_job:
                completed = conn.execute("UPDATE upload_job SET status='SUCCEEDED',stage='READY',summary=?,original_csv=?,error=NULL,lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND tenant_id=? AND lease_token=?",
                             (json.dumps(summary), b'', job_id, tenant_id, token))
                if completed.rowcount != 1:
                    raise RuntimeError('Upload lease was superseded before commit')
        return summary

    @staticmethod
    def _lookup_boundaries(conn, tenant_id, identities, condition=''):
        """Map (entity_id, scope) -> measurement_boundary, tenant rows before PUBLIC."""
        found = {}
        for start in range(0, len(identities), 500):
            chunk = identities[start:start+500]
            rows = conn.execute(
                'SELECT entity_id,reporting_scope,measurement_boundary FROM observation WHERE tenant_id IN (?,?) '
                f'{condition} AND (entity_id,reporting_scope) IN (' + ','.join('(?,?)' for _ in chunk) + ') '
                'ORDER BY CASE WHEN tenant_id=? THEN 0 ELSE 1 END',
                (PUBLIC_TENANT, tenant_id, *[v for pair in chunk for v in pair], tenant_id))
            for row in rows:
                found.setdefault((row['entity_id'], row['reporting_scope']), row['measurement_boundary'])
        return found

    def archive_import(self, conn, import_id, tenant_id, filename, body, summary, upload_job):
        conn.execute("INSERT INTO data_import (import_id, tenant_id, filename, original_csv, summary) VALUES (?, ?, ?, ?, ?)",
                     (import_id, tenant_id, filename, body, json.dumps(summary)))

    @staticmethod
    def read_upload(row):
        return row['original_csv']

    @staticmethod
    def _visible_records(conn, tenant_id, table=None, predicate=None):
        columns = ','.join('o.' + c for c in FRAME_COLUMNS)
        source = f'{table} c CROSS JOIN observation o' if table else 'observation o'
        condition = f' AND {predicate}' if predicate else ''
        rows = conn.execute(f'SELECT {columns} FROM {source} WHERE o.tenant_id IN (?,?){condition} '
                            'ORDER BY CASE WHEN o.tenant_id=? THEN 0 ELSE 1 END',
                            (PUBLIC_TENANT, tenant_id, tenant_id)).fetchall()
        natural = [k for k in UPSERT_KEY if k != 'tenant_id']
        result = {}
        for row in rows:
            result.setdefault(tuple(row[k] for k in natural), dict(row))
        return list(result.values())

    def _affected(self, conn, tenant_id, prepared):
        conn.execute('CREATE TEMP TABLE changed_entity (entity_id TEXT,reporting_scope TEXT,PRIMARY KEY(entity_id,reporting_scope))')
        conn.executemany('INSERT OR IGNORE INTO changed_entity VALUES (?,?)',
                         prepared[['entity_id', 'reporting_scope']].itertuples(index=False, name=None))
        previous = self._visible_records(conn, tenant_id, 'changed_entity', 'c.entity_id=o.entity_id AND c.reporting_scope=o.reporting_scope')
        groups = {group_key(r) for r in previous + prepared.to_dict('records')}
        conn.execute('CREATE TEMP TABLE changed_group (scope TEXT,year INTEGER,metric TEXT,member TEXT,PRIMARY KEY(scope,year,metric,member))')
        conn.executemany('INSERT OR IGNORE INTO changed_group VALUES (?,?,?,?)', groups)
        # Unary + removes the temporary TEXT column affinity so SQLite can use
        # the expression index's final key instead of scanning a whole cohort.
        return self._visible_records(conn, tenant_id, 'changed_group', "c.scope=o.reporting_scope AND c.year=o.reporting_year AND c.metric=o.metric_code AND COALESCE(NULLIF(o.parent_entity_id,''),o.entity_id)=+c.member")

    def _statistics_signature(self, conn, metrics_path, rules_path):
        seed = conn.execute("SELECT value FROM state WHERE key='baseline'").fetchone()[0]
        algorithm = b''.join(Path(__file__).with_name(name).read_bytes() for name in
                             ('cohort_store.py', 'boundaries.py', 'metrics.py', 'peers.py', 'local_store.py', 'postgres_store.py'))
        return hashlib.sha256(seed.encode() + Path(metrics_path).read_bytes() + Path(rules_path).read_bytes() + algorithm).hexdigest()

    def prepare_statistics(self, metrics_path, rules_path):
        """Worker-only bootstrap; persisted across restarts. Rebuild on config/seed changes."""
        with self.connection() as conn:
            signature = self._statistics_signature(conn, metrics_path, rules_path)
            if conn.execute('SELECT 1 FROM cohort_meta WHERE signature=?', (signature,)).fetchone():
                return
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT 1 FROM cohort_meta WHERE signature=?', (signature,)).fetchone():
                return
            conn.execute('DELETE FROM cohort_value')
            conn.execute('DELETE FROM cohort_stats')
            conn.execute('DELETE FROM cohort_meta')
            registry, rules = MetricRegistry.from_yaml(metrics_path), load_peer_rules(rules_path)
            public = self._visible_records(conn, PUBLIC_TENANT)
            CohortStore(conn, PUBLIC_TENANT).update([], public, registry, rules)
            tenants = [r[0] for r in conn.execute('SELECT DISTINCT tenant_id FROM observation WHERE tenant_id<>?', (PUBLIC_TENANT,))]
            for tenant in tenants:
                CohortStore(conn, tenant).update(public, self._visible_records(conn, tenant), registry, rules)
            conn.execute('INSERT INTO cohort_meta VALUES (?)', (signature,))

    def report(self, tenant_id, entity_id, year, scope, metrics_path, rules_path):
        """Read target + parent evidence and published statistics in one SQL snapshot."""
        from .contract import EntityNotFound, analyse_dataframe_to_contract
        from .gap_analysis import _analyse_metric, metric_result
        from .schemas import ReportingScope
        with self.connection(tenant_id) as conn:
            conn.execute('BEGIN')
            signature = self._statistics_signature(conn, metrics_path, rules_path)
            if not conn.execute('SELECT 1 FROM cohort_meta WHERE signature=?', (signature,)).fetchone():
                return None
            if year is None:
                year = conn.execute('SELECT MAX(reporting_year) FROM observation WHERE tenant_id IN (?,?) AND entity_id=? AND reporting_scope=?',
                                    (PUBLIC_TENANT, tenant_id, entity_id, scope)).fetchone()[0]
            rows = conn.execute(f'SELECT {_COLUMNS} FROM observation WHERE tenant_id IN (?,?) AND entity_id=? AND reporting_scope=? AND reporting_year=? '
                                'ORDER BY CASE WHEN tenant_id=? THEN 1 ELSE 0 END',
                                (PUBLIC_TENANT, tenant_id, entity_id, scope, year, tenant_id)).fetchall()
            if not rows:
                raise EntityNotFound(f'entity {entity_id!r} not found')
            records = [dict(r) for r in rows]
            for parent in {r['parent_entity_id'] for r in rows if r['parent_entity_id']}:
                records += [dict(r) for r in conn.execute(f'SELECT {_COLUMNS} FROM observation WHERE tenant_id IN (?,?) AND entity_id=? AND reporting_scope=? AND reporting_year=? ORDER BY CASE WHEN tenant_id=? THEN 1 ELSE 0 END',
                                                         (PUBLIC_TENANT, tenant_id, parent, scope, year, tenant_id))]
            registry, rules = MetricRegistry.from_yaml(metrics_path), load_peer_rules(rules_path)
            selector, index = PeerSelector(rules), CohortStore(conn, tenant_id)
            def evaluate(target, spec):
                metric = target.metrics.get(spec.name)
                if metric is None:
                    return _analyse_metric(target, [], spec, selector)
                query = dict(reporting_scope=scope, reporting_year=year, metric_code=spec.name,
                             canonical_unit=metric.canonical_unit, measurement_boundary=metric.measurement_boundary,
                             member=metric.measurement_group_id or entity_id, property_type=target.property_type,
                             region=target.region, value=metric.value)
                result = index.evaluate(query, rules, metric.direction.value)
                if result is None:
                    return _analyse_metric(target, [], spec, selector)
                stats = {k: result[k] for k in ('count', 'median', 'mean')}
                return metric_result(target, spec, result['rule'], stats, result['rank'], result['percentile'])
            frame = pd.DataFrame(records).drop_duplicates([k for k in UPSERT_KEY if k != 'tenant_id'], keep='last')
            frame = frame.loc[frame.tenant_id.eq(tenant_id).astype(int).sort_values(ascending=False, kind='stable').index]
            result = analyse_dataframe_to_contract(frame, entity_id, metrics_path, rules_path, year,
                                                   ReportingScope(scope).value, tenant_id, metric_evaluator=evaluate)
            revision = conn.execute('SELECT value FROM state WHERE key=?', ('revision:' + tenant_id,)).fetchone()
            result['data_revision'] = int(revision[0]) if revision else 0
            result['statistics_version'] = signature
            return result

    def catalogue_version(self, tenant_id):
        """Cheap token that changes whenever this tenant's catalogue can change.

        Tenant uploads bump ``revision:<tenant>``; a public publication changes the
        ``baseline`` digest and the statistics signature in ``cohort_meta``.
        """
        with self.connection(tenant_id) as conn:
            return self._data_version(conn, tenant_id)

    @staticmethod
    def _data_version(conn, tenant_id):
        state = conn.execute("SELECT key,value FROM state WHERE key IN ('baseline',?) ORDER BY key",
                             ('revision:' + tenant_id,)).fetchall()
        meta = conn.execute('SELECT signature FROM cohort_meta ORDER BY signature').fetchall()
        return tuple((row[0], row[1]) for row in state) + tuple(row[0] for row in meta)

    def catalogue(self, tenant_id, scope=None):
        """SQL projection, not a Python groupby over every observation."""
        with self.connection(tenant_id) as conn:
            rows = conn.execute("""
                WITH candidates AS (
                    SELECT *,ROW_NUMBER() OVER (
                        PARTITION BY entity_id,reporting_scope,reporting_year,metric_code
                        ORDER BY CASE WHEN tenant_id=? THEN 1 ELSE 0 END DESC) AS priority
                    FROM observation WHERE tenant_id IN ('PUBLIC',?)
                ), visible AS (
                    SELECT *,ROW_NUMBER() OVER (PARTITION BY entity_id,reporting_scope
                        ORDER BY reporting_year DESC,CASE WHEN tenant_id=? THEN 1 ELSE 0 END DESC,metric_code) AS identity_row
                    FROM candidates WHERE priority=1
                )
                SELECT entity_id,reporting_scope,
                    MAX(CASE WHEN identity_row=1 THEN entity_name END) AS entity_name,
                    MAX(CASE WHEN identity_row=1 THEN postal_code END) AS postal_code,
                    MAX(CASE WHEN identity_row=1 THEN property_type END) AS property_type,
                    MAX(CASE WHEN identity_row=1 THEN region END) AS region,
                    MAX(CASE WHEN identity_row=1 THEN COALESCE(measurement_boundary,'SOURCE_ASSET') END) AS measurement_boundary,
                    MAX(CASE WHEN identity_row=1 THEN parent_entity_id END) AS parent_entity_id,
                    GROUP_CONCAT(DISTINCT reporting_year) AS years,
                    GROUP_CONCAT(DISTINCT CASE WHEN standardised_value IS NOT NULL
                        AND comparability_status IN ('COMPARABLE','UNIT_CONVERTED')
                        AND COALESCE(measurement_boundary,'SOURCE_ASSET') IN ('SOURCE_ASSET','AGGREGATED_DEVELOPMENT')
                        THEN reporting_year END) AS usable
                FROM visible WHERE (? IS NULL OR reporting_scope=?) GROUP BY entity_id,reporting_scope
                ORDER BY reporting_scope,COALESCE(property_type,''),entity_id
            """, (tenant_id, tenant_id, tenant_id, scope, scope)).fetchall()
        result = []
        for row in rows:
            body = dict(row)
            years = sorted(map(int, body.pop('years').split(',')), reverse=True)
            usable = sorted(map(int, (body.pop('usable') or '').split(',')), reverse=True) if row['usable'] else []
            body.update(scope=body.pop('reporting_scope'), reporting_years=years, latest_reporting_year=years[0],
                        usable_reporting_years=usable, data_availability='AVAILABLE' if usable else 'NO_COMPARABLE_VALUES')
            body['entity_name'] = body['entity_name'] or body['entity_id']
            body['property_type'], body['region'] = body['property_type'] or '', body['region'] or ''
            result.append(body)
        return result

    @staticmethod
    def _job(row):
        return {"job_id": row['job_id'], "status": row['status'], "error": row['error'],
                "result": json.loads(row['result']) if row['result'] else None,
                "data_revision": row['data_revision'], "created_at": row['created_at']}

    def get_analysis(self, tenant_id, job_id):
        with self.connection(tenant_id) as conn:
            row = conn.execute("SELECT * FROM analysis_job WHERE tenant_id=? AND job_id=?", (tenant_id, job_id)).fetchone()
            return self._job(row) if row else None

