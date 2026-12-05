import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

import App from './App'
import { authenticatedFetch } from './auth'

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal(),
  API_BASE_URL: '/api',
}))

vi.mock('./auth', () => ({
  authenticatedFetch: vi.fn(),
}))

const energy = {
  metric_code: 'ENERGY_INTENSITY_EUI',
  standardised_value: 182.5,
  canonical_unit: 'kWh/m2/yr',
  comparability_status: 'COMPARABLE',
  benchmark: { peer_median: 160, empirical_percentile: 20 },
  gap_analysis: {
    gap_type: 'PERFORMANCE_GAP',
    is_flagged: true,
    recommendation_signal: 'Reduce energy intensity to address the performance gap.',
  },
}

const missingWater = {
  metric_code: 'WATER_INTENSITY',
  standardised_value: null,
  canonical_unit: 'm3/m2/yr',
  comparability_status: 'INCOMPLETE_DATA',
  benchmark: null,
  gap_analysis: {
    gap_type: 'DISCLOSURE_GAP',
    is_flagged: true,
    recommendation_signal: 'Supply water consumption data.',
  },
}

const insufficientPeers = {
  metric_code: 'CARBON_INTENSITY_SCOPE2',
  standardised_value: 45,
  canonical_unit: 'kgCO2e/m2/yr',
  comparability_status: 'COMPARABLE',
  benchmark: null,
  gap_analysis: {
    gap_type: null,
    is_flagged: null,
    recommendation_signal: 'Insufficient peer sample; no performance assessment is available.',
  },
}

function mockAnalytics(metricsByYear) {
  authenticatedFetch.mockImplementation(async (url) => {
    if (url.includes('/entities')) {
      return {
        ok: true,
        json: async () => ({
          entities: [{
            entity_id: 'A001',
            entity_name: 'Alpha Tower',
            reporting_years: Object.keys(metricsByYear).map(Number),
            latest_reporting_year: Math.max(...Object.keys(metricsByYear).map(Number)),
          }],
        }),
      }
    }

    if (url.includes('/analysis')) {
      const year = new URL(url, 'http://localhost').searchParams.get('reporting_year')
      return {
        ok: true,
        json: async () => ({
          entity_id: 'A001',
          entity_name: 'Alpha Tower',
          reporting_year: Number(year),
          peer_cohort: { property_type: 'OFFICE', region: 'SG', sample_size_n: 6 },
          metrics: metricsByYear[year],
        }),
      }
    }

    throw new Error(`Unexpected URL: ${url}`)
  })
}

beforeEach(() => {
  vi.clearAllMocks()
})

it('puts usable metric values first, including zero, without dashboard benchmarking duplicates', async () => {
  const zero = {
    ...energy,
    metric_code: 'SCOPE_1_EMISSIONS',
    standardised_value: 0,
    canonical_unit: 'tCO2e',
    gap_analysis: { gap_type: 'NONE', is_flagged: false },
  }
  mockAnalytics({ 2025: [energy, zero, missingWater] })
  render(<App />)

  const table = await screen.findByRole('table', { name: 'Reported ESG metrics' })
  expect(within(table).getByText('182.5 kWh/m2/yr')).toBeVisible()
  expect(within(table).getByText('0 tCO2e')).toBeVisible()
  expect(within(table).getAllByRole('columnheader').map((cell) => cell.textContent))
    .toEqual(['ESG Metric', 'Value', 'Data Status'])
  expect(screen.getByText('2 of 3 metrics have usable values.')).toBeVisible()
  expect(screen.queryByRole('heading', { name: 'Peer Benchmarking Information' })).not.toBeInTheDocument()
  expect(screen.queryByText('Peer Median')).not.toBeInTheDocument()
  expect(screen.queryByText('Empirical Percentile')).not.toBeInTheDocument()
  expect(document.querySelector('.metric-grid')).not.toBeInTheDocument()
  expect(within(table).queryByText('WATER INTENSITY')).not.toBeInTheDocument()
})

it('folds missing values and disclosure gaps until the user opens them', async () => {
  mockAnalytics({ 2025: [energy, missingWater] })
  render(<App />)

  const valuesSummary = await screen.findByText('1 metric without usable data')
  const disclosureSummary = screen.getByText('1 disclosure gap')
  expect(valuesSummary.closest('details')).not.toHaveAttribute('open')
  expect(disclosureSummary.closest('details')).not.toHaveAttribute('open')
  expect(screen.getByRole('table', { name: 'Unavailable ESG metrics' })).not.toBeVisible()
  expect(screen.getByText('Supply water consumption data.')).not.toBeVisible()
  expect(screen.getByText(energy.gap_analysis.recommendation_signal)).toBeVisible()

  fireEvent.click(valuesSummary)
  expect(screen.getByRole('table', { name: 'Unavailable ESG metrics' })).toBeVisible()
  expect(screen.getByText('INCOMPLETE DATA')).toBeVisible()
  fireEvent.click(disclosureSummary)
  expect(screen.getByText('Supply water consumption data.')).toBeVisible()
})

