"""Prepare the public ESG CSV. Run: uv run spip-prepare-data

Inputs: two BCA snapshots, curated SGX report values, and grid factors in data/raw.
Output: data/cleaned/public_esg_baseline.csv. No benchmarking or database setup.
"""
from pathlib import Path
import math
import json
import hashlib

import yaml

from .boundaries import validate_boundaries

import pandas as pd

def _project_root():
    """Source checkout root; an installed (non-editable) package uses the working directory."""
    source = Path(__file__).resolve().parents[2]
    return source if (source / 'config').is_dir() else Path.cwd()


ROOT = _project_root()
RAW = ROOT / 'data/raw'
OUTPUT = ROOT / 'data/cleaned/public_esg_baseline.csv'
COLUMNS = [
    'tenant_id', 'visibility', 'entity_id', 'postal_code', 'entity_name',
    'property_type', 'region', 'reporting_scope', 'reporting_year',
    'period_start', 'period_end', 'gross_floor_area_sqm', 'metric_code',
    'raw_value', 'raw_unit', 'standardised_value', 'canonical_unit',
    'comparability_status', 'operational_boundary', 'source_reference',
    'measurement_boundary', 'parent_entity_id', 'boundary_note', 'source_location',
]
GREEN_RATINGS = {
    'Uncertified': 0, 'Certified': 1, 'Legislated': 1,
    'Gold': 2, 'GoldPlus': 3, 'Platinum': 4, 'Super Low Energy': 4,
}
EUI_MAX = 2500  # Project screening rule, not a regulatory threshold.


def clean_eui(cell, laboratory_share=0):
    """Return a usable number and status; keep unavailable values out of comparisons."""
    if str(cell).strip().upper() == 'COMBINED':
        return None, 'COMBINED_METERING'
    value = pd.to_numeric(cell, errors='coerce')
    if pd.isna(value) or 0 <= value < 0.000001:
        return None, 'INCOMPLETE_DATA'
    if not math.isfinite(value) or value < 0 or value > EUI_MAX:
        return None, 'ANOMALY_FLAGGED'
    if pd.notna(laboratory_share) and laboratory_share >= 0.5:
        return float(value), 'SPECIAL_USE_ISOLATED'
    return float(value), 'COMPARABLE'


def _source_boundary(row, entity_id, reviews):
    """Treat explicit placeholders/ambiguous metadata as evidence, not missingness."""
    kind, note, parent = 'SOURCE_ASSET', '', None
    if str(row['Building Type']).strip().casefold() == 'combined':
        kind = 'COMBINED_COMPONENT'
        note = ('Source marks this as Combined. Electricity metering and/or cooling is shared; '
                'the source supplies no component-to-parent mapping. Do not infer a parent or allocate an EUI.')
    else:
        combined = [str(c) for c, value in row.items() if str(value).strip().casefold() == 'combined']
        if combined:
            kind = 'UNRESOLVED'
            note = ('Numeric reporting row also contains Combined in: ' + ', '.join(combined)
                    + '. Its coverage must be reviewed before use as an independent peer.')
    review = reviews.get(entity_id)
    if review:
        if str(row['Building Name']).strip() != review['expected_name']:
            raise ValueError(f'Boundary review no longer matches source row: {entity_id}')
        kind, note = review['measurement_boundary'], review['boundary_note']
        note += ' Evidence: ' + review['evidence']
        parent = review.get('parent_entity_id')
    return dict(measurement_boundary=kind, parent_entity_id=parent, boundary_note=note)


