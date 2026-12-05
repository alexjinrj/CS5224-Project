import { describe, expect, it } from 'vitest'
import { buildDefaultColumnMap, generateStandardisedCsv, parseCsvText } from './csvColumnMapper'

describe('CSV column mapping', () => {
  it('uses file property IDs and years, preserving names, leading zeroes and provenance', () => {
    const source = 'Property ID,Year,Metric,Value,Unit,Status,Property Name,Postcode,Source\n0007,2026,ENERGY_INTENSITY_EUI,0.2,MWh/m2/yr,COMPARABLE,"New, Tower",001234,Report 2026\nNEW,2027,WATER_INTENSITY,,,INCOMPLETE_DATA,Other Tower,000001,Report 2027'
    const { headers, rows } = parseCsvText(source)
    const mapping = buildDefaultColumnMap(headers, { entityId: 'OLD', reportingYear: '2025' })
    const result = generateStandardisedCsv(rows, mapping)
    expect(result.rows[0]).toMatchObject({ entity_id: '0007', reporting_year: '2026', entity_name: 'New, Tower', postal_code: '001234', source_reference: 'Report 2026', standardised_value: '0.2', canonical_unit: 'MWh/m2/yr' })
    expect(result.rows[1]).toMatchObject({ entity_id: 'NEW', reporting_year: '2027', standardised_value: '', comparability_status: 'INCOMPLETE_DATA' })
    expect(parseCsvText(result.csvText).rows).toEqual(result.rows)
  })

  it('supports fixed values for CSVs without identifiers and reports missing identity fields', () => {
    const { headers, rows } = parseCsvText('metric,value,unit,status\nENERGY_INTENSITY_EUI,0,kWh/m2/yr,COMPARABLE')
    const mapping = buildDefaultColumnMap(headers)
    expect(() => generateStandardisedCsv(rows, mapping)).toThrow(/entity_id/)
    mapping.entity_id = { type: 'fixed', value: 'NEW' }
    mapping.reporting_year = { type: 'fixed', value: '2026' }
    expect(generateStandardisedCsv(rows, mapping).rows[0]).toMatchObject({ entity_id: 'NEW', reporting_year: '2026', standardised_value: '0' })
  })
})
