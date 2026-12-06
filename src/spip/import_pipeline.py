"""Durable upload outbox and SQS consumer; no computation runs in the API.

SQLite is shared by the two local processes. The SQS envelope contains only
server-assigned IDs; CSV bytes, tenant identity and results live in SQL.
"""
from __future__ import annotations

from io import BytesIO
import hashlib
import json
import logging
import os
import random
import time
import uuid

import pandas as pd

from .import_baseline import ImportError_
from .jobs import IdempotencyConflict

KIND = 'SPIP_IMPORT_V1'
TERMINAL = {'SUCCEEDED', 'FAILED'}
MAX_ATTEMPTS = 5
LEASE_SECONDS = int(os.environ.get('SPIP_IMPORT_LEASE_SECONDS', '900'))
DELIVERY_SECONDS = 300
# Back-off before redispatching after a transient failure, so a brief outage
# (database failover, S3 throttling) does not burn every attempt at once.
RETRY_BASE_SECONDS = 10
RETRY_MAX_SECONDS = 300
_UNCHECKED = object()
PUBLIC_COLUMNS = 'job_id,filename,status,stage,error,created_at,updated_at,summary'
SCHEMA = """
CREATE TABLE IF NOT EXISTS upload_job (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT UNIQUE NOT NULL,
    tenant_id TEXT NOT NULL, filename TEXT NOT NULL, original_csv BLOB NOT NULL,
    idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED', stage TEXT NOT NULL DEFAULT 'QUEUED',
    dispatch_status TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
    dispatch_token TEXT, dispatch_until REAL NOT NULL DEFAULT 0,
    lease_token TEXT, lease_until REAL, summary TEXT, error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(tenant_id,idempotency_key)
);
CREATE INDEX IF NOT EXISTS upload_job_tenant_order ON upload_job(tenant_id,sequence,status);
CREATE INDEX IF NOT EXISTS upload_job_outbox ON upload_job(dispatch_status,status,sequence);
CREATE INDEX IF NOT EXISTS upload_job_unfinished ON upload_job(tenant_id,sequence)
    WHERE status NOT IN ('SUCCEEDED','FAILED');
"""


def clock(conn):
    return conn.now() if hasattr(conn, 'now') else time.time()


def retry_delay(attempts):
    """Exponential back-off with jitter: half to all of base * 2^(attempts-1), capped."""
    ceiling = min(RETRY_BASE_SECONDS * 2 ** max(attempts - 1, 0), RETRY_MAX_SECONDS)
    return ceiling * random.uniform(0.5, 1.0)