def build_public_data():
    dictionary = pd.read_csv(ROOT / 'config/metric_dictionary.csv').set_index('metric_code')
    factors = pd.read_csv(RAW / 'grid_emission_factors.csv').set_index('reporting_year')
    manifest = json.loads((RAW / 'source_manifest.json').read_text())
    for source in manifest['sources']:
        actual = hashlib.sha256((ROOT / source['path']).read_bytes()).hexdigest()
        if actual != source['sha256']:
            raise ValueError(f"Source snapshot changed: {source['path']}; review the manifest and boundary evidence before rebuilding")
    records = []
    reviews = yaml.safe_load((ROOT / 'config/measurement_boundaries.yaml').read_text())['reviews']
    seen_reviews = set()

    def add(base, year, metric, raw, unit, value, status, source, location=None):
        records.append({**base, 'reporting_year': year,
            'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31',
            'metric_code': metric, 'raw_value': raw, 'raw_unit': unit,
            'standardised_value': value, 'canonical_unit': dictionary.loc[metric, 'canonical_unit'],
            'comparability_status': status, 'source_reference': source, 'source_location': location})

    # 1. Read both BCA releases. Their column names differ, so list the mapping here.
    old = pd.read_csv(RAW / 'Listing of Building Energy Performance Data 2020.csv')
    latest = pd.read_excel(RAW / 'bca-bebr-data.xlsx', sheet_name='Dataset')
    latest = latest.dropna(subset=['Building Type', 'Building Postal Code'])
    sources = [
        (old, '2020', [2017, 2018, 2019, 2020], 'buildingname', 'mainbuildingfunction', 'grossfloorarea'),
        (latest, 'LATEST', [2022, 2023, 2024, 2025], 'Building Name', 'Building Type', 'Total GFA of Building/ Development (m2)'),
    ]
    for frame, release, years, name_col, type_col, area_col in sources:
        for index, row in frame.iterrows():
            if release == '2020':
                match = pd.Series([str(row['buildingaddress'])]).str.extract(r'(\d{6})').iloc[0, 0]
                postal = str(match) if pd.notna(match) else None
            else:
                postal = str(int(row['Building Postal Code'])).zfill(6)
            base = dict(tenant_id='PUBLIC', visibility='PUBLIC_BASELINE',
                entity_id=f'SG_{postal or "UNKNOWN"}_{release}_{index}', postal_code=postal,
                entity_name=str(row[name_col]).strip() if pd.notna(row[name_col]) else f'UNKNOWN_ASSET_{postal}',
                property_type=str(row[type_col]).strip().upper().replace(' ', '_'),
                region='SG', reporting_scope='ASSET',
                gross_floor_area_sqm=pd.to_numeric(str(row[area_col]).replace(',', ''), errors='coerce'),
                operational_boundary='SOURCE_REPORTED_GFA', measurement_boundary='SOURCE_ASSET',
                parent_entity_id=None, boundary_note='')
            if release == 'LATEST':
                base.update(_source_boundary(row, base['entity_id'], reviews))
                if base['entity_id'] in reviews:
                    seen_reviews.add(base['entity_id'])
                base['operational_boundary'] = {
                    'SOURCE_ASSET': 'SOURCE_REPORTED_GFA', 'COMBINED_COMPONENT': 'SHARED_METER_OR_CHILLER',
                    'UNRESOLVED': 'BOUNDARY_UNRESOLVED', 'AGGREGATED_DEVELOPMENT': 'DEVELOPMENT_GFA',
                }[base['measurement_boundary']]
            source = 'BCA_BEBR_2020_CSV' if release == '2020' else 'BCA_BEBR_LATEST_XLSX'

            # 2. Keep missing certification unknown, rather than assuming uncertified.
            if release == '2020':
                rating = str(row['greenmarkrating']).strip() if pd.notna(row['greenmarkrating']) else None
                score = GREEN_RATINGS.get(rating)
                add(base, 2020, 'GREEN_CERT_LEVEL', rating, 'rating', score,
                    'COMPARABLE' if score is not None else 'INCOMPLETE_DATA', source,
                    f'data/raw/Listing of Building Energy Performance Data 2020.csv#row={index + 2};column=greenmarkrating')

            # 3. Clean annual electricity EUI and derive a separately identified CO2 proxy.
            lab_share = pd.to_numeric(row.get('Percentage of GFA for Laboratory Function', 0), errors='coerce')
            for year in years:
                cell = row[str(year) if release == '2020' else f'{year} EUI (kWh/m²/yr)']
                value, status = clean_eui(cell, lab_share)
                raw = None if pd.isna(cell) else cell
                if release == 'LATEST':
                    column = latest.columns.get_loc(f'{year} EUI (kWh/m²/yr)') + 1
                    from openpyxl.utils import get_column_letter
                    location = f'data/raw/bca-bebr-data.xlsx#Dataset!{get_column_letter(column)}{index + 2}'
                else:
                    location = f'data/raw/Listing of Building Energy Performance Data 2020.csv#row={index + 2};column={year}'
                if base['measurement_boundary'] == 'COMBINED_COMPONENT':
                    value, status = None, 'COMBINED_METERING'
                elif base['measurement_boundary'] == 'UNRESOLVED' and value is not None:
                    status = 'BOUNDARY_MISMATCH'
                add(base, year, 'ENERGY_INTENSITY_EUI', raw, 'kWh/m2/yr', value, status, source, location)
                if value is not None:
                    factor = factors.loc[year]
                    add(base, year, 'CARBON_INTENSITY_SCOPE2', value, 'kWh/m2/yr',
                        value * factor.factor_kgco2_per_kwh,
                        status if status in {'SPECIAL_USE_ISOLATED', 'BOUNDARY_MISMATCH'} else 'UNIT_CONVERTED',
                        f'{source}_EMA_GEF_{factor.factor_kgco2_per_kwh}_{factor.status}', location)

    if seen_reviews != set(reviews):
        raise ValueError(f'Boundary review refers to missing source rows: {set(reviews) - seen_reviews}')

    # 4. Convert only the two curated SGX observations; do not infer their boundaries.
    sgx = pd.read_csv(RAW / 'sgx_report_values.csv')
    for index, row in enumerate(sgx.itertuples(index=False), start=2):
        if row.verification_status != 'VALUE_VERIFIED_BOUNDARY_RESTRICTED':
            raise ValueError(f'Unverified SGX input: {row.source_reference}')
        conversion = {'kWh/m2/yr': 1, 'GJ/m2/yr': 1000 / 3.6}[row.raw_unit]
        base = dict(tenant_id='PUBLIC', visibility='PUBLIC_BASELINE', entity_id=row.entity_id,
            postal_code=None, entity_name=row.entity_name, property_type=row.property_type,
            region=row.region, reporting_scope='PORTFOLIO', gross_floor_area_sqm=None,
            operational_boundary=row.operational_boundary, measurement_boundary='SOURCE_ASSET',
            parent_entity_id=None, boundary_note='Portfolio boundary differs from BCA electricity/GFA.')
        add(base, row.reporting_year, row.metric_code, row.raw_value, row.raw_unit,
            row.raw_value * conversion, 'BOUNDARY_MISMATCH', row.source_reference)
        records[-1].update(period_start=row.period_start, period_end=row.period_end)

    result = pd.DataFrame(records, columns=COLUMNS)
    result['standardised_value'] = result.standardised_value.round(6)
    result['gross_floor_area_sqm'] = pd.to_numeric(result.gross_floor_area_sqm).round(2)
    check_data(result, dictionary)
    return result


