"""Real PostgreSQL/role integration, run by test_backend_postgres.sh."""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get('SPIP_TEST_POSTGRES_PASSWORD'), reason='Disposable PostgreSQL required')


@pytest.fixture(scope='module')
def runtime():
    # This module also gets collected by the minimal bootstrap venv, where the
    # application is intentionally absent. The second script command runs it.
    pytest.importorskip('spip')
    from spip.postgres_store import PostgresStore, publish_runtime
    from psycopg.conninfo import make_conninfo
    def url(role, database='spip_tenant'):
        return make_conninfo(host='localhost', dbname=database, user='spip_'+role,
            password='test_only_'+role, sslmode='verify-full', sslrootcert=os.environ['PGSSLROOTCERT'])
    publish_runtime(url('tenant_migrator'), url('public_migrator','spip_public'), 'tests/functional/fixtures/their.csv')
    class Objects:
        def __init__(self):
            self.data = {}
            self.client = self
            self.bucket = 'test'
        def get_object(self, **request):
            assert request['VersionId'] == 'v1'
            return {'Body': BytesIO(self.data[request['Key']])}
    objects = Objects()
    return PostgresStore(url('worker'), objects), PostgresStore(url('api'), objects), objects, url


def upload(store, objects, tenant, filename='tower_a', key='first'):
    from spip.import_pipeline import UploadJobs
    body = Path('tests/user/data/'+filename+'.csv').read_bytes()
    object_key = f'tenants/{tenant}/uploads/{filename}.csv'
    objects.data[object_key] = body
    sha = hashlib.sha256(body).hexdigest()
    source = json.dumps(dict(key=object_key, version_id='v1', size=len(body), sha256=sha)).encode()
    return UploadJobs(store).submit(tenant, source, filename+'.csv', key, request_hash=sha)


def test_pg_import_atomic_statistics_snapshots_and_database_rls(runtime):
    from spip.import_pipeline import UploadJobs, process_import
    from spip.contract import analyse_dataframe_to_contract
    import psycopg
    store, api, objects, url = runtime
    jobs = UploadJobs(store)
    a = upload(api, objects, 'alpha')
    upload(api, objects, 'beta', key='other')
    class Queue:
        def __init__(self): self.messages = []
        def send(self, message): self.messages.append(message)
    queue = Queue()
    UploadJobs(api).dispatch(queue)
    assert {m['tenant_id'] for m in queue.messages} >= {'alpha','beta'}
    for message in queue.messages:
        assert process_import(store, message, 'config/metrics.yaml','config/peer_rules.yaml') == 'SUCCEEDED'
    report = api.report('alpha','USER_TEST_TOWER_A',2025,'asset','config/metrics.yaml','config/peer_rules.yaml')
    visible = store.load('alpha')
    visible = visible[visible.metric_code.ne('test')]  # Deliberately invalid legacy probe from test_postgres.py.
    reference = analyse_dataframe_to_contract(visible, 'USER_TEST_TOWER_A', 'config/metrics.yaml','config/peer_rules.yaml',2025,'asset','alpha')
    assert report['metrics'] == reference['metrics']
    assert jobs.get('beta', a['job_id']) is None
    assert 'USER_TEST_TOWER_A' in {row['entity_id'] for row in api.catalogue('alpha')}
    with api.connection('alpha') as conn:
        assert conn.execute("SELECT COUNT(*) FROM observation WHERE tenant_id='beta'").fetchone()[0] == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with api.connection('alpha') as conn:
            conn.execute("UPDATE observation SET standardised_value=999 WHERE tenant_id='alpha'")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with store.connection('alpha') as conn:
            conn.execute("INSERT INTO cohort_value VALUES ('beta','x','x',1)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with api.connection('alpha') as conn:
            conn.execute('SELECT * FROM tenant.observation')
    with store.connection('alpha') as conn:
        conn.execute("UPDATE observation SET standardised_value=999 WHERE tenant_id='PUBLIC'")
        assert conn.execute("SELECT COUNT(*) FROM observation WHERE tenant_id='PUBLIC' AND standardised_value=999").fetchone()[0] == 0


def test_pg_competing_claims_lease_recovery_and_version_fencing(runtime, tmp_path):
    from spip.import_pipeline import UploadJobs
    store, api, objects, url = runtime
    job = upload(api, objects, 'parallel', key='race')
    messages = store.reserve_dispatch()
    message = next(m for m in messages if m['job_id']==job['job_id'])
    jobs = UploadJobs(store)
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: jobs.claim('parallel',job['job_id'],dispatch_token=message['dispatch_token']),range(4)))
    assert sum(claim is not None for claim in claims)==1
    old_token = next(claim[1] for claim in claims if claim)
    with store.connection('parallel') as conn:
        conn.execute('UPDATE upload_job SET lease_until=0 WHERE job_id=?',(job['job_id'],))
    recovered = next(m for m in store.reserve_dispatch() if m['job_id']==job['job_id'])
    assert recovered['dispatch_token'] != message['dispatch_token']
    assert not jobs.renew('parallel',job['job_id'],old_token)
    old_rules = store.rules
    store.rules = str(tmp_path/'rules.yaml')
    Path(store.rules).write_text(Path(old_rules).read_text()+'\n# another worker version\n')
    try:
        with pytest.raises(RuntimeError,match='version mismatch'):
            store.prepare_statistics('config/metrics.yaml',store.rules)
    finally:
        store.rules = old_rules


