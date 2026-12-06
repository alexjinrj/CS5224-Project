"""Source-backed regressions: no invented parent, no lost aggregate, no false gap."""
import sqlite3
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from spip import api
from spip.auth import Authenticator
from spip.contract import analyse_dataframe_to_contract
from spip.import_baseline import ImportError_, normalise_observations
from spip.local_store import LocalStore
from spip.prepare_data import build_public_data

METRICS = 'config/metrics.yaml'
RULES = 'config/peer_rules.yaml'
MANDARIN = 'SG_039797_LATEST_886'
MARINA = 'SG_039594_LATEST_690'
SUNTEC = 'SG_038987_LATEST_734'
EUI = 'ENERGY_INTENSITY_EUI'


@pytest.fixture(scope='module')
def baseline():
    return build_public_data()


def analyse(frame, entity_id):
    return analyse_dataframe_to_contract(frame, entity_id, METRICS, RULES, 2025)


def energy(report):
    return next(m for m in report['metrics'] if m['metric_code'] == EUI)


def test_combined_components_keep_provenance_and_unknown_parent(baseline):
    rows = baseline[baseline.entity_id.eq(MANDARIN)]
    assert set(rows.reporting_year) == {2022, 2023, 2024, 2025}
    assert set(rows.raw_value) == {'Combined'}
    assert rows.standardised_value.isna().all()
    assert set(rows.measurement_boundary) == {'COMBINED_COMPONENT'}
    assert rows.parent_entity_id.isna().all()
    assert rows.source_location.str.contains('Dataset!').all()
    metric = energy(analyse(baseline, MANDARIN))
    assert metric['comparability_status'] == 'COMBINED_METERING'
    assert metric['data_quality']['parent_entity_id'] is None
    assert metric['data_quality']['raw_value'] == 'Combined'
    assert 'main' not in (metric['data_quality']['parent_entity_id'] or '')
    assert metric['gap_analysis']['is_flagged'] is None
    assert 'not disclosed' not in metric['gap_analysis']['recommendation_signal']
    assert 'source does not identify' in metric['gap_analysis']['recommendation_signal']


def test_ambiguous_numeric_main_record_is_preserved_but_quarantined(baseline):
    rows = baseline[baseline.entity_id.eq(MARINA)]
    assert rows.standardised_value.notna().all()
    assert set(rows.measurement_boundary) == {'UNRESOLVED'}
    assert set(rows.comparability_status) == {'BOUNDARY_MISMATCH'}
    metric = energy(analyse(baseline, MARINA))
    assert metric['standardised_value'] is None and metric['benchmark'] is None
    assert metric['data_quality']['reported_value'] == pytest.approx(312.040104)
    assert metric['data_quality']['source_location'].endswith('K692')
    assert '1,300 hotel rooms' in metric['data_quality']['boundary_note']
    assert metric['gap_analysis']['is_flagged'] is None
    assert metric['data_quality']['parent_entity_id'] is None


def test_reviewed_development_retains_values_without_comparing_to_single_assets(baseline):
    report = analyse(baseline, SUNTEC)
    assert report['measurement_boundary']['type'] == 'AGGREGATED_DEVELOPMENT'
    metric = energy(report)
    assert metric['standardised_value'] > 0
    assert metric['data_quality']['measurement_boundary'] == 'AGGREGATED_DEVELOPMENT'
    assert metric['benchmark'] is None  # cannot borrow the ordinary mixed-development pool
    assert metric['gap_analysis']['is_flagged'] is None


def _rows(count=1, boundary='SOURCE_ASSET', prefix='X', **overrides):
    rows = []
    for i in range(count):
        row = dict(entity_id=f'{prefix}{i}', reporting_year=2025, reporting_scope='ASSET',
                   metric_code=EUI, standardised_value=100+i, canonical_unit='kWh/m2/yr',
                   comparability_status='COMPARABLE', property_type='OFFICE', region='SG',
                   measurement_boundary=boundary)
        row.update(overrides)
        rows.append(row)
    return pd.DataFrame(rows)


