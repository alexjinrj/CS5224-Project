"""AWS SDK contract tests; Stubber makes no calls to a real AWS account."""
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.stub import Stubber, ANY
import pandas as pd
import pytest

from spip.import_pipeline import (UploadJobs, KIND, LEASE_SECONDS, DELIVERY_SECONDS, SCHEMA, process_import,
                                  RETRY_BASE_SECONDS, RETRY_MAX_SECONDS, retry_delay)
from spip.import_worker import consume, reconcile_dlq
from spip.jobs import JobQueue
from spip.local_store import LocalStore

URL = 'https://sqs.ap-southeast-1.amazonaws.com/123456789012/spip-import-test'


def test_outbox_keeps_failed_send_and_worker_acknowledges_committed_import(tmp_path):
    store = LocalStore(tmp_path/'db', 'tests/functional/fixtures/their.csv')
    jobs = UploadJobs(store)
    body = pd.DataFrame([dict(entity_id='NEW',reporting_scope='ASSET',reporting_year=2025,
        metric_code='ENERGY_INTENSITY_EUI',standardised_value=175,canonical_unit='kWh/m2/yr',
        comparability_status='COMPARABLE',property_type='OFFICE',region='SG')]).to_csv(index=False).encode()
    job = jobs.submit('A', body, 'new.csv', 'once')
    client = boto3.client('sqs',region_name='ap-southeast-1',aws_access_key_id='testing',aws_secret_access_key='testing')
    queue = JobQueue(URL, client)
    stub = Stubber(client)
    params = {'QueueUrl': URL, 'MessageBody': ANY}
    stub.add_client_error('send_message', service_error_code='RequestThrottled', expected_params=params)
    stub.add_response('send_message', {'MessageId':'sent'}, params)
    with stub:
        with pytest.raises(client.exceptions.RequestThrottled):
            jobs.dispatch(queue)
        with store.connection() as conn:
            assert conn.execute('SELECT dispatch_status FROM upload_job').fetchone()[0]=='PENDING'
        jobs.dispatch(queue)
        with store.connection() as conn:
            token = conn.execute('SELECT dispatch_token FROM upload_job').fetchone()[0]
        envelope = dict(kind=KIND,job_id=job['job_id'],tenant_id='A',dispatch_token=token)
        stub.add_response('receive_message', {'Messages':[{'MessageId':'sent','ReceiptHandle':'receipt','Body':json.dumps(envelope)}]},
                          {'QueueUrl':URL,'MaxNumberOfMessages':1,'WaitTimeSeconds':20,'VisibilityTimeout':120})
        stub.add_response('delete_message',{}, {'QueueUrl':URL,'ReceiptHandle':'receipt'})
        consume(queue,store,'config/metrics.yaml','config/peer_rules.yaml',once=True)
        assert jobs.get('A',job['job_id'])['status']=='SUCCEEDED'
        assert store.report('A','NEW',2025,'asset','config/metrics.yaml','config/peer_rules.yaml')['metrics']
        stub.assert_no_pending_responses()


METRICS, RULES = 'config/metrics.yaml', 'config/peer_rules.yaml'


class SqsModel:
    """Model the receive-count redrive rule, including the original failure."""
    queue_url = URL

    def __init__(self):
        self.client = self
        self.messages, self.dead_letters, self.sent = [], [], []
        self.deliveries = 0

    def send(self, envelope):
        self.sent.append(envelope)
        self.messages.append({'Body': json.dumps(envelope), 'ReceiptHandle': str(len(self.sent)), 'receives': 0})

    def receive_message(self, **params):
        source = self.dead_letters if params['QueueUrl'] == 'dlq' else self.messages
        for message in list(source):
            if source is self.messages and message['receives'] >= 5:
                source.remove(message)
                self.dead_letters.append(message)
                continue
            message['receives'] += 1
            self.deliveries += 1
            return {'Messages': [dict(message)]}
        return {}

    def delete_message(self, **params):
        source = self.dead_letters if params['QueueUrl'] == 'dlq' else self.messages
        source[:] = [m for m in source if m['ReceiptHandle'] != params['ReceiptHandle']]

    def change_message_visibility(self, **params):
        assert params['VisibilityTimeout'] != 5, 'Waiting must not consume SQS retries'