def test_pg_upload_and_other_tenants_do_not_wait_for_an_active_data_transaction(runtime):
    import threading
    import time
    from spip.import_pipeline import UploadJobs
    store, api, objects, url = runtime
    first = upload(api, objects, 'busy', key='busy-first')
    upload(api, objects, 'other_busy', key='other-first')
    jobs = UploadJobs(store)
    claimed = jobs.claim('busy', first['job_id'])
    with store.connection('busy') as conn:
        conn.execute('UPDATE upload_job SET lease_until=extract(epoch FROM clock_timestamp())+0.15 WHERE job_id=?',(first['job_id'],))
    ready, release = threading.Event(), threading.Event()
    def write_transaction():
        with store.connection('busy',write_scope='observations') as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('SELECT status,lease_token,lease_until FROM upload_job WHERE job_id=? AND tenant_id=?',(first['job_id'],'busy'))
            ready.set()
            release.wait(4)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(write_transaction)
        assert ready.wait(2)
        try:
            time.sleep(.2)
            started = time.monotonic()
            second = upload(api, objects, 'busy', key='busy-second')
            assert jobs.renew('busy',first['job_id'],claimed[1])
            messages = store.reserve_dispatch()
            assert any(m['tenant_id']=='other_busy' for m in messages)
            assert not any(m['job_id']==second['job_id'] for m in messages)
            assert jobs.claim('busy',first['job_id']) is None
            assert time.monotonic()-started < 1.5
        finally:
            release.set()
        running.result()