def check_data(frame, dictionary):
    """Small data checks, shared by the public output and the private sample."""
    if list(frame.columns) != COLUMNS:
        raise ValueError('Unexpected columns; see docs/DATA.md')
    required = [c for c in COLUMNS if c not in {'postal_code', 'gross_floor_area_sqm', 'raw_value', 'standardised_value', 'parent_entity_id', 'boundary_note', 'source_location'}]
    if frame[required].isna().any().any():
        raise ValueError('Missing required identifying/source metadata')
    validate_boundaries(frame)
    key = ['tenant_id', 'entity_id', 'reporting_year', 'metric_code', 'reporting_scope']
    if frame.duplicated(key).any():
        raise ValueError('Duplicate entity/year/metric record')
    for row in frame.itertuples(index=False):
        if row.metric_code not in dictionary.index:
            raise ValueError(f'Unknown metric: {row.metric_code}')
        metric = dictionary.loc[row.metric_code]
        if row.canonical_unit != metric.canonical_unit or row.reporting_scope not in metric.reporting_scopes.split(';'):
            raise ValueError(f'Wrong unit or scope: {row.entity_id}/{row.metric_code}')
        value = row.standardised_value
        if pd.notna(value) and not math.isfinite(value):
            raise ValueError('Non-finite cleaned value')
        if row.comparability_status in {'COMPARABLE', 'UNIT_CONVERTED'} and pd.isna(value):
            raise ValueError('Comparable record has no cleaned value')
        if row.comparability_status in {'INCOMPLETE_DATA', 'ANOMALY_FLAGGED', 'COMBINED_METERING'} and pd.notna(value):
            raise ValueError('Unavailable record must have an empty cleaned value')
        start, end = pd.Timestamp(row.period_start), pd.Timestamp(row.period_end)
        if start > end or end.year != row.reporting_year or end != start + pd.DateOffset(years=1) - pd.Timedelta(days=1):
            raise ValueError('Only complete annual periods are supported')
        if (row.visibility == 'PUBLIC_BASELINE') != (row.tenant_id == 'PUBLIC'):
            raise ValueError('Public and private tenant labels disagree')


def main():
    public = build_public_data()
    OUTPUT.parent.mkdir(exist_ok=True)
    public.to_csv(OUTPUT, index=False)
    audit = public[public.measurement_boundary.ne('SOURCE_ASSET')].copy()
    audit_columns = ['entity_id', 'entity_name', 'reporting_year', 'metric_code', 'measurement_boundary',
                     'parent_entity_id', 'raw_value', 'raw_unit', 'standardised_value', 'canonical_unit', 'gross_floor_area_sqm', 'comparability_status',
                     'boundary_note', 'source_location']
    audit.to_csv(OUTPUT.with_name('measurement_boundary_audit.csv'), columns=audit_columns, index=False)
    print(f'Saved {len(audit):,} boundary audit observations; unknown parents are left empty.')
    print(f'Saved {len(public):,} public records to {OUTPUT}')
    print('No analytics or database operations were run; test fixtures are checked by pytest.')


if __name__ == '__main__':
    main()
