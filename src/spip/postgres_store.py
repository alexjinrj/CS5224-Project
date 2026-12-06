"""Single-database PostgreSQL runtime, sharing the tested incremental engine.

Only controlled application SQL passes through Connection. Public partitions
are operator-owned; application logins cannot bypass the parent's RLS.
"""
from contextlib import contextmanager
import hashlib
import json
import os

import pandas as pd
import psycopg
from psycopg import sql

from . import db_pool
from .datastore import FRAME_COLUMNS, _TtlCache
from .import_baseline import UPSERT_KEY
from .local_store import LocalStore
from .cohort_store import group_key
from .jobs import S3Uploader


class Record:
    def __init__(self, names, values):
        self.data = dict(zip(names, values))
        self.values = tuple(values)

    def keys(self):
        return self.data.keys()

    def __getitem__(self, key):
        return self.values[key] if isinstance(key, int) else self.data[key]

    def __iter__(self):
        return iter(self.values)


def records(cursor):
    names = [column.name for column in cursor.description or []]
    return lambda values: Record(names, values)


class Connection:
    def __init__(self, conn, store, tenant, write_scope='queue'):
        self.raw, self.store, self.tenant = conn, store, tenant
        self.write_scope = write_scope

    @staticmethod
    def statement(statement):
        statement = statement.replace('GROUP_CONCAT(DISTINCT reporting_year)', "string_agg(DISTINCT reporting_year::text, ',')")
        statement = statement.replace('GROUP_CONCAT(DISTINCT CASE WHEN', 'string_agg(DISTINCT CAST(CASE WHEN')
        statement = statement.replace('THEN reporting_year END) AS usable', "THEN reporting_year END AS text), ',') AS usable")
        statement = statement.replace('(? IS NULL', '(CAST(? AS text) IS NULL')
        statement = statement.replace("ORDER BY reporting_scope,COALESCE(property_type,''),entity_id", 'ORDER BY reporting_scope,5 NULLS FIRST,entity_id')
        return statement.replace('?', '%s')

    def execute(self, statement, params=()):
        if statement == 'BEGIN':
            return self.raw.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        if statement == 'BEGIN IMMEDIATE':
            self.raw.execute('SELECT pg_advisory_xact_lock_shared(5224,3)')
            self.raw.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,5224))', (self.write_scope+':'+(self.tenant or ''),))
            self.store.verify_version(self)
            return self.raw.execute('SELECT 1')
        if statement.startswith('SELECT status,lease_token,lease_until FROM upload_job'):
            statement += ' FOR UPDATE'
        elif statement.startswith('SELECT * FROM upload_job WHERE tenant_id=? AND job_id=?'):
            statement += ' FOR UPDATE SKIP LOCKED'
        return self.raw.execute(self.statement(statement), params)

    def executemany(self, statement, rows):
        cursor = self.raw.cursor()
        cursor.executemany(self.statement(statement), rows)
        return cursor

    def now(self):
        return self.raw.execute('SELECT extract(epoch FROM clock_timestamp())::double precision').fetchone()[0]