@pytest.fixture
def imports(tmp_path):
    store = LocalStore(tmp_path/'db', 'tests/functional/fixtures/their.csv')
    return store, UploadJobs(store), SqsModel()


def submit(jobs, key='first', tenant='A'):
    return jobs.submit(tenant, Path('tests/user/data/tower_a.csv').read_bytes(), 'a.csv', key)


def record(store, job):
    with store.connection() as conn:
        return dict(conn.execute('SELECT * FROM upload_job WHERE job_id=?', (job['job_id'],)).fetchone())


def test_only_each_tenants_head_is_dispatched_even_with_multiple_dispatchers(imports):
    store, jobs, queue = imports
    first, second = submit(jobs), submit(jobs, 'second')
    other = submit(jobs, tenant='B')
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: jobs.dispatch(queue), range(8)))
    assert {m['job_id'] for m in queue.sent} == {first['job_id'], other['job_id']}
    assert len(queue.sent) == 2 and record(store, second)['attempts'] == 0
    with store.connection() as conn:
        conn.execute("UPDATE upload_job SET status='SUCCEEDED' WHERE job_id=?", (first['job_id'],))
    jobs.dispatch(queue)
    assert queue.sent[-1]['job_id'] == second['job_id']


def test_legacy_out_of_order_receipt_is_parked_not_redriven_five_times(imports):
    store, jobs, queue = imports
    first, second = submit(jobs), submit(jobs, 'second')
    assert jobs.claim('A', first['job_id'])
    queue.send(dict(kind=KIND, tenant_id='A', job_id=second['job_id']))
    for _ in range(6):
        consume(queue, store, METRICS, RULES, once=True)
    assert queue.deliveries == 1 and queue.dead_letters == []
    assert record(store, second)['attempts'] == 0
    assert record(store, second)['dispatch_status'] == 'PENDING'
    with store.connection() as conn:
        conn.execute("UPDATE upload_job SET status='SUCCEEDED' WHERE job_id=?", (first['job_id'],))
    consume(queue, store, METRICS, RULES, once=True)
    assert jobs.get('A', second['job_id'])['status'] == 'SUCCEEDED'
    assert record(store, second)['attempts'] == 1 and queue.dead_letters == []


def test_sent_but_lost_or_expired_receipt_is_redispatched_and_old_generation_is_fenced(imports, monkeypatch):
    store, jobs, queue = imports
    now = [1000.0]
    monkeypatch.setattr('spip.import_pipeline.time.time', lambda: now[0])
    job = submit(jobs)
    jobs.dispatch(queue)
    old = queue.sent[-1]
    now[0] += DELIVERY_SECONDS + 1
    jobs.dispatch(queue)
    current = queue.sent[-1]
    assert old['dispatch_token'] != current['dispatch_token']
    assert process_import(store, old, METRICS, RULES) == 'QUEUED'
    assert jobs.settle(old) and record(store, job)['dispatch_token'] == current['dispatch_token']
    assert record(store, job)['attempts'] == 0
    assert process_import(store, current, METRICS, RULES) == 'SUCCEEDED'
    assert process_import(store, old, METRICS, RULES) == 'SUCCEEDED'
    with store.connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM data_import').fetchone()[0] == 1


