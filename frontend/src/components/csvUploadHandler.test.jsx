import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'
import App from '../App'
import CsvUpload from './CsvUpload'
import { authenticatedFetch } from '../auth'
import { importCsv } from './csvUploadHandler'
import { readPublishedAnalysis } from './analysisReader'
import { webcrypto } from 'node:crypto'

vi.mock('../auth', () => ({ authenticatedFetch: vi.fn() }))
const mappedSize = vi.hoisted(() => ({ value: null }))
vi.mock('./csvColumnMapper', async (importOriginal) => {
  const actual = await importOriginal()
  return { ...actual, makeMappedFile: (...args) => {
    const mapped = actual.makeMappedFile(...args)
    if (mappedSize.value) Object.defineProperty(mapped, 'size', { value: mappedSize.value })
    return mapped
  } }
})

const job = { job_id: 'upload1', filename: 'new.csv', status: 'QUEUED', stage: 'QUEUED' }
const summary = { inserted: 2, updated: 0, duplicates: 0, targets: [
  { entity_id: 'NEW', entity_name: 'New Tower', reporting_year: 2026, reporting_scope: 'asset' },
] }
const report = { entity_id: 'NEW', reporting_year: 2026, metrics: [] }
const json = (body, status=200) => ({ ok: true, status, json: async () => body })
const file = () => new File(['entity_id,reporting_year\nNEW,2026'], 'new.csv', { type: 'text/csv' })

beforeEach(() => { vi.clearAllMocks(); sessionStorage.clear(); mappedSize.value = null })

it('submits a file without choosing a property and reuses the upload key after network failure', async () => {
  const submit = vi.fn().mockRejectedValueOnce(new Error('Network error')).mockResolvedValueOnce(json(job,202))
  const apiFetch = vi.fn((url, options) => url.endsWith('/config') ? Promise.resolve(json({mode:'multipart'})) : submit(url, options))
  const attempt = {}
  await expect(importCsv(file(), { apiFetch, baseUrl: '/api', attempt })).rejects.toThrow('Network error')
  expect(await importCsv(file(), { apiFetch, baseUrl: '/api', attempt })).toEqual(job)
  expect(submit.mock.calls[0][0]).toBe('/api/imports')
  expect(submit.mock.calls[0][1].body.get('file').name).toBe('new.csv')
  expect(submit.mock.calls[0][1].headers['Idempotency-Key']).toBe(submit.mock.calls[1][1].headers['Idempotency-Key'])
})

it('shows immediate upload errors without reporting processing success', async () => {
  const apiFetch = vi.fn().mockResolvedValue({ ok: false, status: 503, text: async () => JSON.stringify({ detail: 'Upload service is unavailable' }) })
  await expect(importCsv(file(), { apiFetch })).rejects.toThrow('Upload service is unavailable')
})

it('uploads independently of the catalogue with no second analysis action', async () => {
  const importHandler = vi.fn().mockResolvedValue(job)
  const onImportSuccess = vi.fn()
  render(<CsvUpload importHandler={importHandler} onImportSuccess={onImportSuccess} />)
  fireEvent.change(screen.getByLabelText('Choose a CSV file'), { target: { files: [file()] } })
  fireEvent.click(screen.getByRole('button', { name: 'Upload data' }))
  expect(await screen.findByText('Upload received. Your results will update automatically.')).toBeVisible()
  expect(onImportSuccess).toHaveBeenCalledWith(job)
  expect(screen.queryByRole('button', { name: 'Run analysis' })).toBeNull()
})

const sized = (size) => Object.defineProperty(file(), 'size', { value: size })

it('accepts CSV files up to 100 MiB and refuses larger ones before upload', () => {
  render(<CsvUpload importHandler={vi.fn()} />)
  const input = screen.getByLabelText('Choose a CSV file')
  fireEvent.change(input, { target: { files: [sized(100 * 1024 * 1024)] } })
  expect(screen.getByText('new.csv')).toBeVisible()
  fireEvent.change(input, { target: { files: [sized(100 * 1024 * 1024 + 1)] } })
  expect(screen.getByText('Choose a non-empty CSV file up to 100 MB.')).toBeVisible()
  expect(screen.queryByText('new.csv')).toBeNull()
})