class PostgresStore(LocalStore):
    cloud_uploads = True
    def __init__(self, url, uploader=None):
        self.url = url
        self.uploader = uploader or S3Uploader(os.environ.get('SPIP_TENANT_DATA_BUCKET', ''))
        # Bounded: one visible frame per active tenant version (tens of MB at most each).
        self._cache = _TtlCache(float(os.environ.get('SPIP_FRAME_CACHE_SECONDS', '300')),
                                int(os.environ.get('SPIP_FRAME_CACHE_MAX', '16')))
        self.metrics = os.environ.get('SPIP_METRICS', 'config/metrics.yaml')
        self.rules = os.environ.get('SPIP_RULES', 'config/peer_rules.yaml')

    @contextmanager
    def connection(self, tenant_id=None, write_scope='queue'):
        with db_pool.connection(self.url) as conn:
            conn.row_factory = records
            conn.execute('SET LOCAL search_path TO runtime, pg_catalog')
            conn.execute(sql.SQL('SET LOCAL app.tenant_id = {}').format(sql.Literal(tenant_id or '')))
            yield Connection(conn, self, tenant_id, write_scope)

    def renew_lease(self, tenant, job_id, token, seconds):
        with self.connection(tenant) as conn:
            changed = conn.execute('''WITH candidate AS (
                SELECT job_id FROM upload_job WHERE tenant_id=? AND job_id=? AND lease_token=? AND status='RUNNING'
                FOR UPDATE SKIP LOCKED)
                UPDATE upload_job j SET lease_until=extract(epoch FROM clock_timestamp())+?
                FROM candidate c WHERE j.job_id=c.job_id''', (tenant,job_id,token,seconds)).rowcount
            if changed:
                return True
            # A live import holds the row lock throughout its atomic write.
            # That lock itself prevents takeover; keep extending SQS visibility.
            row = conn.execute('SELECT status,lease_token FROM upload_job WHERE tenant_id=? AND job_id=?', (tenant,job_id)).fetchone()
            return bool(row and row['status']=='RUNNING' and row['lease_token']==token)

    def verify_version(self, conn):
        signature = self._statistics_signature(conn, self.metrics, self.rules)
        if not conn.execute('SELECT 1 FROM cohort_meta WHERE signature=?', (signature,)).fetchone():
            raise RuntimeError('Runtime statistics version mismatch; an operator rebuild is required')

    def prepare_statistics(self, metrics_path, rules_path):
        # Workers never rebuild or delete shared statistics during a rollout.
        with self.connection() as conn:
            self.verify_version(conn)

    def reserve_dispatch(self):
        with self.connection() as conn:
            rows = conn.execute('SELECT * FROM reserve_dispatch()').fetchall()
            return [dict(kind='SPIP_IMPORT_V1', **dict(row)) for row in rows]

    @staticmethod
    def _visible(conn, tenant_id, scope=None, year=None):
        statement = 'SELECT ' + ','.join(FRAME_COLUMNS) + ' FROM observation WHERE tenant_id IN (?,?)'
        params = ['PUBLIC', tenant_id]
        for column, value in [('reporting_scope', scope), ('reporting_year', year)]:
            if value is not None:
                statement += f' AND {column}=?'
                params.append(value)
        statement += ' ORDER BY CASE WHEN tenant_id=? THEN 0 ELSE 1 END'
        params.append(tenant_id)
        rows = [dict(row) for row in conn.execute(statement, params)]
        return pd.DataFrame(rows, columns=FRAME_COLUMNS).drop_duplicates([k for k in UPSERT_KEY if k != 'tenant_id'], keep='first')

    def load(self, tenant_id):
        """Tenant-visible frame, cached per data version; one loader per version.

        The version is read before the frame, so a cached frame is never older
        than its key: any later upload or publication changes the key and misses.
        """
        with self.connection(tenant_id) as conn:
            version = self._data_version(conn, tenant_id)
        return self._cache.get_or_load((tenant_id, version), lambda: self._load_frame(tenant_id))

    def _load_frame(self, tenant_id):
        with self.connection(tenant_id) as conn:
            conn.execute('BEGIN')
            return self._visible(conn, tenant_id)

    def _affected(self, conn, tenant_id, prepared):
        identities = list(prepared[['entity_id','reporting_scope']].drop_duplicates().itertuples(index=False, name=None))
        previous = []
        columns = ','.join(FRAME_COLUMNS)
        for start in range(0, len(identities), 500):
            chunk = identities[start:start+500]
            previous.extend(dict(row) for row in conn.execute(
                f'SELECT {columns} FROM observation WHERE tenant_id IN (?,?) AND (entity_id,reporting_scope) IN ('
                + ','.join('(?,?)' for _ in chunk) + ') ORDER BY CASE WHEN tenant_id=? THEN 0 ELSE 1 END',
                ('PUBLIC', tenant_id, *[v for pair in chunk for v in pair], tenant_id)))
        groups = list({group_key(row) for row in previous + prepared.to_dict('records')})
        visible = {}
        natural = [key for key in UPSERT_KEY if key != 'tenant_id']
        for start in range(0, len(groups), 500):
            chunk = groups[start:start+500]
            rows = conn.execute(f'SELECT {columns} FROM observation WHERE tenant_id IN (?,?) AND '
                "(reporting_scope,reporting_year,metric_code,COALESCE(NULLIF(parent_entity_id,''),entity_id)) IN ("
                + ','.join('(?,?,?,?)' for _ in chunk) + ') ORDER BY CASE WHEN tenant_id=? THEN 0 ELSE 1 END',
                ('PUBLIC', tenant_id, *[v for group in chunk for v in group], tenant_id))
            for row in rows:
                visible.setdefault(tuple(row[key] for key in natural), dict(row))
        return list(visible.values())

    def archive_import(self, conn, import_id, tenant_id, filename, body, summary, upload_job):
        if not upload_job:
            raise ValueError('Cloud imports must reference a versioned S3 upload job')
        conn.execute('''INSERT INTO data_import(import_id,tenant_id,filename,original_csv,summary)
            SELECT ?,tenant_id,filename,original_csv,? FROM upload_job WHERE job_id=? AND tenant_id=?''',
            (import_id, json.dumps(summary), upload_job[0], tenant_id))

    def read_upload(self, row):
        source = json.loads(bytes(row['original_csv']))
        response = self.uploader.client.get_object(Bucket=self.uploader.bucket, Key=source['key'], VersionId=source['version_id'])
        with response['Body'] as stream:
            body = stream.read(source['size'] + 1)
        if len(body) != source['size'] or hashlib.sha256(body).hexdigest() != source['sha256']:
            raise ValueError('Uploaded object does not match its confirmed length/checksum')
        return body

    def get_analysis(self, tenant_id, job_id):
        return None  # Legacy history remains in app.ingestion_job, never fabricated.


