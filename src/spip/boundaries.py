"""Measurement boundaries and provenance shared by import, storage and analysis.

A source reporting unit is not automatically a separately metered building.
Unknown component-to-development relationships stay unknown; no name/address
heuristic is allowed to invent a parent or allocate an aggregate EUI.
"""
from __future__ import annotations

import math

import pandas as pd

BOUNDARY_COLUMNS = (
    'raw_value', 'raw_unit', 'operational_boundary', 'measurement_boundary',
    'parent_entity_id', 'boundary_note', 'source_location',
)
BOUNDARY_TYPES = {'SOURCE_ASSET', 'AGGREGATED_DEVELOPMENT', 'COMBINED_COMPONENT', 'UNRESOLVED'}
BENCHMARKABLE_BOUNDARIES = {'SOURCE_ASSET', 'AGGREGATED_DEVELOPMENT'}
COMPARABLE_STATUSES = {'COMPARABLE', 'UNIT_CONVERTED'}


def text(value):
    if value is None or pd.isna(value):
        return None
    value = str(value).strip()
    return value or None


def boundary_type(row):
    value = text(row.get('measurement_boundary'))
    if value:
        return value.upper()
    if text(row.get('comparability_status')) == 'COMBINED_METERING':
        return 'COMBINED_COMPONENT'
    return 'SOURCE_ASSET'


def boundary_kinds(frame):
    declared = frame.get('measurement_boundary', pd.Series(None, index=frame.index, dtype=object))
    declared = declared.astype('string').str.strip().str.upper().replace('', pd.NA)
    fallback = pd.Series('SOURCE_ASSET', index=frame.index)
    fallback.loc[frame['comparability_status'].eq('COMBINED_METERING')] = 'COMBINED_COMPONENT'
    return declared.fillna(fallback)


def is_benchmarkable(frame):
    values = pd.to_numeric(frame['standardised_value'], errors='coerce')
    kinds = boundary_kinds(frame)
    return (frame['comparability_status'].isin(COMPARABLE_STATUSES)
            & values.map(lambda v: pd.notna(v) and math.isfinite(v))
            & kinds.isin(BENCHMARKABLE_BOUNDARIES))


def quality_for(row):
    kind = boundary_type(row)
    status = text(row.get('comparability_status'))
    parent = text(row.get('parent_entity_id'))
    note = text(row.get('boundary_note'))
    if kind == 'COMBINED_COMPONENT' or status == 'COMBINED_METERING':
        reason = 'COMBINED_COMPONENT'
        message = 'Shared electricity metering and/or chiller plant; no separate EUI is reported for this property.'
        message += f' Reported under {parent}.' if parent else ' The source does not identify the parent reporting unit.'
    elif kind == 'UNRESOLVED':
        reason = 'BOUNDARY_UNRESOLVED'
        message = 'A source value exists but its measurement boundary is unresolved; excluded from benchmarking.'
    elif status == 'BOUNDARY_MISMATCH':
        reason = 'BOUNDARY_MISMATCH'
        message = 'The measurement boundary is incompatible with this benchmark.'
    elif status in {'ANOMALY_FLAGGED', 'SPECIAL_USE_ISOLATED'}:
        reason = status
        message = 'Excluded by data-quality or special-use rules; no performance conclusion is made.'
    elif status == 'INCOMPLETE_DATA' or status is None:
        reason = 'NOT_DISCLOSED'
        message = 'No usable observation was supplied for this metric and reporting year.'
    else:
        reason = 'SOURCE_REPORTED'
        message = ('Reported for an aggregated development, not an individual component.'
                   if kind == 'AGGREGATED_DEVELOPMENT' else 'Reported for the source-defined asset boundary.')
    value = pd.to_numeric(row.get('standardised_value'), errors='coerce')
    reported = float(value) if pd.notna(value) and math.isfinite(value) else None
    return {
        'reason': reason, 'explanation': message, 'measurement_boundary': kind,
        'parent_entity_id': parent, 'boundary_note': note,
        'source_reference': text(row.get('source_reference')),
        'source_location': text(row.get('source_location')),
        'raw_value': text(row.get('raw_value')), 'raw_unit': text(row.get('raw_unit')),
        'reported_value': reported, 'reported_unit': text(row.get('canonical_unit')),
    }


def validate_boundaries(frame):
    """Reject contradictory metadata and ungrounded graph links before storage."""
    for row in frame.to_dict('records'):
        kind = boundary_type(row)
        if kind not in BOUNDARY_TYPES:
            raise ValueError(f'unknown measurement_boundary {kind!r}')
        parent = text(row.get('parent_entity_id'))
        if kind == 'AGGREGATED_DEVELOPMENT' and parent:
            raise ValueError('aggregated reporting units must be roots, not children of another group')
        if kind == 'COMBINED_COMPONENT' and pd.notna(row.get('standardised_value')):
            raise ValueError('a combined component cannot carry an aggregate value as its independent observation')
        if str(row.get('property_type', '')).upper() == 'COMBINED' and kind == 'SOURCE_ASSET':
            raise ValueError('COMBINED source assets require an explicit non-independent measurement boundary')
        if parent == str(row['entity_id']):
            raise ValueError('parent_entity_id cannot refer to the property itself')
        if parent and not text(row.get('boundary_note')):
            raise ValueError('parent_entity_id requires boundary_note documenting its evidence')
        if kind not in BENCHMARKABLE_BOUNDARIES and row.get('comparability_status') in COMPARABLE_STATUSES:
            raise ValueError(f'{kind} cannot be marked comparable')
