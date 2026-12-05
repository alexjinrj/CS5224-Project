"""Synthetic fixture validation belongs to tests, not public-data preparation."""
import pandas as pd

from spip.prepare_data import COLUMNS, check_data


def test_private_sample_matches_the_current_data_contract():
    sample = pd.read_csv('tests/functional/fixtures/private_esg_sample.csv',
                         dtype={'postal_code': 'string'}, keep_default_na=False, na_values=[''])
    for column in ('measurement_boundary', 'parent_entity_id', 'boundary_note', 'source_location'):
        sample[column] = 'SOURCE_ASSET' if column == 'measurement_boundary' else None
    dictionary = pd.read_csv('config/metric_dictionary.csv').set_index('metric_code')
    check_data(sample[COLUMNS], dictionary)