class UploadJobs:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def public(row):
        if row is None:
            return None
        summary = json.loads(row['summary']) if row['summary'] else None
        if summary:
            summary.setdefault('target_count', len(summary['targets']))  # older full-list summaries
            summary['targets'] = summary['targets'][:20]
        return {**{key: row[key] for key in ('job_id', 'filename', 'status', 'stage', 'error', 'created_at', 'updated_at')}, 'summary': summary}

    def submit(self, tenant, body, filename, key, request_hash=None):
        if tenant == 'PUBLIC':
            raise ValueError('Upload into a private tenant, not the public baseline.')
        fingerprint = request_hash or hashlib.sha256(body).hexdigest()
        with self.store.connection(tenant) as conn:
            conn.execute('BEGIN IMMEDIATE')
            previous = conn.execute(f'SELECT {PUBLIC_COLUMNS},request_hash FROM upload_job WHERE tenant_id=? AND idempotency_key=?', (tenant, key)).fetchone()
            if previous:
                if previous['request_hash'] != fingerprint:
                    raise IdempotencyConflict('Upload key was already used for different file contents.')
                return self.public(previous)
            job_id = str(uuid.uuid4())
            conn.execute('INSERT INTO upload_job(job_id,tenant_id,filename,original_csv,idempotency_key,request_hash) VALUES (?,?,?,?,?,?)',
                         (job_id, tenant, filename, body, key, fingerprint))
            return self.public(conn.execute(f'SELECT {PUBLIC_COLUMNS} FROM upload_job WHERE job_id=?', (job_id,)).fetchone())

    def get(self, tenant, job_id):
        with self.store.connection(tenant) as conn:
            return self.public(conn.execute(f'SELECT {PUBLIC_COLUMNS} FROM upload_job WHERE tenant_id=? AND job_id=?', (tenant, job_id)).fetchone())

    def recent(self, tenant):
        with self.store.connection(tenant) as conn:
            return [self.public(r) for r in conn.execute(f'SELECT {PUBLIC_COLUMNS} FROM upload_job WHERE tenant_id=? ORDER BY sequence DESC LIMIT 20', (tenant,))]

    def dispatch(self, queue):
        # Only the earliest unfinished upload per tenant can be dispatched.
        # Reserve before network I/O so multiple API/worker dispatchers cannot
        # repeatedly send the same head. A lost send/receipt is redispatched
        # after its SQL deadline, even if SQS expired or dead-lettered it.
        messages = self.store.reserve_dispatch() if hasattr(self.store, 'reserve_dispatch') else self._reserve()
        for index, message in enumerate(messages):
            try:
                queue.send(message)
            except Exception:
                # Send can fail after SQS accepted it. Invalidate this delivery
                # generation; its eventual duplicate cannot claim the next one.
                for pending in messages[index:]:
                    with self.store.connection(pending['tenant_id']) as conn:
                        conn.execute("""UPDATE upload_job SET dispatch_status='PENDING',dispatch_token=NULL,dispatch_until=0
                            WHERE job_id=? AND tenant_id=? AND dispatch_token=? AND status='QUEUED'""",
                            (pending['job_id'], pending['tenant_id'], pending['dispatch_token']))
                raise
            with self.store.connection(message['tenant_id']) as conn:
                conn.execute("""UPDATE upload_job SET dispatch_status='SENT'
                    WHERE job_id=? AND tenant_id=? AND dispatch_token=? AND status='QUEUED'""",
                    (message['job_id'], message['tenant_id'], message['dispatch_token']))

    def _reserve(self):
        now = time.time()
        with self.store.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._recover_expired(conn, now)
            rows = conn.execute("""SELECT j.job_id,j.tenant_id FROM upload_job j
                WHERE j.status='QUEUED' AND j.dispatch_until<=?
                AND NOT EXISTS (SELECT 1 FROM upload_job earlier
                    WHERE earlier.tenant_id=j.tenant_id AND earlier.sequence<j.sequence
                    AND earlier.status NOT IN ('SUCCEEDED','FAILED'))
                ORDER BY j.sequence LIMIT 20""", (now,)).fetchall()
            messages = []
            for row in rows:
                token = str(uuid.uuid4())
                conn.execute("UPDATE upload_job SET dispatch_token=?,dispatch_until=? WHERE job_id=? AND tenant_id=?",
                             (token, now + DELIVERY_SECONDS, row['job_id'], row['tenant_id']))
                messages.append(dict(kind=KIND, job_id=row['job_id'], tenant_id=row['tenant_id'], dispatch_token=token))
        return messages

    @staticmethod
    def _recover_expired(conn, now):
        conn.execute("""UPDATE upload_job SET
            status=CASE WHEN attempts>=? THEN 'FAILED' ELSE 'QUEUED' END,
            stage=CASE WHEN attempts>=? THEN 'FAILED' ELSE 'QUEUED' END,
            error=CASE WHEN attempts>=? THEN 'Processing lease expired after retries.' ELSE 'Processing lease expired; retrying.' END,
            dispatch_status='PENDING',dispatch_token=NULL,dispatch_until=0,
            lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP
            WHERE status='RUNNING' AND COALESCE(lease_until,0)<=?""",
            (MAX_ATTEMPTS, MAX_ATTEMPTS, MAX_ATTEMPTS, now))

    def claim(self, tenant, job_id, lease_seconds=LEASE_SECONDS, dispatch_token=_UNCHECKED):
        with self.store.connection(tenant) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM upload_job WHERE tenant_id=? AND job_id=?', (tenant, job_id)).fetchone()
            if not row or row['status'] in TERMINAL:
                return None
            if dispatch_token is not _UNCHECKED and row['dispatch_token'] != dispatch_token:
                return None
            if row['status'] == 'RUNNING' and (row['lease_until'] or 0) > clock(conn):
                return None
            # Standard SQS may reorder deliveries. Keep uploads in tenant order
            # so an older file can never overwrite a more recent correction.
            if conn.execute("SELECT 1 FROM upload_job WHERE tenant_id=? AND sequence<? AND status NOT IN ('SUCCEEDED','FAILED') LIMIT 1", (tenant, row['sequence'])).fetchone():
                return None
            if row['attempts'] >= MAX_ATTEMPTS:
                conn.execute("UPDATE upload_job SET status='FAILED',stage='FAILED',error='Processing failed after retries.',lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND tenant_id=?",
                             (job_id, tenant))
                return None
            token = str(uuid.uuid4())
            conn.execute("UPDATE upload_job SET status='RUNNING',stage='PROCESSING',attempts=attempts+1,lease_token=?,lease_until=?,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND tenant_id=?",
                         (token, clock(conn) + lease_seconds, job_id, tenant))
            return dict(row), token

    def renew(self, tenant, job_id, token, lease_seconds=LEASE_SECONDS):
        if hasattr(self.store, 'renew_lease'):
            return self.store.renew_lease(tenant,job_id,token,lease_seconds)
        with self.store.connection(tenant) as conn:
            return conn.execute("""UPDATE upload_job SET lease_until=?
                WHERE tenant_id=? AND job_id=? AND lease_token=? AND status='RUNNING'""",
                (clock(conn) + lease_seconds, tenant, job_id, token)).rowcount == 1

    def settle(self, envelope, dead_letter=False):
        """Commit recovery before ACK. Unknown/malformed DLQ records are retained.

        A live owner may safely ACK a duplicate source receipt: if it crashes,
        the SQL lease recovers the work. Keep DLQ evidence while that owner runs.
        """
        validate_envelope(envelope)
        with self.store.connection(envelope['tenant_id']) as conn:
            conn.execute('BEGIN IMMEDIATE')
            # Wait for the row lock (PostgreSQL rewrites this prefix to FOR UPDATE). The claim
            # query becomes SKIP LOCKED, which would make a busy row look missing here.
            conn.execute('SELECT status,lease_token,lease_until FROM upload_job WHERE tenant_id=? AND job_id=?',
                         (envelope['tenant_id'], envelope['job_id']))
            row = conn.execute('SELECT * FROM upload_job WHERE job_id=? AND tenant_id=?',
                               (envelope['job_id'], envelope['tenant_id'])).fetchone()
            if row is None:
                return False
            if row['status'] in TERMINAL:
                return True
            if row['status'] == 'RUNNING' and (row['lease_until'] or 0) > clock(conn):
                return not dead_letter
            if row['dispatch_token'] != envelope.get('dispatch_token'):
                return True  # stale delivery; current generation/outbox owns recovery
            if row['status'] not in {'QUEUED', 'RUNNING'}:
                return False
            exhausted = row['attempts'] >= MAX_ATTEMPTS
            conn.execute("""UPDATE upload_job SET status=?,stage=?,
                error=?,dispatch_status='PENDING',dispatch_token=NULL,dispatch_until=0,
                lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE job_id=? AND tenant_id=?""",
                ('FAILED' if exhausted else 'QUEUED', 'FAILED' if exhausted else 'QUEUED',
                 'Processing failed after retries.' if exhausted else row['error'], row['job_id'], row['tenant_id']))
            return True

    def fail(self, tenant, job_id, token, error, retry=False, attempts=1):
        with self.store.connection(tenant) as conn:
            # A retry is redispatched only after its back-off (dispatch_until, on the database clock).
            until = clock(conn) + retry_delay(attempts) if retry else 0
            conn.execute("UPDATE upload_job SET status=?,stage=?,error=?,lease_token=NULL,lease_until=NULL,dispatch_status='PENDING',dispatch_token=NULL,dispatch_until=?,updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND tenant_id=? AND lease_token=? AND status='RUNNING'",
                         ('QUEUED' if retry else 'FAILED', 'QUEUED' if retry else 'FAILED', error, until, job_id, tenant, token))


