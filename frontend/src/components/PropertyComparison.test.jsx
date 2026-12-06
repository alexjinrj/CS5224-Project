import { render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import PropertyComparison from './PropertyComparison'
import { authenticatedFetch } from '../auth'

vi.mock('../auth', () => ({ authenticatedFetch: vi.fn() }))

it('does not chart or rank a development value against an ordinary source asset', async () => {
  const entities = ['DEV', 'BUILDING'].map((entity_id) => ({ entity_id, entity_name: entity_id, reporting_years: [2025], latest_reporting_year: 2025 }))
  authenticatedFetch.mockImplementation(async (url) => {
    const id = url.includes('/DEV?') ? 'DEV' : 'BUILDING'
    const kind = id === 'DEV' ? 'AGGREGATED_DEVELOPMENT' : 'SOURCE_ASSET'
    return { ok: true, json: async () => ({ entity_id: id, entity_name: id, reporting_year: 2025,
      measurement_boundary: { type: kind, note: 'Source-defined reporting unit.' },
      metrics: [{ metric_code: 'ENERGY_INTENSITY_EUI', standardised_value: 100, canonical_unit: 'kWh/m2/yr', performance_direction: 'LOWER_IS_BETTER', comparability_status: 'COMPARABLE', data_quality: { measurement_boundary: kind, reason: 'SOURCE_REPORTED' } }],
    }) }
  })
  render(<PropertyComparison entities={entities} entitiesLoading={false} />)
  expect(await screen.findByText(/different measurement boundaries/)).toBeVisible()
  expect(screen.getByText('Aggregated development — not an individual building')).toBeVisible()
  expect(document.querySelector('.recharts-wrapper')).toBeNull()
})

it('stops retrying when the two reports keep coming from different data versions', async () => {
  const entities = ['A', 'B'].map((entity_id) => ({ entity_id, entity_name: entity_id, reporting_years: [2025], latest_reporting_year: 2025 }))
  authenticatedFetch.mockReset()
  authenticatedFetch.mockImplementation(async (url) => {
    const id = url.includes('/A?') ? 'A' : 'B'
    return { ok: true, status: 200, json: async () => ({ entity_id: id, entity_name: id, reporting_year: 2025,
      data_revision: id === 'A' ? 1 : 2, statistics_version: 'v', metrics: [] }) }
  })
  render(<PropertyComparison entities={entities} entitiesLoading={false} />)
  expect(await screen.findByText(/data changed while comparing/i, {}, { timeout: 5000 })).toBeVisible()
  const calls = authenticatedFetch.mock.calls.length
  await new Promise((resolve) => setTimeout(resolve, 600))
  expect(authenticatedFetch.mock.calls.length).toBe(calls)  // no further requests
  expect(calls).toBeLessThanOrEqual(10)
}, 10000)
