import Papa from 'papaparse'

export const SPIP_REQUIRED_FIELDS = [
  'entity_id',
  'reporting_scope',
  'reporting_year',
  'metric_code',
  'standardised_value',
  'canonical_unit',
  'comparability_status',
  'property_type',
  'region',
]

export const SPIP_OPTIONAL_FIELDS = [
  'entity_name', 'postal_code', 'source_reference', 'raw_value', 'raw_unit', 'gross_floor_area_sqm',
  'operational_boundary', 'measurement_boundary', 'parent_entity_id', 'boundary_note', 'source_location',
]
export const SPIP_MAPPING_FIELDS = [...SPIP_REQUIRED_FIELDS, ...SPIP_OPTIONAL_FIELDS]

export function normalizeHeader(value) {
  return String(value ?? '').trim().replace(/\s+/g, '_').toLowerCase()
}

export function parseCsvText(csvText) {
  const result = Papa.parse(csvText, {
    header: true,
    skipEmptyLines: true,
    transformHeader: (header) => String(header ?? '').trim(),
  })

  const rows = Array.isArray(result.data)
    ? result.data.filter((row) => row && Object.values(row).some((value) => String(value ?? '').trim() !== ''))
    : []

  return {
    headers: Array.isArray(result.meta?.fields) ? result.meta.fields.map((field) => String(field).trim()) : [],
    rows,
    parseErrors: Array.isArray(result.errors) ? result.errors : [],
  }
}

function coerceString(value) {
  return String(value ?? '').trim()
}

export function buildDefaultColumnMap(headers, { entityId = '', reportingYear = '', selectedEntity = null, scope = 'ASSET' } = {}) {
  const aliases = {
    entity_id: ['property_id', 'asset_id'], entity_name: ['property_name', 'name'],
    reporting_year: ['year', 'reporting_period'], reporting_scope: ['scope'],
    metric_code: ['metric'], standardised_value: ['value'], canonical_unit: ['unit'],
    comparability_status: ['status'], property_type: ['asset_type'], region: ['geo_region'],
    postal_code: ['postcode'], source_reference: ['source'],
  }
  const defaults = { entity_id: entityId, reporting_year: reportingYear, reporting_scope: scope,
    property_type: selectedEntity?.property_type || '', region: selectedEntity?.region || '' }
  return Object.fromEntries(SPIP_MAPPING_FIELDS.map((field) => {
    const candidates = [field, ...(aliases[field] || [])]
    const header = candidates.map((candidate) => headers.find((h) => normalizeHeader(h) === candidate)).find(Boolean)
    return [field, header ? { type: 'source', header } : { type: 'fixed', value: defaults[field] || '' }]
  }))
}

export function generateStandardisedCsv(rows, mapping) {
  if (!Array.isArray(rows) || !rows.length) throw new Error('The selected CSV does not contain any data rows.')
  const prepared = rows.map((row, index) => {
    const resolved = Object.fromEntries(SPIP_MAPPING_FIELDS.map((field) => {
      const config = mapping[field]
      return [field, coerceString(config?.type === 'source' ? row[config.header] : config?.value)]
    }))
    for (const field of ['entity_id', 'reporting_year', 'reporting_scope', 'metric_code', 'comparability_status']) {
      if (!resolved[field]) throw new Error(`Row ${index + 2}: ${field} is required.`)
    }
    return resolved
  })
  // The backend owns metric, status, unit and value validation. Mapping only
  // assigns columns; it never forces rows to match a previously selected asset.
  const csvText = Papa.unparse(prepared, { columns: SPIP_MAPPING_FIELDS, quotes: true, newline: '\n' })
  return { csvText, rows: prepared, previewRows: prepared.slice(0, 5) }
}

export function makeMappedFile(csvText, originalFileName) {
  const basename = String(originalFileName || 'mapped-upload.csv').replace(/\.csv$/i, '')
  return new File([csvText], `${basename}-mapped.csv`, { type: 'text/csv' })
}
