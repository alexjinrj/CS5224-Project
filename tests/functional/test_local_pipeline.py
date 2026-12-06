"""Uploads return before processing; only SQS deliveries publish observations/statistics."""
import sqlite3
import tempfile

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from spip import api
from spip.auth import Authenticator
from spip.contract import analyse_dataframe_to_contract
from spip.local_store import LocalStore
from spip.import_pipeline import KIND, UploadJobs, process_import


class Queue:
    def __init__(self):
        self.messages = []
    def send(self, envelope):
        self.messages.append(envelope)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / 'spip.sqlite3', 'tests/functional/fixtures/their.csv')
    store.prepare_statistics(api.METRICS, api.RULES)
    queue = Queue()
    monkeypatch.setattr(api, '_datasource', store)
    monkeypatch.setattr(api, '_import_queue', queue)
    monkeypatch.setattr(api, '_authenticator', Authenticator(enabled=False, demo_tenant='tenant_a'))
    with TestClient(api.app) as client:
        yield client, store, queue


def observations(value='0.2', year=2025):
    return pd.DataFrame([
        dict(tenant_id='PUBLIC', entity_id='0007', entity_name='New Tower', postal_code='001234',
             property_type='OFFICE', region='SG', reporting_scope='ASSET', reporting_year=year,
             metric_code='ENERGY_INTENSITY_EUI', standardised_value=value, canonical_unit='MWh/m2/yr',
             comparability_status='COMPARABLE', source_reference='Test report'),
        dict(tenant_id='other_tenant', entity_id='0007', entity_name='New Tower', postal_code='001234',
             property_type='OFFICE', region='SG', reporting_scope='ASSET', reporting_year=year,
             metric_code='WATER_INTENSITY', standardised_value='', canonical_unit='',
             comparability_status='INCOMPLETE_DATA', source_reference='Test report'),
    ])



def submit(client, frame, key=None):
    response = client.post('/imports', files={'file': ('new.csv', frame.to_csv(index=False).encode(), 'text/csv')},
                           headers={'Idempotency-Key': key} if key else {})
    assert response.status_code == 202, response.text
    return response.json()


def deliver(store, job, tenant='tenant_a'):
    with store.connection() as conn:
        token = conn.execute('SELECT dispatch_token FROM upload_job WHERE job_id=?', (job['job_id'],)).fetchone()[0]
    return process_import(store, dict(kind=KIND, tenant_id=tenant, job_id=job['job_id'], dispatch_token=token), api.METRICS, api.RULES)


def upload(runtime, frame):
    client, store, _ = runtime
    job = submit(client, frame)
    deliver(store, job)
    return client.get('/imports/' + job['job_id']).json()