def publish_runtime(url, public_url, baseline_path, metrics='config/metrics.yaml', rules_path='config/peer_rules.yaml'):
    """Operator-only atomic publication. Application workers cannot call this.

    The exclusive lock drains writers; PostgreSQL MVCC keeps the previous
    publication visible to readers until the entire rebuild commits.
    """
    from .datastore import _normalise, PostgresDataSource
    from .local_store import _UPSERT
    from .cohort_store import CohortStore
    from .metrics import MetricRegistry
    from .peers import load_peer_rules
    store = PostgresStore(url)
    old_public = PostgresDataSource._query(public_url, 'SELECT '+','.join(FRAME_COLUMNS)+' FROM app.observation WHERE tenant_id=%s', ('PUBLIC',))
    seed = _normalise(pd.read_csv(baseline_path, dtype={'entity_id':str,'postal_code':str}))
    seed = seed[seed.tenant_id.isna() | seed.tenant_id.eq('PUBLIC')].copy()
    seed['tenant_id'] = 'PUBLIC'
    seed['reporting_scope'] = seed.reporting_scope.str.lower()
    combined = pd.concat([old_public, seed], ignore_index=True).drop_duplicates(list(UPSERT_KEY), keep='last')
    combined = combined.astype(object).where(pd.notna(combined), None)
    with store.connection() as conn:
        conn.raw.execute('SELECT pg_advisory_xact_lock(5224,3)')
        if conn.execute("SELECT 1 FROM upload_job WHERE status='RUNNING' LIMIT 1").fetchone():
            raise RuntimeError('Drain or recover running imports before publishing statistics')
        conn.execute("DELETE FROM observation WHERE tenant_id='PUBLIC'")
        conn.executemany(_UPSERT, combined.itertuples(index=False, name=None))
        if not conn.execute("SELECT 1 FROM state WHERE key='legacy_copied'").fetchone():
            conn.execute('INSERT INTO observation('+','.join(FRAME_COLUMNS)+') SELECT '+','.join(FRAME_COLUMNS)
                         + " FROM app.observation WHERE tenant_id<>'PUBLIC' ON CONFLICT DO NOTHING")
            conn.execute('''UPDATE observation private SET measurement_boundary='UNRESOLVED',
                comparability_status='BOUNDARY_MISMATCH',
                boundary_note='Legacy private observation overlaps a shared or unresolved source boundary; evidence is required.'
                FROM observation source WHERE source.tenant_id='PUBLIC' AND private.tenant_id<>'PUBLIC'
                AND private.entity_id=source.entity_id AND private.reporting_scope=source.reporting_scope
                AND COALESCE(private.measurement_boundary,'SOURCE_ASSET')='SOURCE_ASSET'
                AND COALESCE(private.boundary_note,'')=''
                AND source.measurement_boundary IN ('UNRESOLVED','COMBINED_COMPONENT','AGGREGATED_DEVELOPMENT')''')
            conn.execute("INSERT INTO state VALUES ('legacy_copied','1')")
        public = store._visible_records(conn, 'PUBLIC')
        digest = hashlib.sha256(json.dumps(sorted(public, key=lambda row: tuple(str(row[k]) for k in UPSERT_KEY)), sort_keys=True).encode()).hexdigest()
        conn.execute("INSERT INTO state VALUES ('baseline',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (digest,))
        conn.execute('DELETE FROM cohort_value')
        conn.execute('DELETE FROM cohort_stats')
        registry, rules = MetricRegistry.from_yaml(metrics), load_peer_rules(rules_path)
        CohortStore(conn, 'PUBLIC').update([], public, registry, rules)
        tenants = [row[0] for row in conn.execute("SELECT DISTINCT tenant_id FROM observation WHERE tenant_id<>'PUBLIC'")]
        for tenant in tenants:
            CohortStore(conn, tenant).update(public, store._visible_records(conn, tenant), registry, rules)
        signature = store._statistics_signature(conn, metrics, rules_path)
        conn.execute('DELETE FROM cohort_meta')
        conn.execute('INSERT INTO cohort_meta VALUES (?)', (signature,))
    return dict(public_observations=len(public), private_tenants=len(tenants), statistics_version=signature)