def validate_envelope(envelope):
    if not isinstance(envelope, dict) or envelope.get('kind') != KIND or any(not isinstance(envelope.get(k), str) or not envelope[k] for k in ('tenant_id', 'job_id')):
        raise ValueError('Invalid import task envelope')
    if envelope.get('dispatch_token') is not None and not isinstance(envelope['dispatch_token'], str):
        raise ValueError('Invalid import task envelope')


def process_import(store, envelope, metrics_path, rules_path, on_claim=None):
    validate_envelope(envelope)
    jobs = UploadJobs(store)
    tenant, job_id = envelope['tenant_id'], envelope['job_id']
    claimed = jobs.claim(tenant, job_id, dispatch_token=envelope.get('dispatch_token'))
    if claimed:
        row, token = claimed
        try:
            if on_claim:
                on_claim(token)
            body = store.read_upload(row)
            frame = pd.read_csv(BytesIO(body), dtype=str, keep_default_na=False).replace('', None)
            store.import_csv(frame, body, row['filename'], tenant, metrics_path, rules_path,
                             upload_job=(job_id, token))
        except (ImportError_, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError) as error:
            jobs.fail(tenant, job_id, token, str(error))
        except Exception:
            # Actual processing attempts are bounded in SQL. A fresh delivery
            # is dispatched after this recovery commits; waiting is not a retry.
            attempts = row['attempts'] + 1
            retry = attempts < MAX_ATTEMPTS
            jobs.fail(tenant, job_id, token, 'Processing failed; retrying.' if retry else 'Processing failed after retries.',
                      retry, attempts)
            logging.getLogger(__name__).exception('Import task %s failed', job_id)
    result = jobs.get(tenant, job_id)
    return result['status'] if result else 'UNKNOWN'