def test_acceptance_never_parses_or_computes_and_sqs_delivery_publishes(runtime, monkeypatch):
    client, store, queue = runtime
    original = observations()
    with monkeypatch.context() as patch:
        patch.setattr(api, '_read_csv', lambda *a: pytest.fail('API must not parse CSV'))
        patch.setattr(store, 'import_csv', lambda *a, **kw: pytest.fail('API must not import'))
        job = submit(client, original)
        assert job['status'] == 'QUEUED'
        assert client.get('/analysis/0007').status_code == 404
        assert client.get('/health').status_code == 200
    UploadJobs(store).dispatch(queue)
    assert any(m['job_id'] == job['job_id'] and m['kind'] == KIND for m in queue.messages)
    assert deliver(store, job) == 'SUCCEEDED'
    summary = client.get('/imports/' + job['job_id']).json()['summary']
    assert summary['inserted'] == 2
    report = client.get('/analysis/0007').json()
    eui = next(m for m in report['metrics'] if m['metric_code'] == 'ENERGY_INTENSITY_EUI')
    assert eui['standardised_value'] == 200 and eui['comparability_status'] == 'UNIT_CONVERTED'
    assert report['peer_cohort']['sample_size_n'] >= 5
    with sqlite3.connect(store.path) as conn:
        assert conn.execute('SELECT original_csv FROM data_import').fetchone()[0] == original.to_csv(index=False).encode()
        assert conn.execute('SELECT COUNT(*) FROM analysis_job').fetchone()[0] == 0
    assert deliver(store, job) == 'SUCCEEDED'  # duplicate delivery changes nothing
    with sqlite3.connect(store.path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM data_import').fetchone()[0] == 1


def test_repeated_upload_updates_statistics_and_old_results_remain_until_commit(runtime, monkeypatch):
    client, store, _ = runtime
    upload(runtime, observations())
    before = client.get('/analysis/0007').json()
    pending = submit(client, pd.concat([observations('0.3'), observations('0.4')]))
    assert client.get('/analysis/0007').json() == before
    deliver(store, pending)
    summary = client.get('/imports/'+pending['job_id']).json()['summary']
    assert summary['updated'] == 2 and summary['duplicates'] == 2
    after = client.get('/analysis/0007').json()
    metric = lambda report: next(m['standardised_value'] for m in report['metrics'] if m['metric_code']=='ENERGY_INTENSITY_EUI')
    assert metric(before) == 200 and metric(after) == 400
    assert after['data_revision'] > before['data_revision']
    monkeypatch.setattr(store, 'load', lambda *a: pytest.fail('GET must not load the database into a DataFrame'))
    assert client.get('/analysis/0007').status_code == 200
    assert client.get('/entities').status_code == 200


@pytest.mark.parametrize('column,value', [
    ('standardised_value','NaN'),('standardised_value','inf'),('standardised_value','-1'),
    ('standardised_value',''),('reporting_year','2025.5'),('metric_code','UNKNOWN'),
    ('canonical_unit','bananas'),('reporting_scope','building'),('comparability_status','GOOD'),
])
def test_invalid_file_fails_asynchronously_and_keeps_old_data_and_stats(runtime, column, value):
    client, store, _ = runtime
    upload(runtime, observations())
    before = client.get('/analysis/0007').json()
    frame = observations().astype(object)
    frame.loc[0,column] = value
    job = submit(client, frame)
    assert deliver(store, job) == 'FAILED'
    failed = client.get('/imports/'+job['job_id']).json()
    assert failed['error'] and failed['summary'] is None
    assert client.get('/analysis/0007').json() == before


def test_multi_property_year_missing_data_and_scope(runtime):
    client, _, _ = runtime
    second = observations(year=2026).copy()
    second['entity_id'], second['entity_name'] = 'SECOND', 'Second Tower'
    missing = observations(year=2027).iloc[[1]].copy()
    missing['entity_id'], missing['entity_name'] = 'MISSING', 'No Disclosure Tower'
    portfolio = observations().iloc[[0]].copy()
    portfolio['reporting_scope'], portfolio['standardised_value'] = 'PORTFOLIO', '0.9'
    job = upload(runtime, pd.concat([observations(), second, missing, portfolio],ignore_index=True))
    assert job['status'] == 'SUCCEEDED' and len(job['summary']['targets']) == 4
    report = client.get('/analysis/MISSING',params={'reporting_year':2027}).json()
    assert all(m['gap_analysis']['gap_type']=='DISCLOSURE_GAP' for m in report['metrics'])
    report = client.get('/analysis/0007',params={'scope':'portfolio','reporting_year':2025}).json()
    assert next(m['standardised_value'] for m in report['metrics'] if m['metric_code']=='ENERGY_INTENSITY_EUI') == 900


def test_tenant_isolation_in_uploads_catalogue_and_statistics(runtime, monkeypatch):
    client, store, _ = runtime
    job = upload(runtime, observations())
    monkeypatch.setattr(api,'_authenticator',Authenticator(enabled=False,demo_tenant='tenant_b'))
    assert client.get('/imports/'+job['job_id']).status_code == 404
    assert client.get('/imports').json()['jobs'] == []
    assert client.get('/analysis/0007').status_code == 404
    assert '0007' not in {e['entity_id'] for e in client.get('/entities').json()['entities']}
    assert store.report('tenant_b','P1',2025,'asset',api.METRICS,api.RULES) == store.report('tenant_b','P1',2025,'asset',api.METRICS,api.RULES)


def test_upload_idempotency_outbox_recovery_and_order(runtime):
    client, store, queue = runtime
    first = submit(client,observations(),'same')
    assert submit(client,observations(),'same')['job_id']==first['job_id']
    conflict=client.post('/imports',files={'file':('x.csv',observations('.9').to_csv(index=False),'text/csv')},headers={'Idempotency-Key':'same'})
    assert conflict.status_code==409
    second=submit(client,observations('.4'))
    assert deliver(store,second)=='QUEUED'  # standard-queue reordering cannot overwrite newer corrections
    UploadJobs(store).dispatch(queue)
    reopened=LocalStore(store.path,store.baseline)
    claim=UploadJobs(reopened).claim('tenant_a',first['job_id'])
    assert claim is not None and deliver(reopened,first)=='RUNNING'
    with reopened.connection() as conn:
        conn.execute('UPDATE upload_job SET lease_until=0 WHERE job_id=?',(first['job_id'],))
    assert deliver(reopened,first)=='SUCCEEDED'
    assert deliver(reopened,second)=='SUCCEEDED'
    assert client.get('/imports/'+first['job_id']).json()['status']=='SUCCEEDED'


def test_no_queue_means_no_silent_in_process_fallback(runtime,monkeypatch):
    client,store,_=runtime
    monkeypatch.setattr(api,'_import_queue',None)
    response=client.post('/imports',files={'file':('x.csv',observations().to_csv(index=False),'text/csv')})
    assert response.status_code==503
    assert UploadJobs(store).recent('tenant_a')==[]


def test_private_override_keeps_public_contribution_and_metadata(runtime):
    client,store,_=runtime
    frame=observations().iloc[[0]].copy()
    frame['entity_id']='P1'
    assert upload(runtime,frame)['status']=='SUCCEEDED'
    assert store.load('PUBLIC').query("entity_id=='P1'").iloc[0].standardised_value==150
    water=observations().iloc[[1]].copy()
    water['entity_id']='P1'
    water[['entity_name','postal_code']]=''
    assert upload(runtime,water)['status']=='SUCCEEDED'
    entity=next(e for e in client.get('/entities').json()['entities'] if e['entity_id']=='P1')
    assert entity['entity_name']=='New Tower' and entity['postal_code']=='001234'
    indexed=store.report('tenant_a','P1',2025,'asset',api.METRICS,api.RULES)
    indexed.pop('data_revision')
    indexed.pop('statistics_version')
    assert indexed==analyse_dataframe_to_contract(store.load('tenant_a'),'P1',api.METRICS,api.RULES,2025,tenant_id='tenant_a')


def test_statistics_failure_rolls_back_observations_and_redelivery_applies_once(runtime,monkeypatch):
    from spip.cohort_store import CohortStore
    client,store,_=runtime
    upload(runtime,observations())
    before=client.get('/analysis/0007').json()
    job=submit(client,observations('.9'))
    with monkeypatch.context() as patch:
        patch.setattr(CohortStore,'finish',lambda *a: (_ for _ in ()).throw(RuntimeError('injected write failure')))
        assert deliver(store,job)=='QUEUED'
    assert client.get('/analysis/0007').json()==before
    assert deliver(store,job)=='SUCCEEDED'
    with store.connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM data_import').fetchone()[0]==2


def test_analytics_uses_no_temporary_file_and_separates_scope(monkeypatch):
    def no_temp(*a, **kw):
        raise AssertionError('analytics must not serialize to disk')
    monkeypatch.setattr(tempfile, 'mkstemp', no_temp)
    frame = pd.read_csv('tests/functional/fixtures/their.csv')
    asset = frame[frame.entity_id.eq('TGT_BUILD')].copy()
    portfolio = asset.copy()
    portfolio['reporting_scope'] = 'PORTFOLIO'
    portfolio['standardised_value'] = 999
    result = analyse_dataframe_to_contract(pd.concat([portfolio, frame]), 'TGT_BUILD', 'config/metrics.yaml', 'config/peer_rules.yaml', 2025)
    eui = next(m for m in result['metrics'] if m['metric_code'] == 'ENERGY_INTENSITY_EUI')
    assert eui['standardised_value'] == pytest.approx(182.5)



def test_cached_catalogue_changes_as_soon_as_an_upload_commits(runtime):
    client,store,_=runtime
    before=client.get('/entities')
    assert before.status_code==200 and client.get('/entities').content==before.content  # served from cache
    assert 'CACHE_PROBE' not in {e['entity_id'] for e in before.json()['entities']}
    frame=observations().iloc[[0]].copy()
    frame['entity_id']='CACHE_PROBE'
    assert upload(runtime,frame)['status']=='SUCCEEDED'
    assert 'CACHE_PROBE' in {e['entity_id'] for e in client.get('/entities').json()['entities']}


def test_catalogue_is_served_gzip_when_accepted(runtime):
    import gzip as gz
    client,_,_=runtime
    plain=client.get('/entities',headers={'Accept-Encoding':'identity'})
    packed=client.get('/entities',headers={'Accept-Encoding':'gzip'})
    assert packed.headers['content-encoding']=='gzip' and 'Accept-Encoding' in packed.headers['vary']
    assert packed.json()==plain.json()  # the client decodes transparently
    assert int(packed.headers['content-length'])<len(plain.content)/3
    assert 'content-encoding' not in plain.headers


def test_stored_summary_keeps_only_a_bounded_target_sample(runtime):
    # A 100 MiB upload can name hundreds of thousands of targets; only the count and a
    # short sample are stored, not one JSON list per target.
    client, store, _ = runtime
    frame = pd.concat([observations().iloc[[0]].assign(entity_id=f'BULK{i}', entity_name=f'Bulk {i}')
                       for i in range(25)], ignore_index=True)
    job = upload(runtime, frame)
    assert job['summary']['target_count'] == 25 and len(job['summary']['targets']) == 20
    with store.connection('tenant_a') as conn:
        stored = conn.execute('SELECT summary FROM data_import ORDER BY rowid DESC LIMIT 1').fetchone()[0]
    import json
    stored = json.loads(stored)
    assert stored['target_count'] == 25 and len(stored['targets']) == 20