def test_expired_lease_recovers_without_a_receipt_and_rejects_old_writer(imports, monkeypatch):
    store, jobs, queue = imports
    now = [1000.0]
    monkeypatch.setattr('spip.import_pipeline.time.time', lambda: now[0])
    job = submit(jobs)
    jobs.dispatch(queue)
    _, old_token = jobs.claim('A', job['job_id'], dispatch_token=queue.sent[-1]['dispatch_token'])
    now[0] += LEASE_SECONDS + 1
    jobs.dispatch(queue)
    assert record(store, job)['status'] == 'QUEUED'
    _, new_token = jobs.claim('A', job['job_id'], dispatch_token=queue.sent[-1]['dispatch_token'])
    assert not jobs.renew('A', job['job_id'], old_token)
    assert jobs.renew('A', job['job_id'], new_token)
    jobs.fail('A', job['job_id'], old_token, 'stale failure')
    assert record(store, job)['status'] == 'RUNNING'
    body = Path('tests/user/data/tower_a.csv').read_bytes()
    with pytest.raises(RuntimeError, match='superseded'):
        store.import_csv(pd.read_csv('tests/user/data/tower_a.csv', dtype=str), body, 'old.csv', 'A', METRICS, RULES,
                         upload_job=(job['job_id'], old_token))
    assert record(store, job)['lease_token'] == new_token


def test_repeated_worker_crashes_exhaust_actual_attempts_and_release_the_next_job(imports, monkeypatch):
    store, jobs, queue = imports
    now = [1000.0]
    monkeypatch.setattr('spip.import_pipeline.time.time', lambda: now[0])
    first, second = submit(jobs), submit(jobs, 'second')
    for attempt in range(5):
        jobs.dispatch(queue)
        assert queue.sent[-1]['job_id'] == first['job_id']
        assert jobs.claim('A', first['job_id'], dispatch_token=queue.sent[-1]['dispatch_token'])
        assert record(store, first)['attempts'] == attempt + 1
        now[0] += LEASE_SECONDS + 1
    jobs.dispatch(queue)
    assert jobs.get('A', first['job_id'])['status'] == 'FAILED'
    assert queue.sent[-1]['job_id'] == second['job_id']
    assert process_import(store, queue.sent[-1], METRICS, RULES) == 'SUCCEEDED'


def test_transient_processing_error_is_requeued_in_sql_before_ack(imports, monkeypatch):
    store, jobs, queue = imports
    now = [1000.0]
    monkeypatch.setattr('spip.import_pipeline.time.time', lambda: now[0])
    job = submit(jobs)
    original = store.import_csv
    monkeypatch.setattr(store, 'import_csv', lambda *a, **k: (_ for _ in ()).throw(OSError('temporary')))
    consume(queue, store, METRICS, RULES, once=True)
    assert queue.messages == [] and record(store, job)['dispatch_status'] == 'PENDING'
    assert record(store, job)['status'] == 'QUEUED'
    monkeypatch.setattr(store, 'import_csv', original)
    now[0] += RETRY_MAX_SECONDS + 1  # past the back-off
    consume(queue, store, METRICS, RULES, once=True)
    assert jobs.get('A', job['job_id'])['status'] == 'SUCCEEDED'
    assert record(store, job)['attempts'] == 2


def test_transient_failures_back_off_instead_of_burning_every_attempt(imports, monkeypatch):
    # A brief outage used to exhaust all five attempts within milliseconds.
    store, jobs, queue = imports
    now = [1000.0]
    monkeypatch.setattr('spip.import_pipeline.time.time', lambda: now[0])
    job = submit(jobs)
    monkeypatch.setattr(store, 'import_csv', lambda *a, **k: (_ for _ in ()).throw(OSError('temporary')))
    delays = []
    for attempt in range(1, 4):
        jobs.dispatch(queue)
        assert process_import(store, queue.sent[-1], METRICS, RULES) == 'QUEUED'
        sent = len(queue.sent)
        jobs.dispatch(queue)
        assert len(queue.sent) == sent  # not redispatched immediately
        delay = record(store, job)['dispatch_until'] - now[0]
        base = min(RETRY_BASE_SECONDS * 2 ** (attempt - 1), RETRY_MAX_SECONDS)
        assert base / 2 <= delay <= base  # exponential with jitter
        delays.append(delay)
        now[0] += delay + 0.001
    assert record(store, job)['attempts'] == 3 and jobs.get('A', job['job_id'])['status'] == 'QUEUED'
    assert retry_delay(50) <= RETRY_MAX_SECONDS