def test_peer_fallback_cannot_mix_measurement_boundaries():
    target = _rows(prefix='TARGET', boundary='AGGREGATED_DEVELOPMENT')
    ordinary = _rows(count=10, prefix='SINGLE')
    result = analyse(pd.concat([target, ordinary]), 'TARGET0')
    assert energy(result)['benchmark'] is None
    developments = _rows(count=5, prefix='DEV', boundary='AGGREGATED_DEVELOPMENT')
    result = analyse(pd.concat([target, ordinary, developments]), 'TARGET0')
    assert result['peer_cohort']['sample_size_n'] == 5


def test_aliases_of_one_reporting_group_cannot_inflate_peer_sample():
    target = _rows(prefix='TARGET')
    aliases = _rows(count=8, prefix='ALIAS', parent_entity_id='ONE_SHARED_UNIT', boundary_note='Synthetic alias fixture')
    assert energy(analyse(pd.concat([target, aliases]), 'TARGET0'))['benchmark'] is None
    same_target = _rows(count=8, prefix='ALIAS', parent_entity_id='TARGET0', boundary_note='Synthetic alias fixture')
    assert energy(analyse(pd.concat([target, same_target]), 'TARGET0'))['benchmark'] is None


def test_last_duplicate_can_withdraw_an_earlier_comparable_observation():
    frame = _rows()
    withdrawn = frame.copy()
    withdrawn['standardised_value'] = None
    withdrawn['comparability_status'] = 'COMBINED_METERING'
    withdrawn['measurement_boundary'] = 'COMBINED_COMPONENT'
    report = analyse(pd.concat([frame, withdrawn]), 'X0')
    assert energy(report)['standardised_value'] is None
    assert energy(report)['gap_analysis']['is_flagged'] is None


def test_boundary_is_per_metric_not_assumed_for_whole_entity():
    shared = _rows(standardised_value=None, comparability_status='COMBINED_METERING', measurement_boundary='COMBINED_COMPONENT')
    water = _rows()
    water['metric_code'] = 'WATER_INTENSITY'
    water['canonical_unit'] = 'm3/m2/yr'
    report = analyse(pd.concat([shared, water]), 'X0')
    assert energy(report)['gap_analysis']['is_flagged'] is None
    metric = next(m for m in report['metrics'] if m['metric_code'] == 'WATER_INTENSITY')
    assert metric['standardised_value'] == 100
    assert metric['comparability_status'] == 'COMPARABLE'


@pytest.mark.parametrize('kind', ['COMBINED_COMPONENT', 'UNRESOLVED', 'UNKNOWN_KIND'])
def test_import_rejects_falsely_comparable_or_unknown_boundaries(kind):
    with pytest.raises(ImportError_):
        normalise_observations(_rows(boundary=kind), 'tenant_a', METRICS)


def test_metadata_survives_sql_and_catalogue_does_not_hide_unavailable_assets(tmp_path, monkeypatch, baseline):
    path = tmp_path / 'baseline.csv'
    baseline.to_csv(path, index=False)
    store = LocalStore(tmp_path / 'db.sqlite3', path)
    store.prepare_statistics(METRICS, RULES)
    monkeypatch.setattr(api, '_datasource', store)
    monkeypatch.setattr(api, '_authenticator', Authenticator(enabled=False, demo_tenant='tenant_a'))
    api._analysis_cache.clear()
    client = TestClient(api.app)
    catalog = client.get('/entities', params={'scope': 'asset'}).json()['entities']
    mandarin = next(e for e in catalog if e['entity_id'] == MANDARIN)
    assert mandarin['usable_reporting_years'] == []
    assert mandarin['data_availability'] == 'NO_COMPARABLE_VALUES'
    assert mandarin['measurement_boundary'] == 'COMBINED_COMPONENT'
    assert mandarin['parent_entity_id'] is None
    response = client.get('/analysis/'+MARINA, params={'reporting_year': 2025})
    assert energy(response.json())['data_quality']['reported_value'] == pytest.approx(312.040104)
    with sqlite3.connect(store.path) as conn:
        row = conn.execute('SELECT raw_value, measurement_boundary, parent_entity_id, source_location FROM observation WHERE entity_id=? LIMIT 1', (MANDARIN,)).fetchone()
        assert row[0] == 'Combined' and row[1] == 'COMBINED_COMPONENT' and row[2] is None
        assert 'Dataset!' in row[3]
    # A conventional nine-column CSV cannot silently erase an unresolved source boundary.
    replacement = _rows(entity_id=MARINA).drop(columns=['measurement_boundary'])
    with pytest.raises(ImportError_, match='boundary'):
        store.import_csv(replacement, b'raw', 'attempt.csv', 'tenant_a', METRICS)