it('keeps an unavailable benchmark distinct from a reported value and a performance gap', async () => {
  mockAnalytics({ 2025: [energy, missingWater, insufficientPeers] })
  render(<App />)

  const table = await screen.findByRole('table', { name: 'Reported ESG metrics' })
  expect(within(table).getByText('45 kgCO2e/m2/yr')).toBeVisible()
  expect(screen.getByText(energy.gap_analysis.recommendation_signal)).toBeVisible()
  const assessmentSummary = screen.getByText('1 metric without a performance assessment')
  expect(assessmentSummary.closest('details')).not.toHaveAttribute('open')
  fireEvent.click(assessmentSummary)
  expect(screen.getByText(insufficientPeers.gap_analysis.recommendation_signal)).toBeVisible()
  expect(screen.queryByText(/No performance gaps flagged/)).not.toBeInTheDocument()
})

it('does not imply good performance when all metrics are missing or unassessed', async () => {
  mockAnalytics({ 2025: [missingWater, { ...insufficientPeers, standardised_value: null }] })
  render(<App />)

  expect(await screen.findByText('No usable metric values are available for this property and year.')).toBeVisible()
  expect(screen.getByText('No performance assessment is available for this selection.')).toBeVisible()
  expect(screen.queryByRole('table', { name: 'Reported ESG metrics' })).not.toBeInTheDocument()
  expect(screen.queryByText(/No performance gaps flagged/)).not.toBeInTheDocument()
})

it('loads the selected year and closes the previous selection’s disclosures', async () => {
  mockAnalytics({ 2025: [energy, missingWater], 2024: [{ ...energy, standardised_value: 150 }, missingWater] })
  render(<App />)

  const summary = await screen.findByText('1 metric without usable data')
  fireEvent.click(summary)
  expect(summary.closest('details')).toHaveAttribute('open')
  fireEvent.change(screen.getByLabelText('Reporting Year'), { target: { value: '2024' } })

  expect(await screen.findByText('150 kWh/m2/yr')).toBeVisible()
  expect(screen.getByText('1 metric without usable data').closest('details')).not.toHaveAttribute('open')
  expect(screen.queryByText('182.5 kWh/m2/yr')).not.toBeInTheDocument()
})

it('explains combined readings and unknown parentage instead of implying a disclosure failure', async () => {
  const combined = {
    ...energy,
    standardised_value: null,
    comparability_status: 'COMBINED_METERING',
    benchmark: null,
    gap_analysis: { gap_type: null, is_flagged: null, recommendation_signal: 'Shared metering; the parent reporting unit is not identified in the source.' },
    data_quality: { reason: 'COMBINED_COMPONENT', measurement_boundary: 'COMBINED_COMPONENT', raw_value: 'Combined', raw_unit: 'kWh/m2/yr', parent_entity_id: null, source_location: 'data/raw/bca-bebr-data.xlsx#Dataset!K888', explanation: 'Shared metering; no independent EUI.' },
  }
  authenticatedFetch.mockImplementation(async (url) => ({ ok: true, json: async () => url.includes('/entities')
    ? { entities: [{ entity_id: 'MO', entity_name: 'Mandarin Oriental, Singapore', reporting_years: [2025], latest_reporting_year: 2025, data_availability: 'NO_COMPARABLE_VALUES' }] }
    : { entity_id: 'MO', reporting_year: 2025, metrics: [combined], measurement_boundary: { type: 'COMBINED_COMPONENT', parent_entity_id: null, note: 'No independent EUI is reported.', source_location: combined.data_quality.source_location } },
  }))
  render(<App />)
  expect(await screen.findByText('Combined reporting — no independent reading')).toBeVisible()
  expect(screen.getByText(/Parent reporting unit: Not identified in the source/)).toBeVisible()
  expect(screen.queryByText('1 disclosure gap')).not.toBeInTheDocument()
  expect(screen.getByLabelText('Select Property')).toHaveValue('Mandarin Oriental, Singapore (MO) — no comparable data')
  fireEvent.click(screen.getByText('1 metric without usable data'))
  expect(screen.getByText('Combined — no separate reading')).toBeVisible()
  fireEvent.click(screen.getByText('Source and data notes'))
  expect(screen.getByText('Source value: Combined kWh/m2/yr')).toBeVisible()
})

it('retains an unresolved numeric source value while keeping it out of performance assessment', async () => {
  const unresolved = {
    ...energy, standardised_value: null, comparability_status: 'BOUNDARY_MISMATCH', benchmark: null,
    gap_analysis: { gap_type: null, is_flagged: null, recommendation_signal: 'Verify measurement boundary.' },
    data_quality: { reason: 'BOUNDARY_UNRESOLVED', reported_value: 312.040104, reported_unit: 'kWh/m2/yr', raw_value: '312.040104', raw_unit: 'kWh/m2/yr', source_location: 'data/raw/bca-bebr-data.xlsx#Dataset!K692' },
  }
  authenticatedFetch.mockImplementation(async (url) => ({ ok: true, json: async () => url.includes('/entities')
    ? { entities: [{ entity_id: 'MS', entity_name: 'Marina Square', reporting_years: [2025], latest_reporting_year: 2025 }] }
    : { entity_id: 'MS', reporting_year: 2025, metrics: [unresolved], measurement_boundary: { type: 'UNRESOLVED', note: 'Source coverage conflicts with the property name.', source_location: unresolved.data_quality.source_location } },
  }))
  render(<App />)
  expect(await screen.findByText('Measurement boundary needs verification')).toBeVisible()
  fireEvent.click(screen.getByText('1 metric without usable data'))
  expect(screen.getByText('312.04 kWh/m2/yr (not benchmarkable)')).toBeVisible()
  expect(screen.queryByText(/No performance gaps flagged/)).not.toBeInTheDocument()
})
