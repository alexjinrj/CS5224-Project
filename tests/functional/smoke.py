"""Offline API/consumer smoke: upload -> delivered task -> indexed report.

Run from the repository root: uv run python tests/functional/smoke.py
Uses a temporary database; does not require a running server or touch AWS.
"""
import json
import os
from pathlib import Path
import sqlite3
import tempfile


def metric(report, code):
    return next(item for item in report['metrics'] if item['metric_code'] == code)


def main():
    with tempfile.TemporaryDirectory(prefix='spip-smoke-') as directory:
        # Set before importing the application so no real runtime is opened.
        for key in list(os.environ):
            if key.startswith('SPIP_'):
                del os.environ[key]
        database = Path(directory) / 'spip.sqlite3'
        os.environ.update(SPIP_AUTH_ENABLED='false', SPIP_DEMO_TENANT='LOCAL',
                          SPIP_LOCAL_DATABASE=str(database))
        from fastapi.testclient import TestClient
        from spip import api
        from spip.import_pipeline import process_import, UploadJobs
        class TestQueue:
            def __init__(self):
                self.messages = []
            def send(self, envelope):
                self.messages.append(envelope)  # No AWS traffic.
            def deliver(self, job_id):
                UploadJobs(api._datasource).dispatch(self)
                envelope = next(m for m in reversed(self.messages) if m['job_id'] == job_id)
                return process_import(api._datasource, envelope, api.METRICS, api.RULES)
        api._import_queue = TestQueue()
        api._datasource.prepare_statistics(api.METRICS, api.RULES)
        app = api.app

        with TestClient(app) as client:
            assert client.get('/health').status_code == 200
            for name in ('tower_a.csv', 'tower_b.csv'):
                path = Path('tests/user/data') / name
                response = client.post('/imports', files={'file': (name, path.read_bytes(), 'text/csv')})
                assert response.status_code == 202, response.text
                job = response.json()
                assert api._import_queue.deliver(job['job_id']) == 'SUCCEEDED'
                assert client.get('/imports/'+job['job_id']).json()['summary']['inserted'] == 12
            with sqlite3.connect(database) as connection:
                assert connection.execute('SELECT COUNT(*) FROM analysis_job').fetchone()[0] == 0
            entities = {item['entity_id']: item for item in client.get('/entities').json()['entities']}
            reports = {}
            for suffix in ('A', 'B'):
                entity = f'USER_TEST_TOWER_{suffix}'
                assert set(entities[entity]['reporting_years']) == {2024, 2025}
                for year in (2024, 2025):
                    response = client.get('/analysis/'+entity, params={'scope':'asset','reporting_year':year})
                    assert response.status_code == 200, response.text
                    reports[suffix,year] = response.json()
            a, b = reports['A', 2025], reports['B', 2025]
            eui = 'ENERGY_INTENSITY_EUI'
            assert metric(a, eui)['standardised_value'] == 145
            assert metric(b, eui)['standardised_value'] == 260
            assert metric(a, eui)['benchmark'] is not None
            assert metric(b, 'RENEWABLE_SHARE')['gap_analysis']['gap_type'] == 'DISCLOSURE_GAP'
            assert a['measurement_boundary']['type'] == b['measurement_boundary']['type']
            path = Path('tests/user/data/tower_a.csv')
            response = client.post('/imports', files={'file': (path.name, path.read_bytes(), 'text/csv')})
            assert response.status_code == 202, response.text
            job = response.json()
            assert api._import_queue.deliver(job['job_id']) == 'SUCCEEDED'
            summary = client.get('/imports/'+job['job_id']).json()['summary']
            assert summary['inserted'] == 0 and summary['updated'] == 12
        print(json.dumps({'passed': True, 'automatic_statistics_update': True,
                          'two_properties_two_years': True, 'indexed_sql_reports': True,
                          'eui_2025': {'tower_a': 145, 'tower_b': 260},
                          'unit_conversion': True, 'missing_value_gap': True,
                          'reimport_updates': True}, indent=2))


if __name__ == '__main__':
    main()