def test_explicit_parent_requires_a_visible_aggregated_unit(tmp_path, baseline):
    path = tmp_path / 'baseline.csv'
    baseline.to_csv(path, index=False)
    store = LocalStore(tmp_path / 'db.sqlite3', path)
    child = _rows(standardised_value=None, comparability_status='COMBINED_METERING', measurement_boundary='COMBINED_COMPONENT', parent_entity_id=MARINA, boundary_note='Claimed parent, but parent boundary has not been verified.')
    with pytest.raises(ImportError_, match='explicitly aggregated'):
        store.import_csv(child, b'source', 'child.csv', 'tenant_a', METRICS)
    child['parent_entity_id'] = SUNTEC
    child['boundary_note'] = 'Synthetic test assertion only; not a public source mapping.'
    store.import_csv(child, b'source', 'child.csv', 'tenant_a', METRICS)
    frame = store.load('tenant_a')
    row = frame[frame.entity_id.eq('X0')].iloc[0]
    assert row.parent_entity_id == SUNTEC
    assert frame[frame.tenant_id.eq('PUBLIC') & frame.entity_id.eq(MANDARIN)].parent_entity_id.isna().all()


def test_existing_sqlite_schema_upgrade_preserves_private_observations_and_reports(tmp_path):
    from spip.datastore import FRAME_COLUMNS
    old_columns = [c for c in FRAME_COLUMNS if c not in {
        'raw_value', 'raw_unit', 'gross_floor_area_sqm', 'operational_boundary',
        'measurement_boundary', 'parent_entity_id', 'boundary_note', 'source_location',
    }]
    db = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE observation (' + ', '.join(c+' TEXT' for c in old_columns) + ', PRIMARY KEY (tenant_id,entity_id,reporting_year,reporting_scope,metric_code))')
        data = dict(tenant_id='tenant_a', entity_id='PRIVATE', entity_name='Private Tower', reporting_scope='asset', reporting_year='2025', metric_code=EUI, standardised_value='123', canonical_unit='kWh/m2/yr', comparability_status='COMPARABLE')
        conn.execute('INSERT INTO observation ('+', '.join(old_columns)+') VALUES ('+', '.join('?' for _ in old_columns)+')', [data.get(c) for c in old_columns])
    store = LocalStore(db, 'tests/functional/fixtures/their.csv')
    frame = store.load('tenant_a')
    assert frame[frame.entity_id.eq('PRIVATE')].iloc[0].entity_name == 'Private Tower'
    with store.connection() as conn:
        conn.execute("INSERT INTO analysis_job(job_id,tenant_id,idempotency_key,payload,status,result) VALUES ('historical','tenant_a','retained-report','{}','SUCCEEDED','{\"historical\":true}')")
    reopened = LocalStore(db, 'tests/functional/fixtures/their.csv')
    assert reopened.get_analysis('tenant_a', 'historical')['result'] == {'historical': True}
    with sqlite3.connect(db) as conn:
        assert 'measurement_boundary' in {r[1] for r in conn.execute('PRAGMA table_info(observation)')}


def test_known_parent_value_is_referenced_not_allocated_and_never_borrowed_from_another_year():
    parent = _rows(prefix='PARENT', boundary='AGGREGATED_DEVELOPMENT')
    child = _rows(prefix='CHILD', boundary='COMBINED_COMPONENT', standardised_value=None,
                  comparability_status='COMBINED_METERING', parent_entity_id='PARENT0',
                  boundary_note='Synthetic source explicitly names the parent reporting unit.')
    metric = energy(analyse(pd.concat([parent, child]), 'CHILD0'))
    assert metric['standardised_value'] is None
    assert metric['data_quality']['parent_observation']['reported_value'] == 100
    assert metric['data_quality']['parent_observation']['benchmark_eligible'] is True
    parent['reporting_year'] = 2024
    metric = energy(analyse(pd.concat([parent, child]), 'CHILD0'))
    assert metric['data_quality']['parent_observation']['reported_value'] is None