def test_pg_tenant_erasure_removes_every_private_location_and_nothing_else(runtime):
    import psycopg
    from spip.import_pipeline import UploadJobs, process_import
    from spip.tenant_erasure import ErasureRefused, erase_database
    store, api, objects, url = runtime
    migrator = url('tenant_migrator')
    for tenant, key in (('erase_me', 'erase-1'), ('erase_keep', 'keep-1')):
        upload(api, objects, tenant, key=key)
    class Queue:
        def __init__(self): self.messages = []
        def send(self, message): self.messages.append(message)
    queue = Queue()
    UploadJobs(api).dispatch(queue)
    for message in queue.messages:
        if message['tenant_id'] in ('erase_me', 'erase_keep'):
            assert process_import(store, message, 'config/metrics.yaml', 'config/peer_rules.yaml') == 'SUCCEEDED'
    with psycopg.connect(migrator) as conn:  # legacy copies and a membership for the same tenant
        conn.execute("SELECT set_config('app.tenant_id','erase_me',true)")
        conn.execute("INSERT INTO app.observation(tenant_id,entity_id,reporting_scope,reporting_year,metric_code) "
                     "VALUES ('erase_me','LEGACY','asset',2024,'eui')")
        conn.execute("SELECT set_config('app.user_sub','erase-subject',true)")
        conn.execute("INSERT INTO app.tenant_membership VALUES ('erase-subject','erase_me',true)")
    def totals():
        with psycopg.connect(migrator) as conn:
            conn.execute("SELECT set_config('app.tenant_id','erase_keep',true)")
            return {t: conn.execute('SELECT COUNT(*) FROM runtime.observation WHERE tenant_id=%s', (t,)).fetchone()[0]
                    for t in ('PUBLIC', 'erase_keep')}
    before = totals()
    keep_report = api.report('erase_keep', 'USER_TEST_TOWER_A', 2025, 'asset', 'config/metrics.yaml', 'config/peer_rules.yaml')
    preview = erase_database(migrator, 'erase_me', dry_run=True)
    assert preview['runtime.observation'] > 0 and preview['runtime.cohort_value'] > 0
    assert preview['app.observation'] == 1 and preview['app.tenant_membership'] == 1
    assert erase_database(migrator, 'erase_me', dry_run=True) == preview  # dry run changed nothing
    running = upload(api, objects, 'erase_me', key='erase-running')
    UploadJobs(store).claim('erase_me', running['job_id'])
    with pytest.raises(ErasureRefused):
        erase_database(migrator, 'erase_me')
    with store.connection('erase_me') as conn:
        conn.execute("UPDATE upload_job SET status='FAILED' WHERE job_id=?", (running['job_id'],))
    assert erase_database(migrator, 'erase_me')['runtime.observation'] == preview['runtime.observation']
    assert all(count == 0 for count in erase_database(migrator, 'erase_me', dry_run=True).values())
    assert totals() == before
    assert api.report('erase_keep', 'USER_TEST_TOWER_A', 2025, 'asset', 'config/metrics.yaml', 'config/peer_rules.yaml')['metrics'] == keep_report['metrics']
    assert UploadJobs(api).recent('erase_me') == []


def test_pg_pooled_connections_never_carry_tenant_context_or_locks(runtime, monkeypatch):
    from spip import db_pool
    store, api, objects, url = runtime
    monkeypatch.setenv('SPIP_DB_POOL_SIZE', '1')  # force reuse of one physical connection
    db_pool.close_all()
    try:
        with api.connection('alpha') as conn:
            pid = conn.execute('SELECT pg_backend_pid()').fetchone()[0]
            assert conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0] == 'alpha'
            conn.raw.execute('SELECT pg_advisory_xact_lock(424242)')
        with api.connection() as conn:
            assert conn.execute('SELECT pg_backend_pid()').fetchone()[0] == pid  # same session reused
            assert conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0] in ('', None)
            assert conn.execute("SELECT COUNT(*) FROM observation WHERE tenant_id='alpha'").fetchone()[0] == 0
            assert conn.raw.execute('SELECT COUNT(*) FROM pg_locks WHERE locktype=%s AND pid=pg_backend_pid()',
                                ('advisory',)).fetchone()[0] == 0
        with pytest.raises(Exception):
            with api.connection('alpha') as conn:
                conn.execute("SELECT set_config('app.tenant_id','beta',true)")
                raise RuntimeError('rolled back')
        with api.connection() as conn:
            assert conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0] in ('', None)
    finally:
        db_pool.close_all()