def test_dlq_reconciliation_preserves_live_unknown_and_malformed_records(imports, monkeypatch):
    store, jobs, queue = imports
    now = [1000.0]
    monkeypatch.setattr('spip.import_pipeline.time.time', lambda: now[0])
    job = submit(jobs)
    jobs.dispatch(queue)
    envelope = queue.sent[-1]
    queue.dead_letters, queue.messages = queue.messages, []
    _, token = jobs.claim('A', job['job_id'], dispatch_token=envelope['dispatch_token'])
    assert reconcile_dlq(queue, 'dlq', jobs) == 0
    assert record(store, job)['status'] == 'RUNNING'
    jobs.fail('A', job['job_id'], token, 'temporary', retry=True)
    assert reconcile_dlq(queue, 'dlq', jobs) == 1
    assert record(store, job)['status'] == 'QUEUED'
    now[0] += RETRY_MAX_SECONDS + 1  # past the retry back-off
    consume(queue, store, METRICS, RULES, once=True)
    assert jobs.get('A', job['job_id'])['status'] == 'SUCCEEDED'
    queue.dead_letters = [dict(Body='[]', ReceiptHandle='bad', receives=0)]
    assert reconcile_dlq(queue, 'dlq', jobs) == 0 and len(queue.dead_letters) == 1
    queue.dead_letters = [dict(Body=json.dumps(dict(kind=KIND, tenant_id='other', job_id=job['job_id'])), ReceiptHandle='unknown', receives=0)]
    assert reconcile_dlq(queue, 'dlq', jobs) == 0 and len(queue.dead_letters) == 1


def test_dlq_zero_processing_attempts_are_recovered_before_deletion(imports, monkeypatch):
    store, jobs, queue = imports
    job = submit(jobs)
    jobs.dispatch(queue)
    queue.dead_letters, queue.messages = queue.messages, []
    settle = jobs.settle
    monkeypatch.setattr(jobs, 'settle', lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('unavailable')))
    with pytest.raises(sqlite3.OperationalError):
        reconcile_dlq(queue, 'dlq', jobs)
    assert len(queue.dead_letters) == 1  # never ACK before the recovery commits
    monkeypatch.setattr(jobs, 'settle', settle)
    assert reconcile_dlq(queue, 'dlq', jobs) == 1
    assert record(store, job)['attempts'] == 0 and record(store, job)['dispatch_status'] == 'PENDING'
    consume(queue, store, METRICS, RULES, once=True)
    assert jobs.get('A', job['job_id'])['status'] == 'SUCCEEDED'


def test_existing_sqlite_uploads_gain_delivery_recovery_columns(tmp_path):
    database = tmp_path/'db'
    with sqlite3.connect(database) as conn:
        conn.executescript(SCHEMA.replace('    dispatch_token TEXT, dispatch_until REAL NOT NULL DEFAULT 0,\n', ''))
        conn.execute("INSERT INTO upload_job(job_id,tenant_id,filename,original_csv,idempotency_key,request_hash,dispatch_status) VALUES ('old','A','a.csv',?,'old','hash','SENT')", (b'x',))
    def open_existing(_):
        return UploadJobs(LocalStore(database, 'tests/functional/fixtures/their.csv')).get('A', 'old')
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(job['status'] == 'QUEUED' for job in pool.map(open_existing, range(4)))
    store = LocalStore(database, 'tests/functional/fixtures/their.csv')
    jobs, queue = UploadJobs(store), SqsModel()
    jobs.dispatch(queue)
    assert queue.sent[-1]['job_id'] == 'old' and queue.sent[-1]['dispatch_token']


def test_only_one_worker_can_claim_and_duplicate_ack_leaves_recoverable_lease(imports):
    store, jobs, queue = imports
    job = submit(jobs)
    jobs.dispatch(queue)
    envelope = queue.sent[-1]
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: jobs.claim('A', job['job_id'], dispatch_token=envelope['dispatch_token']), range(4)))
    assert sum(claim is not None for claim in claims) == 1
    assert record(store, job)['attempts'] == 1
    assert jobs.settle(envelope)
    assert record(store, job)['status'] == 'RUNNING'
    assert not jobs.settle(envelope, dead_letter=True)


