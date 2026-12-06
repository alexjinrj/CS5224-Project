"""Exact indexed statistics must match full reference recomputation after edits."""
import random
import sqlite3
import statistics

import pandas as pd
import pytest

from spip.cohort_store import CohortStore, SCHEMA, cohort_keys
from spip.contract import analyse_dataframe_to_contract
from spip.local_store import LocalStore
from spip.peers import load_peer_rules

METRICS, RULES = 'config/metrics.yaml', 'config/peer_rules.yaml'


def test_cursor_survives_duplicates_pivot_deletion_and_random_replacements():
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    rng, values = random.Random(5224), {}
    for batch in range(100):
        index = CohortStore(connection, 'PUBLIC')
        for _ in range(12):
            member = f'm{rng.randrange(35)}'
            if member in values:
                index.remove('cohort', member)
                del values[member]
            if rng.random() < .8:
                value = rng.randrange(12)
                index.insert('cohort', member, value)
                values[member] = value
        index.finish()
        row = connection.execute('SELECT * FROM cohort_stats').fetchone()
        assert row['n'] == len(values)
        assert row['total'] == pytest.approx(sum(values.values()))
        if values:
            assert (row['pivot_value'] + row['upper_value']) / 2 == statistics.median(values.values())
            assert row['pivot_rank'] == (len(values) + 1) // 2


@pytest.mark.parametrize('direction', ['lower_is_better', 'higher_is_better'])
def test_target_exclusion_and_tie_percentile(direction):
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    rules = load_peer_rules(RULES)
    for n in (6, 7, 8, 9):
        connection.execute('DELETE FROM cohort_value')
        connection.execute('DELETE FROM cohort_stats')
        index = CohortStore(connection, 'PUBLIC')
        rows = [dict(member=str(i), value=i//2, reporting_scope='asset', reporting_year=2025,
                     metric_code='ENERGY_INTENSITY_EUI', canonical_unit='kWh/m2/yr',
                     measurement_boundary='SOURCE_ASSET', property_type='OFFICE', region='SG') for i in range(n)]
        for row in rows:
            for _, key in cohort_keys(row, rules):
                index.insert(key, row['member'], row['value'])
        index.finish()
        for target in rows:
            peers = [r['value'] for r in rows if r['member'] != target['member']]
            result = index.evaluate(target, rules, direction)
            assert result['median'] == statistics.median(peers)
            assert result['mean'] == pytest.approx(statistics.mean(peers))
            better = sum(v < target['value'] if direction=='lower_is_better' else v > target['value'] for v in peers)
            worse = sum(v > target['value'] if direction=='lower_is_better' else v < target['value'] for v in peers)
            assert result['rank'] == better+1
            assert result['percentile'] == round(worse / len(peers)*100, 2)


def test_indexed_reports_equal_reference_across_updates_and_restart(tmp_path):
    store = LocalStore(tmp_path/'db', 'tests/functional/fixtures/their.csv')
    rng = random.Random(42)
    for iteration in range(12):
        rows = []
        for i in range(8):
            rows.append(dict(entity_id=f'X{i}', reporting_scope='asset', reporting_year=2025,
                             metric_code='ENERGY_INTENSITY_EUI', standardised_value=rng.choice([120,150,200,250]) if i else None,
                             canonical_unit='kWh/m2/yr', comparability_status='COMPARABLE' if i else 'INCOMPLETE_DATA',
                             property_type='OFFICE' if i%2 else 'HOTEL',region='SG'))
        frame = pd.DataFrame(rows)
        store.import_csv(frame, frame.to_csv(index=False).encode(), 'test.csv', 'A', METRICS)
        if iteration == 5:
            store = LocalStore(store.path, store.baseline)
        visible = store.load('A')
        for entity in ('X0','X1','X2','P1'):
            indexed = store.report('A', entity, 2025, 'asset', METRICS, RULES)
            indexed.pop('data_revision')
            indexed.pop('statistics_version')
            reference = analyse_dataframe_to_contract(visible, entity, METRICS, RULES, 2025, tenant_id='A')
            assert indexed == reference
        assert 'X1' not in {r['entity_id'] for r in store.catalogue('B')}