def test_batched_boundary_checks_hold_across_lookup_chunks(tmp_path, baseline):
    """Set-based validation (500 identities per query) keeps the per-entity rules."""
    path = tmp_path / 'baseline.csv'
    baseline.to_csv(path, index=False)
    store = LocalStore(tmp_path / 'db.sqlite3', path)
    filler = _rows(count=600, prefix='BULK')
    unresolved = _rows(entity_id=MARINA).drop(columns=['measurement_boundary'])
    with pytest.raises(ImportError_, match=MARINA):
        store.import_csv(pd.concat([filler, unresolved]), b'raw', 'bulk.csv', 'tenant_a', METRICS)
    development = _rows(prefix='DEV', boundary='AGGREGATED_DEVELOPMENT')
    children = _rows(count=600, prefix='CHILD', parent_entity_id='DEV0', boundary_note='Synthetic child fixture')
    orphan = _rows(prefix='ORPHAN', parent_entity_id='BULK3', boundary_note='Synthetic orphan fixture')
    with pytest.raises(ImportError_, match="'BULK3'"):
        store.import_csv(pd.concat([development, children, orphan]), b'raw', 'kids.csv', 'tenant_a', METRICS)
    summary = store.import_csv(pd.concat([development, children]), b'raw', 'kids.csv', 'tenant_a', METRICS)
    assert summary['inserted'] == 601


@pytest.mark.parametrize('supplied', [
    dict(measurement_boundary='SOURCE_ASSET'),                        # type without evidence
    dict(boundary_note='Reviewed against the owner disclosure.'),     # evidence without type
])
def test_replacing_unresolved_boundary_needs_both_type_and_evidence(tmp_path, baseline, supplied):
    path = tmp_path / 'baseline.csv'
    baseline.to_csv(path, index=False)
    store = LocalStore(tmp_path / 'db.sqlite3', path)
    replacement = _rows(entity_id=MARINA).drop(columns=['measurement_boundary'])
    for column, value in supplied.items():
        replacement[column] = value
    with pytest.raises(ImportError_, match='boundary_note'):
        store.import_csv(replacement, b'raw', 'attempt.csv', 'tenant_a', METRICS)
    # Supplying both is the documented way to replace it.
    replacement['measurement_boundary'] = 'SOURCE_ASSET'
    replacement['boundary_note'] = 'Synthetic test: reviewed against the owner disclosure.'
    store.import_csv(replacement, b'raw', 'ok.csv', 'tenant_a', METRICS)


@pytest.mark.parametrize('padding', [
    dict(entity_id=f' {MARINA} '),
    dict(reporting_scope=' ASSET '),
    dict(entity_id=f'\t{MARINA}  ', reporting_scope=' asset\t'),
])
def test_padded_identities_cannot_bypass_boundary_evidence(tmp_path, baseline, padding):
    # Imports store trimmed, lower-case identities, so the evidence check must
    # compare the same normalised form, not the raw CSV text.
    path = tmp_path / 'baseline.csv'
    baseline.to_csv(path, index=False)
    store = LocalStore(tmp_path / 'db.sqlite3', path)
    replacement = _rows(entity_id=MARINA, measurement_boundary='SOURCE_ASSET')
    for column, value in padding.items():
        replacement[column] = value
    with pytest.raises(ImportError_, match='boundary_note'):
        store.import_csv(replacement, b'raw', 'attempt.csv', 'tenant_a', METRICS)


def test_lowercase_combined_metering_is_classified_as_a_combined_component():
    rows = _rows(boundary=None, standardised_value=None, comparability_status='combined_metering')
    frame = normalise_observations(rows, 'tenant_a', METRICS)
    assert frame.loc[0, 'comparability_status'] == 'COMBINED_METERING'
    assert frame.loc[0, 'measurement_boundary'] == 'COMBINED_COMPONENT'