def test_uncertain_send_can_arrive_late_without_claiming_a_new_dispatch(imports):
    store, jobs, queue = imports
    job = submit(jobs)
    def uncertain(envelope):
        queue.send(envelope)
        raise TimeoutError('SQS accepted it but response was lost')
    class UncertainQueue:
        send = staticmethod(uncertain)
    with pytest.raises(TimeoutError):
        jobs.dispatch(UncertainQueue())
    old = queue.sent[-1]
    jobs.dispatch(queue)
    current = queue.sent[-1]
    assert old['dispatch_token'] != current['dispatch_token']
    assert process_import(store, old, METRICS, RULES) == 'QUEUED' and jobs.settle(old)
    assert process_import(store, current, METRICS, RULES) == 'SUCCEEDED'
    assert record(store, job)['attempts'] == 1


def test_dlq_sdk_calls_commit_recovery_before_delete(imports):
    store, jobs, queue = imports
    job = submit(jobs)
    jobs.dispatch(queue)
    client = boto3.client('sqs', region_name='ap-southeast-1', aws_access_key_id='testing', aws_secret_access_key='testing')
    url = URL + '-dlq'
    with Stubber(client) as stub:
        stub.add_response('receive_message', {'Messages': [{'Body': json.dumps(queue.sent[-1]), 'ReceiptHandle': 'r'}]},
                          dict(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=0))
        stub.add_response('delete_message', {}, dict(QueueUrl=url, ReceiptHandle='r'))
        assert reconcile_dlq(client, url, jobs) == 1
        assert record(store, job)['dispatch_status'] == 'PENDING'
        stub.assert_no_pending_responses()


def test_cloud_confirmation_binds_tenant_version_and_length_before_queueing(imports, monkeypatch):
    from spip import api
    from spip.auth import Authenticator
    from spip.jobs import S3Uploader
    from fastapi.testclient import TestClient
    store, jobs, queue = imports
    store.cloud_uploads = True
    monkeypatch.setattr(api, '_datasource', store)
    monkeypatch.setattr(api, '_import_queue', queue)
    monkeypatch.setattr(api, '_authenticator', Authenticator(enabled=False, demo_tenant='A'))
    s3 = boto3.client('s3', region_name='ap-southeast-1', aws_access_key_id='testing', aws_secret_access_key='testing')
    monkeypatch.setattr(api, '_uploader', S3Uploader('test-bucket', client=s3))
    metadata = dict(key='tenants/A/uploads/file.csv', version_id='v1', filename='file.csv', sha256='a'*64, size=123)
    params = dict(Bucket='test-bucket', Key=metadata['key'], VersionId='v1')
    with Stubber(s3) as stub, TestClient(api.app) as client:
        assert client.get('/imports/config').json()['mode']=='s3'
        presigned = client.post('/uploads', json={'size': 123})
        assert presigned.status_code==201 and presigned.json()['key'].startswith('tenants/A/uploads/')
        assert client.post('/imports/s3',json={**metadata,'key':'tenants/B/uploads/file.csv'}).status_code==403
        stub.add_response('head_object', {'ContentLength':123}, params)
        response = client.post('/imports/s3',json=metadata,headers={'Idempotency-Key':'cloud'})
        assert response.status_code==202, response.text
        with store.connection() as conn:
            source = conn.execute('SELECT original_csv FROM upload_job').fetchone()[0]
        assert json.loads(source)['version_id']=='v1' and len(source)<1000
        stub.add_response('head_object', {'ContentLength':999}, params)
        assert client.post('/imports/s3',json=metadata).status_code==422
        assert client.post('/imports',files={'file':('file.csv',b'csv','text/csv')}).status_code==422
        monkeypatch.setattr(api, '_authenticator', Authenticator(enabled=False, demo_tenant='PUBLIC'))
        assert client.post('/uploads', json={'size': 123}).status_code==403
        assert client.post('/imports/s3',json=metadata).status_code==403
        stub.assert_no_pending_responses()