def test_private_metadata_does_not_move_public_observations_in_other_years(tmp_path):
    rows=[dict(tenant_id='PUBLIC',entity_id=f'P{i}',reporting_scope='asset',reporting_year=year,
               metric_code='ENERGY_INTENSITY_EUI',standardised_value=100+i*10,canonical_unit='kWh/m2/yr',
               comparability_status='COMPARABLE',property_type='OFFICE',region='SG')
          for i in range(7) for year in (2024,2025)]
    baseline=tmp_path/'baseline.csv'
    pd.DataFrame(rows).to_csv(baseline,index=False)
    store=LocalStore(tmp_path/'db',baseline)
    update=pd.DataFrame([dict(rows[1],property_type='HOTEL')])
    store.import_csv(update,b'source','correction.csv','A',METRICS)
    for year in (2024,2025):
        indexed=store.report('A','P2',year,'asset',METRICS,RULES)
        indexed.pop('data_revision');indexed.pop('statistics_version')
        assert indexed==analyse_dataframe_to_contract(store.load('A'),'P2',METRICS,RULES,year,tenant_id='A')


def test_aliases_use_one_canonical_member_before_region_fallback(tmp_path):
    rows=[dict(tenant_id='PUBLIC',entity_id=entity,reporting_scope='asset',reporting_year=2025,
               metric_code='ENERGY_INTENSITY_EUI',standardised_value=100+i*10,canonical_unit='kWh/m2/yr',
               comparability_status='COMPARABLE',property_type='OFFICE',region='SG')
          for i,entity in enumerate(['TARGET','P1','P2','P3','P4','ROOT'])]
    rows[-1]['region']='OTHER'
    rows += [dict(rows[-1],entity_id=alias,region='SG',parent_entity_id='ROOT',boundary_note='Synthetic alias mapping')
             for alias in ('ALIAS1','ALIAS2','ALIAS3')]
    path=tmp_path/'baseline.csv'
    pd.DataFrame(rows).to_csv(path,index=False)
    store=LocalStore(tmp_path/'db',path)
    store.prepare_statistics(METRICS,RULES)
    for update in (None, 175):
        if update:
            correction=pd.DataFrame([dict(rows[5],standardised_value=update)])
            store.import_csv(correction,b'source','correction.csv','A',METRICS)
        indexed=store.report('A','TARGET',2025,'asset',METRICS,RULES)
        indexed.pop('data_revision');indexed.pop('statistics_version')
        assert indexed==analyse_dataframe_to_contract(store.load('A'),'TARGET',METRICS,RULES,2025,tenant_id='A')
        assert indexed['peer_cohort']['sample_size_n']==5
        assert indexed['peer_cohort']['fallback_reason']=='same_property_type'


def test_batch_removal_leaves_exactly_the_state_of_sequential_removal():
    rng = random.Random(7)
    def database():
        connection = sqlite3.connect(':memory:')
        connection.row_factory = sqlite3.Row
        connection.executescript(SCHEMA)
        return connection
    one, many = database(), database()
    values = {}
    for batch in range(150):
        sequential, batched = CohortStore(one, 'PUBLIC'), CohortStore(many, 'PUBLIC')
        doomed = rng.sample(sorted(values), k=min(len(values), rng.randrange(0, 15)))
        if rng.random() < .1:
            doomed = sorted(values)  # empty the cohort entirely
        for member in doomed:
            sequential.remove('cohort', member)
            del values[member]
        batched.remove_many('cohort', doomed + doomed[:2] + ['absent'])  # duplicates/unknowns are no-ops
        for _ in range(rng.randrange(0, 12)):
            member = f'm{rng.randrange(60)}'
            if member in values:
                continue
            value = rng.randrange(10)  # many ties, so pivot deletion is frequent
            values[member] = value
            sequential.insert('cohort', member, value)
            batched.insert('cohort', member, value)
        sequential.finish()
        batched.finish()
        assert tuple(one.execute('SELECT * FROM cohort_stats').fetchone() or ()) == \
               tuple(many.execute('SELECT * FROM cohort_stats').fetchone() or ())
        if values:
            row = many.execute('SELECT * FROM cohort_stats').fetchone()
            assert (row['pivot_value'] + row['upper_value']) / 2 == statistics.median(values.values())