def test_pg_frame_cache_is_per_tenant_and_misses_after_an_upload(runtime):
    from spip.import_pipeline import UploadJobs, process_import
    store, api, objects, url = runtime
    first = api.load('gamma')
    assert api.load('gamma') is first  # served from the per-version cache
    assert 'USER_TEST_TOWER_B' not in set(first.entity_id)
    other = api.load('delta')
    upload(api, objects, 'gamma', filename='tower_b', key='gamma-b')
    class Queue:
        def __init__(self): self.messages = []
        def send(self, message): self.messages.append(message)
    queue = Queue()
    UploadJobs(api).dispatch(queue)
    for message in queue.messages:
        assert process_import(store, message, 'config/metrics.yaml', 'config/peer_rules.yaml') == 'SUCCEEDED'
    fresh = api.load('gamma')
    assert fresh is not first and 'USER_TEST_TOWER_B' in set(fresh.entity_id)
    assert api.load('delta') is other  # another tenant's version did not change
    assert 'USER_TEST_TOWER_B' not in set(other.entity_id)


# Existing rows for _affected tests: (entity, year, parent). All asset / EUI, tenant 'gamma'.
AFFECTED_EXISTING = [
    ('DEV', 2025, None), ('DEV', 2024, None), ('DEV_A', 2025, 'DEV'), ('DEV_B', 2025, 'DEV'), ('DEV_B', 2024, 'DEV'),
    ('OLDPARENT', 2025, None), ('MOVER', 2025, 'OLDPARENT'), ('OLD_SIB', 2025, 'OLDPARENT'), ('NEWPARENT', 2025, None),
    ('SOLO', 2025, None), ('EMPTYP', 2025, ''), ('UNREL', 2025, None), ('UNREL_CHILD', 2025, 'UNREL'),
]
# Uploaded rows: update a child, move a child to another parent, update/insert standalone units,
# override a PUBLIC fixture entity and keep an empty-string parent meaning "no parent".
AFFECTED_UPLOAD = [('DEV_B', 2025, 'DEV'), ('MOVER', 2025, 'NEWPARENT'), ('SOLO', 2025, None),
                   ('NEW1', 2025, None), ('P1', 2025, None), ('EMPTYP', 2025, None)]


@pytest.fixture
def affected_tenant(runtime):
    import psycopg
    from spip.datastore import FRAME_COLUMNS
    import pandas as pd
    store, api, objects, url = runtime
    insert = (f"INSERT INTO runtime.observation ({','.join(FRAME_COLUMNS)}) VALUES ("
              + ','.join(['%s'] * len(FRAME_COLUMNS)) + ')')
    with psycopg.connect(url('tenant_migrator')) as conn:
        for entity, year, parent in AFFECTED_EXISTING:
            row = dict.fromkeys(FRAME_COLUMNS)
            row.update(tenant_id='gamma', entity_id=entity, reporting_scope='asset', reporting_year=year,
                       metric_code='ENERGY_INTENSITY_EUI', standardised_value=100.0, canonical_unit='kWh/m2/yr',
                       comparability_status='COMPARABLE', parent_entity_id=parent)
            conn.execute(insert, [row[c] for c in FRAME_COLUMNS])
    prepared = pd.DataFrame([dict(tenant_id='gamma', entity_id=e, reporting_scope='asset', reporting_year=y,
                                  metric_code='ENERGY_INTENSITY_EUI', parent_entity_id=p) for e, y, p in AFFECTED_UPLOAD])
    yield store, prepared
    with psycopg.connect(url('tenant_migrator')) as conn:
        conn.execute("DELETE FROM runtime.observation WHERE tenant_id='gamma'")