it('refuses a mapped CSV that grows past the upload limit', async () => {
  const importHandler = vi.fn()
  mappedSize.value = 100 * 1024 * 1024 + 1
  const complete = new File(['entity_id,reporting_scope,reporting_year,metric_code,standardised_value,canonical_unit,comparability_status,property_type,region\n'
    + 'NEW,asset,2026,ENERGY_INTENSITY_EUI,100,kWh/m2/yr,COMPARABLE,office,central'], 'new.csv', { type: 'text/csv' })
  render(<CsvUpload importHandler={importHandler} />)
  fireEvent.change(screen.getByLabelText('Choose a CSV file'), { target: { files: [complete] } })
  fireEvent.click(screen.getByRole('button', { name: 'Map CSV columns' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Use mapped CSV' }))
  expect(await screen.findByText(/mapped CSV is larger than 100 MB/)).toBeVisible()
  expect(importHandler).not.toHaveBeenCalled()
})

it('keeps the selected file while upload acceptance is pending', async () => {
  let finish
  const importHandler = vi.fn(() => new Promise((resolve) => { finish = resolve }))
  render(<CsvUpload importHandler={importHandler} />)
  fireEvent.change(screen.getByLabelText('Choose a CSV file'), { target: { files: [file()] } })
  fireEvent.click(screen.getByRole('button', { name: 'Upload data' }))
  expect(screen.getByText('new.csv')).toBeVisible()
  expect(screen.getByRole('button', { name: 'Uploading…' })).toBeDisabled()
  await act(async () => finish(job))
  await screen.findByText('Upload received. Your results will update automatically.')
})

it('returns immediately to Dashboard and refreshes only when the worker publishes results', async () => {
  let accepted=false, ready=false, finishStatus
  authenticatedFetch.mockImplementation(async (url, options = {}) => {
    if (url.endsWith('/imports/config')) return json({mode:'multipart'})
    if (url.includes('/entities')) return json({ entities: ready ? [{ entity_id: 'NEW', entity_name: 'New Tower', reporting_years: [2026], latest_reporting_year: 2026, scope: 'asset' }] : [] })
    if (url.endsWith('/imports') && options.method==='POST') { accepted=true; return json(job,202) }
    if (url.endsWith('/imports')) return accepted ? new Promise((resolve) => { finishStatus=resolve }) : json({jobs:[]})
    if (url.includes('/analysis/NEW')) return json(report)
    throw new Error(`Unexpected request ${url}`)
  })
  render(<App />)
  await screen.findByText(/No properties/)
  fireEvent.click(screen.getByRole('button', { name: 'Upload Data' }))
  fireEvent.change(screen.getByLabelText('Choose a CSV file'), { target: { files: [file()] } })
  fireEvent.click(screen.getByRole('button', { name: 'Upload data' }))
  expect(await screen.findByText('Updating your data…')).toBeVisible()
  expect(screen.getByRole('heading', { name: 'Property ESG Dashboard' })).toBeVisible()
  await waitFor(() => expect(finishStatus).toBeTypeOf('function'))
  ready=true
  await act(async () => finishStatus(json({jobs:[{...job,status:'SUCCEEDED',summary}]})))
  expect(await screen.findByRole('heading', { name: 'ESG Metrics Overview' })).toBeVisible()
  expect(screen.getByLabelText(/select property/i)).toHaveValue('New Tower (NEW)')
  expect(screen.queryByText('Updating your data…')).toBeNull()
  expect(authenticatedFetch.mock.calls.some(([url]) => url.includes('/analysis-jobs'))).toBe(false)
})

it('uploads to versioned S3 without forwarding auth and retries confirmation without reuploading', async () => {
  const selected = file()
  selected.arrayBuffer = async () => new TextEncoder().encode('csv').buffer
  const original = globalThis.crypto
  vi.stubGlobal('crypto', webcrypto)
  try {
    let confirmed = false
    const apiFetch = vi.fn(async (url) => {
      if (url.endsWith('/config')) return json({mode:'s3'})
      if (url.endsWith('/uploads')) return json({key:'tenants/A/uploads/file.csv',upload_url:'https://objects.example/signed'})
      if (!confirmed) { confirmed=true; throw new Error('confirmation response lost') }
      return json(job,202)
    })
    const objectFetch = vi.fn().mockResolvedValue({ok:true,headers:new Headers({'x-amz-version-id':'v1'})})
    const attempt = {}
    await expect(importCsv(selected,{apiFetch,objectFetch,attempt})).rejects.toThrow('response lost')
    expect(await importCsv(selected,{apiFetch,objectFetch,attempt})).toEqual(job)
    expect(objectFetch).toHaveBeenCalledTimes(1)
    expect(objectFetch.mock.calls[0][1].headers).toEqual({'Content-Type':'text/csv'})
    const confirmations = apiFetch.mock.calls.filter(([url]) => url.endsWith('/imports/s3'))
    expect(JSON.parse(confirmations[0][1].body)).toMatchObject({version_id:'v1',filename:'new.csv',size:selected.size})
    expect(JSON.parse(confirmations[0][1].body).sha256).toMatch(/^[0-9a-f]{64}$/)
    expect(confirmations[0][1].headers['Idempotency-Key']).toBe(confirmations[1][1].headers['Idempotency-Key'])
  } finally {
    vi.stubGlobal('crypto', original)
  }
})

it('restores the updating indicator after a reload and exposes asynchronous validation failures', async () => {
  sessionStorage.setItem('spip.pendingUpload',job.job_id)
  authenticatedFetch.mockImplementation(async (url) => url.includes('/entities') ? json({entities:[]}) : json({jobs:[job]}))
  const {unmount}=render(<App />)
  expect(await screen.findByText('Updating your data…')).toBeVisible()
  unmount()
  authenticatedFetch.mockImplementation(async (url) => url.includes('/entities') ? json({entities:[]}) : json({jobs:[{...job,status:'FAILED',error:'Row 2: unsupported unit'}]}))
  render(<App />)
  expect(await screen.findByText('Row 2: unsupported unit')).toBeVisible()
  expect(screen.queryByText('Updating your data…')).toBeNull()
})

it('waits for published statistics rather than displaying an empty 202 report', async () => {
  const apiFetch=vi.fn().mockResolvedValueOnce(json({status:'UPDATING'},202)).mockResolvedValueOnce(json(report))
  const response=await readPublishedAnalysis('/analysis/NEW',{apiFetch})
  expect(await response.json()).toEqual(report)
  expect(apiFetch).toHaveBeenCalledTimes(2)
})

const tower = (years, latest) => ({ entity_id: 'A', entity_name: 'Tower A', reporting_years: years, latest_reporting_year: latest, scope: 'asset' })

it('loads properties once when the tenant only has earlier finished uploads', async () => {
  authenticatedFetch.mockImplementation(async (url) => {
    if (url.includes('/entities')) return json({ entities: [tower([2025], 2025)] })
    if (url.endsWith('/imports')) return json({ jobs: [{ ...job, status: 'SUCCEEDED', summary }] })
    if (url.includes('/analysis/A')) return json({ ...report, entity_id: 'A' })
    throw new Error(`Unexpected request ${url}`)
  })
  render(<App />)
  await waitFor(() => expect(authenticatedFetch.mock.calls.filter(([url]) => url.endsWith('/imports')).length).toBe(1))
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)) })
  expect(authenticatedFetch.mock.calls.filter(([url]) => url.includes('/entities'))).toHaveLength(1)
})

it('requests an available year when a refreshed property no longer has the selected one', async () => {
  sessionStorage.setItem('spip.pendingUpload', job.job_id)
  let entityCalls = 0, releaseImports
  authenticatedFetch.mockImplementation(async (url) => {
    if (url.includes('/entities')) return json({ entities: [++entityCalls === 1 ? tower([2024, 2025], 2025) : tower([2023], 2023)] })
    if (url.endsWith('/imports')) return new Promise((resolve) => { releaseImports = resolve })
    if (url.includes('/analysis/A')) return json({ ...report, entity_id: 'A' })
    throw new Error(`Unexpected request ${url}`)
  })
  render(<App />)
  await waitFor(() => expect(authenticatedFetch.mock.calls.some(([url]) => url.includes('reporting_year=2025'))).toBe(true))
  // The own upload finishes without targets, so only the refreshed list can change the year.
  await act(async () => releaseImports(json({ jobs: [{ ...job, status: 'SUCCEEDED', summary: { inserted: 0, targets: [] } }] })))
  await waitFor(() => expect(authenticatedFetch.mock.calls.some(([url]) => url.includes('reporting_year=2023'))).toBe(true))
})