def _reference_affected(conn, tenant_id, prepared):
    """The previous expression-based implementation: correct, but unindexable under RLS."""
    from spip.cohort_store import group_key
    from spip.datastore import FRAME_COLUMNS
    from spip.import_baseline import UPSERT_KEY
    columns = ','.join(FRAME_COLUMNS)
    identities = list(prepared[['entity_id', 'reporting_scope']].drop_duplicates().itertuples(index=False, name=None))
    previous = [dict(row) for row in conn.execute(
        f'SELECT {columns} FROM observation WHERE tenant_id IN (?,?) AND (entity_id,reporting_scope) IN ('
        + ','.join('(?,?)' for _ in identities) + ')', ('PUBLIC', tenant_id, *[v for p in identities for v in p]))]
    groups = list({group_key(row) for row in previous + prepared.to_dict('records')})
    natural = [key for key in UPSERT_KEY if key != 'tenant_id']
    visible = {}
    for row in conn.execute(f'SELECT {columns} FROM observation WHERE tenant_id IN (?,?) AND '
            "(reporting_scope,reporting_year,metric_code,COALESCE(NULLIF(parent_entity_id,''),entity_id)) IN ("
            + ','.join('(?,?,?,?)' for _ in groups) + ') ORDER BY CASE WHEN tenant_id=? THEN 0 ELSE 1 END',
            ('PUBLIC', tenant_id, *[v for g in groups for v in g], tenant_id)):
        visible.setdefault(tuple(row[key] for key in natural), dict(row))
    return visible.values()


def _rows(rows):
    return sorted(tuple(sorted((k, str(v)) for k, v in row.items())) for row in rows)


def test_pg_affected_rows_match_the_reference_for_parent_and_child_groups(affected_tenant):
    store, prepared = affected_tenant
    with store.connection('gamma') as conn:
        expected = _rows(_reference_affected(conn, 'gamma', prepared))
        actual = _rows(store._affected(conn, 'gamma', prepared))
    entities = {dict(row)['entity_id'] for row in expected}
    # The scenario really exercises siblings, both parents of a moved child and a PUBLIC row.
    assert {'DEV', 'DEV_A', 'OLDPARENT', 'OLD_SIB', 'NEWPARENT', 'P1'} <= entities
    assert not {'UNREL', 'UNREL_CHILD'} & entities
    assert actual == expected


def test_pg_affected_lookups_can_use_indexes_under_rls(affected_tenant):
    # Under RLS PostgreSQL will not use an index on COALESCE(NULLIF(parent,''),entity);
    # every batch then re-read the whole tenant partition (55 min for a 100 MiB re-upload).
    store, prepared = affected_tenant
    with store.connection('gamma') as conn:
        statements = []
        execute = conn.execute
        def capture(statement, params=()):
            if statement.lstrip().upper().startswith('SELECT') and 'FROM observation' in statement:
                statements.append((statement, params))
            return execute(statement, params)
        conn.execute = capture
        store._affected(conn, 'gamma', prepared)
        conn.execute = execute
        assert statements
        conn.execute('SET LOCAL enable_seqscan = off')
        for statement, params in statements:
            plan = '\n'.join(str(next(iter(dict(row).values()))) for row in conn.execute('EXPLAIN (COSTS OFF) ' + statement, params))
            conditions = [line for line in plan.splitlines() if 'Index Cond' in line]
            assert 'Seq Scan' not in plan and conditions, plan
            # The entity (or parent) column must narrow the index lookup itself, not a post-scan Filter.
            assert all('entity_id' in line for line in conditions), plan
            assert 'COALESCE' not in plan, plan


def test_pg_reused_tenant_id_after_erasure_never_hits_the_old_cache(runtime):
    # Erasure used to delete revision:<tenant>; a reused ID then counted from 1 again and
    # (tenant, version) matched a frame cached before the erasure.
    from spip.import_pipeline import UploadJobs, process_import
    from spip.tenant_erasure import erase_database
    store, api, objects, url = runtime
    class Queue:
        def __init__(self): self.messages = []
        def send(self, message): self.messages.append(message)
    def run(filename, key):
        job = upload(api, objects, 'reuse_me', filename=filename, key=key)
        queue = Queue()
        UploadJobs(api).dispatch(queue)
        message = next(m for m in queue.messages if m['job_id'] == job['job_id'])
        assert process_import(store, message, 'config/metrics.yaml', 'config/peer_rules.yaml') == 'SUCCEEDED'
    run('tower_a', 'reuse-a')
    assert 'USER_TEST_TOWER_A' in set(api.load('reuse_me').entity_id)  # cached for this version
    erase_database(url('tenant_migrator'), 'reuse_me')
    run('tower_b', 'reuse-b')
    entities = set(api.load('reuse_me').entity_id)
    assert 'USER_TEST_TOWER_B' in entities and 'USER_TEST_TOWER_A' not in entities


def test_pg_erasure_starts_a_revision_for_a_tenant_without_one(runtime):
    # A tenant with rows but no revision row (e.g. data loaded before revisions existed) must
    # still move off revision 0, or a reused ID could match a frame cached under version 0.
    import psycopg
    from spip.tenant_erasure import erase_database
    store, api, objects, url = runtime
    with psycopg.connect(url('tenant_migrator')) as conn:
        conn.execute("DELETE FROM runtime.state WHERE key='revision:no_revision'")
    erase_database(url('tenant_migrator'), 'no_revision')
    erase_database(url('tenant_migrator'), 'no_revision')
    with psycopg.connect(url('tenant_migrator')) as conn:
        value = conn.execute("SELECT value FROM runtime.state WHERE key='revision:no_revision'").fetchone()
    assert value == ('2',)


def test_pg_settle_waits_for_a_locked_job_instead_of_treating_it_as_missing(runtime):
    # settle() used to share the claim query that becomes FOR UPDATE SKIP LOCKED in PostgreSQL,
    # so a row locked by another worker read as "no such job" and a DLQ record was kept forever.
    import threading, time as _time
    import psycopg
    from spip.import_pipeline import UploadJobs
    store, api, objects, url = runtime
    job = upload(api, objects, 'settle_lock', key='settle')
    class Queue:
        def __init__(self): self.messages = []
        def send(self, message): self.messages.append(message)
    queue = Queue()
    UploadJobs(api).dispatch(queue)
    message = next(m for m in queue.messages if m['job_id'] == job['job_id'])
    result = []
    with psycopg.connect(url('tenant_migrator')) as holder:
        holder.execute('SELECT 1 FROM runtime.upload_job WHERE job_id=%s FOR UPDATE', (job['job_id'],))
        worker = threading.Thread(target=lambda: result.append(UploadJobs(store).settle(message, dead_letter=True)))
        worker.start()
        _time.sleep(0.5)
        assert worker.is_alive(), result  # blocked on the lock, not answered from a skipped row
    worker.join(10)
    assert result == [True]


def test_pg_cohort_members_sort_like_python(runtime):
    # CohortStore compares (value, member) keys in Python (code point order) and in SQL. Under a
    # linguistic collation such as en_US, 'E-2' sorts after 'E1' and 'b' before 'C', so the
    # median cursor could step to the wrong member on ties.
    import psycopg
    store, api, objects, url = runtime
    members = ['E1', 'E-2', 'b', 'C', 'e1', 'E_3']
    with psycopg.connect(url('tenant_migrator')) as conn:
        conn.execute("DELETE FROM runtime.cohort_value WHERE owner='collate_t'")
        for member in members:
            conn.execute("INSERT INTO runtime.cohort_value(owner,cohort,member,value) VALUES ('collate_t','c',%s,1)", (member,))
        ordered = [row[0] for row in conn.execute(
            "SELECT member FROM runtime.cohort_value WHERE owner='collate_t' ORDER BY value, member")]
        after = [row[0] for row in conn.execute(
            "SELECT member FROM runtime.cohort_value WHERE owner='collate_t' AND (value, member) > (1, %s) "
            "ORDER BY value, member", ('E-2',))]
        conn.execute("DELETE FROM runtime.cohort_value WHERE owner='collate_t'")
    assert ordered == sorted(members)
    assert after == [m for m in sorted(members) if m > 'E-2']
