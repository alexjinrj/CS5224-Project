import PropertyComparison from './components/PropertyComparison'
import CsvUpload from './components/CsvUpload'
import EntitySelector from './components/EntitySelector'
import { MeasurementBoundary, MetricEvidence } from './components/MeasurementBoundary'
import {
  getDefaultReportingYear,
  getReportingYears
} from './components/entityUtils'
import { useState, useEffect, useRef, useCallback } from 'react'
import './App.css'

import { API_BASE_URL, classifyApiError } from './api'
import { authenticatedFetch } from './auth'
import { readPublishedAnalysis } from './components/analysisReader'

function hasReportedValue(metric) {
  const value = metric.standardised_value
  return (typeof value === 'number' || (typeof value === 'string' && value.trim() !== '')) &&
    Number.isFinite(Number(value))
}

function hasUsableValue(metric) {
  return hasReportedValue(metric) &&
    ['COMPARABLE', 'UNIT_CONVERTED'].includes(metric.comparability_status)
}

function MetricsTable({ metrics, caption }) {
  return (
    <div className="table-wrapper">
      <table className="comparison-table">
        <caption className="visually-hidden">{caption}</caption>
        <thead>
          <tr>
            <th scope="col">ESG Metric</th>
            <th scope="col">Value</th>
            <th scope="col">Data Status</th>
          </tr>
        </thead>
        <tbody>
          {metrics.map((metric) => (
            <tr key={metric.metric_code}>
              <th scope="row">{metric.metric_code.replaceAll('_', ' ')}</th>
              <td>
                {hasReportedValue(metric)
                  ? `${Number(metric.standardised_value).toLocaleString(undefined, {
                    maximumFractionDigits: 2,
                  })} ${metric.canonical_unit ?? ''}`.trim()
                  : metric.data_quality?.reported_value != null
                    ? `${Number(metric.data_quality.reported_value).toLocaleString(undefined, { maximumFractionDigits: 2 })} ${metric.data_quality.reported_unit || ''} (not benchmarkable)`
                    : metric.comparability_status === 'COMBINED_METERING'
                      ? 'Combined — no separate reading'
                      : 'Not reported'}
              </td>
              <td>{metric.comparability_status?.replaceAll('_', ' ') || 'Status unavailable'}<MetricEvidence metric={metric} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function GapList({ metrics }) {
  return (
    <ul>
      {metrics.map((metric) => (
        <li key={metric.metric_code}>
          <strong>{metric.metric_code.replaceAll('_', ' ')}</strong>
          <p>
            {metric.gap_analysis?.recommendation_signal ||
              (metric.gap_analysis?.is_flagged === null
                ? 'Insufficient peer sample; no performance assessment is available.'
                : 'No gap assessment is available.')}
          </p>
        </li>
      ))}
    </ul>
  )
}

function App() {
  // Remember which page the user selected
  const [currentPage, setCurrentPage] = useState('dashboard')


  const [entities, setEntities] = useState([])
  const [entitiesLoading, setEntitiesLoading] = useState(true)
  const [entitiesError, setEntitiesError] = useState(null)
  const [selectedEntity, setSelectedEntity] = useState('')
  const [selectedYear, setSelectedYear] = useState('')
  const loadEntitiesRef = useRef(null)
  const [uploads, setUploads] = useState([])
  const [uploadRefresh, setUploadRefresh] = useState(0)
  const [uploadStatusError, setUploadStatusError] = useState(false)
  const previousUploads = useRef(new Map())
  const uploadsSeen = useRef(false)
  const pendingUpload = useRef(sessionStorage.getItem('spip.pendingUpload') || '')

  const loadEntities = useCallback(async () => {
    loadEntitiesRef.current?.abort()
    const controller = new AbortController()
    loadEntitiesRef.current = controller

    try {
      setEntitiesLoading(true)
      setEntitiesError(null)

      const response = await authenticatedFetch(`${API_BASE_URL}/entities?scope=asset`, {
        signal: controller.signal
      })

      if (!response.ok) {
        throw new Error(`Entities API returned HTTP ${response.status}`)
      }

      const data = await response.json()
      if (
        !Array.isArray(data?.entities) ||
        data.entities.some(
          (entity) =>
            !entity ||
            typeof entity.entity_id !== 'string' ||
            entity.entity_id.trim() === ''
        )
      ) {
        throw new Error('Entities API returned an invalid entity list')
      }

      if (!controller.signal.aborted) {
        setEntities(data.entities)
        setSelectedEntity((current) => data.entities.some((entity) => entity.entity_id === current) ? current : (data.entities[0]?.entity_id ?? ''))
        setSelectedYear((current) => current || getDefaultReportingYear(data.entities[0]))
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        const { type, message } = classifyApiError(error, 'Unable to retrieve properties.')
        setEntitiesError({ type, message })
      }
    } finally {
      if (!controller.signal.aborted) {
        setEntitiesLoading(false)
      }
    }
  }, [])

  useEffect(() => {
    // This initial fetch intentionally starts from the effect lifecycle; the request is
    // aborted on cleanup and all state updates are isolated behind the async loader.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    loadEntities()

    return () => {
      loadEntitiesRef.current?.abort()
    }
  }, [loadEntities])

  // Retrieve ESG analytics data from the Python Analytics API
  const [analyticsResult, setAnalyticsResult] = useState(null)
  useEffect(() => {
    const controller = new AbortController()
    let timer
    async function pollUploads() {
      let active = false
      try {
        const response = await authenticatedFetch(`${API_BASE_URL}/imports`, { signal: controller.signal })
        if (!response.ok) throw new Error('Unable to refresh upload status')
        const { jobs = [] } = await response.json()
        if (controller.signal.aborted) return
        setUploads(jobs)
        setUploadStatusError(false)
        active = jobs.some((job) => !['SUCCEEDED', 'FAILED'].includes(job.status))
        // Include tasks that completed between polls or in another browser tab. The first poll only
        // records history: the initial entity load is already fresh, so reloading would abort it.
        const completed = jobs.filter((job) => job.status === 'SUCCEEDED' &&
          ((uploadsSeen.current && previousUploads.current.get(job.job_id) !== 'SUCCEEDED') || pendingUpload.current === job.job_id))
        previousUploads.current = new Map(jobs.map((job) => [job.job_id, job.status]))
        uploadsSeen.current = true
        if (completed.length) {
          await loadEntities()
          if (controller.signal.aborted) return
          setAnalyticsResult(null)
          const own = completed.find((job) => job.job_id === pendingUpload.current)
          const targets = (own?.summary?.targets || []).filter((target) => target.reporting_scope === 'asset')
          if (targets.length) {
            const first = targets[0].entity_id
            const latest = Math.max(...targets.filter((t) => t.entity_id === first).map((t) => t.reporting_year))
            setSelectedEntity(first)
            setSelectedYear(String(latest))
          }
        }
        if (jobs.some((job) => job.job_id === pendingUpload.current && ['SUCCEEDED', 'FAILED'].includes(job.status))) {
          pendingUpload.current = ''
          sessionStorage.removeItem('spip.pendingUpload')
        }
      } catch {
        if (!controller.signal.aborted) setUploadStatusError(true)
      }
      if (!controller.signal.aborted) timer = setTimeout(pollUploads, active ? 1000 : 5000)
    }
    pollUploads()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [loadEntities, uploadRefresh])
  const selectedEntityDetails = entities.find(
    (entity) => entity.entity_id === selectedEntity
  )
  const selectedReportingYears = getReportingYears(selectedEntityDetails)
  // A refreshed entity list can drop the stored year; never leave the dashboard without a request.
  const activeYear = selectedReportingYears.includes(selectedYear)
    ? selectedYear
    : getDefaultReportingYear(selectedEntityDetails)
  const analyticsRequestKey = JSON.stringify([selectedEntity, activeYear])
  const hasAnalyticsSelection =
    !entitiesLoading &&
    !entitiesError &&
    selectedEntityDetails &&
    selectedReportingYears.includes(activeYear)
  const currentAnalyticsResult =
    analyticsResult?.key === analyticsRequestKey ? analyticsResult : null
  const analyticsData = currentAnalyticsResult?.data
  const analyticsError = currentAnalyticsResult?.error
  const analyticsLoading = Boolean(hasAnalyticsSelection && !currentAnalyticsResult)

  useEffect(() => {
    const entity = entities.find(
      (candidate) => candidate.entity_id === selectedEntity
    )
    const reportingYears = getReportingYears(entity)

    if (analyticsResult?.key === JSON.stringify([selectedEntity, activeYear])) {
      return undefined
    }

    if (currentPage !== 'dashboard' || entitiesLoading || entitiesError || !entity || !reportingYears.includes(activeYear)) {
      return undefined
    }

    const controller = new AbortController()
    const requestKey = JSON.stringify([selectedEntity, activeYear])

    async function loadAnalytics() {
      try {
        const response = await readPublishedAnalysis(
          `${API_BASE_URL}/analysis/${encodeURIComponent(selectedEntity)}?scope=asset&reporting_year=${encodeURIComponent(activeYear)}`,
          { signal: controller.signal }
        )


        if (!response.ok) {
          throw new Error(
            `Analytics API returned HTTP ${response.status}`
          )
        }

        const data = await response.json()
        if (!controller.signal.aborted) {
          setAnalyticsResult({ key: requestKey, data, error: null })
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setAnalyticsResult({
            key: requestKey,
            data: null,
            error: error.message
          })
        }
      }
    }

    loadAnalytics()

    return () => controller.abort()
  }, [
    analyticsResult?.key,
    currentPage,
    entities,
    entitiesError,
    entitiesLoading,
    selectedEntity,
    activeYear,
  ])

  function selectDashboardEntity(entityId) {
    const entity = entities.find(
      (candidate) => candidate.entity_id === entityId
    )
    setSelectedEntity(entityId)
    setSelectedYear(getDefaultReportingYear(entity))
  }

  const metrics = analyticsData?.metrics ?? []
  const availableMetrics = metrics.filter(hasUsableValue)
  const unavailableMetrics = metrics.filter((metric) => !hasUsableValue(metric))
  const performanceGapMetrics = metrics.filter(
    (metric) => metric.gap_analysis?.gap_type === 'PERFORMANCE_GAP' &&
      metric.gap_analysis?.is_flagged === true
  )
  const disclosureGapMetrics = metrics.filter(
    (metric) => metric.gap_analysis?.gap_type === 'DISCLOSURE_GAP' &&
      metric.gap_analysis?.is_flagged === true
  )
  const unassessedMetrics = metrics.filter(
    (metric) => metric.gap_analysis?.is_flagged == null
  )
  const hasPerformanceAssessment = metrics.some(
    (metric) => ['NONE', 'PERFORMANCE_GAP'].includes(metric.gap_analysis?.gap_type) &&
      typeof metric.gap_analysis?.is_flagged === 'boolean'
  )

  return (
    <div className="app">

      {/* Navigation bar */}
      <header className="navbar">
        <h2>🌱 ESG Benchmarking</h2>

        <nav>
          <button
            className={currentPage === 'dashboard' ? 'active' : ''}
            onClick={() => setCurrentPage('dashboard')}
          >
            Dashboard
          </button>

          <button
            className={currentPage === 'upload' ? 'active' : ''}
            onClick={() => setCurrentPage('upload')}
          >
            Upload Data
          </button>

          <button
            className={currentPage === 'comparison' ? 'active' : ''}
            onClick={() => setCurrentPage('comparison')}
          >
            Comparison
          </button>
        </nav>
      </header>

      {/* Main content */}
      <main className="main-content">
        {uploads.some((job) => !['SUCCEEDED', 'FAILED'].includes(job.status)) && (
          <div className="info-box" role="status">
            <strong>Updating your data…</strong>
            <p>You can continue browsing. Results will refresh automatically when ready.</p>
            {uploadStatusError && <p>Unable to refresh progress. Retrying automatically.</p>}
          </div>
        )}
        {uploads.filter((job) => job.status === 'FAILED').map((job) => (
          <div className="info-box" role="alert" key={job.job_id}>
            <strong>{job.filename}: could not process this upload.</strong>
            <p>{job.error || 'Check the file and upload it again.'}</p>
          </div>
        ))}
 
        {currentPage === 'dashboard' && (
          <section>
            <h1>Property ESG Dashboard</h1>

            {/* Property and reporting year selectors */}
            <div className="comparison-selectors dashboard-selectors">

              <div>
                <EntitySelector
                  id="selectedEntity"
                  label="Select Property"
                  entities={entities}
                  value={selectedEntity}
                  onChange={selectDashboardEntity}
                  disabled={entitiesLoading || Boolean(entitiesError)}
                  loading={entitiesLoading}
                />
              </div>

              <div>
                <label htmlFor="selectedYear">
                  Reporting Year
                </label>

                <select
                  id="selectedYear"
                  value={activeYear}
                  onChange={(event) => setSelectedYear(event.target.value)}
                  disabled={
                    entitiesLoading ||
                    Boolean(entitiesError) ||
                    selectedReportingYears.length === 0
                  }
                >
                  {selectedReportingYears.length === 0 && (
                    <option value="">No reporting years available</option>
                  )}
                  {selectedReportingYears.map((year) => (
                    <option key={year} value={year}>{year}</option>
                  ))}
                </select>
              </div>

            </div>

            {entitiesLoading && (
              <div className="info-box" role="status">
                Loading available properties...
              </div>
            )}

            {entitiesError && (
              <div className="info-box">
                <p className="api-error">
                  {entitiesError.message}
                </p>
                {entitiesError.type === 'auth' || entitiesError.type === 'forbidden' ? null : (
                  <p>Please check that the Python Analytics API is running on port 8000.</p>
                )}
              </div>
            )}

            {!entitiesLoading && !entitiesError && entities.length === 0 && (
              <div className="info-box">
                The Analytics API did not return any properties.
              </div>
            )}

            {!entitiesLoading &&
              !entitiesError &&
              selectedEntityDetails &&
              selectedReportingYears.length === 0 && (
                <div className="info-box">
                  No reporting years are available for this property.
                </div>
              )}


            {analyticsLoading && (
              <div className="info-box">
                <p>Loading ESG analytics...</p>
              </div>
            )}

            {analyticsError && (
              <div className="info-box">
                <p className="api-error">
                  Unable to retrieve analytics: {analyticsError}
                </p>
                <p>
                  Please check that the Python Analytics API
                  is running on port 8000.
                </p>
              </div>
            )}

            {!analyticsLoading && !analyticsError && analyticsData && (
              <>
                <p className="subtitle">
                  {analyticsData.entity_name || selectedEntity}
                  {' '}({analyticsData.entity_id || selectedEntity}) |
                  Reporting Year: {analyticsData.reporting_year}
                </p>

                <MeasurementBoundary data={analyticsData} onSelectParent={(parentId) => {
                  if (entities.some((entity) => entity.entity_id === parentId)) selectDashboardEntity(parentId)
                }} />
                <div className="info-box dashboard-section">
                  <h3>ESG Metrics Overview</h3>
                  <p className="dashboard-section-note">
                    {availableMetrics.length} of {metrics.length} metrics have usable values.
                  </p>

                  {availableMetrics.length > 0 ? (
                    <MetricsTable metrics={availableMetrics} caption="Reported ESG metrics" />
                  ) : (
                    <p>No usable metric values are available for this property and year.</p>
                  )}

                  {unavailableMetrics.length > 0 && (
                    <details className="dashboard-disclosure" key={`values-${analyticsRequestKey}`}>
                      <summary>
                        {unavailableMetrics.length} {unavailableMetrics.length === 1 ? 'metric' : 'metrics'} without usable data
                      </summary>
                      <p className="dashboard-section-note">
                        These values are missing or unsuitable for comparison.
                      </p>
                      <MetricsTable metrics={unavailableMetrics} caption="Unavailable ESG metrics" />
                    </details>
                  )}
                </div>

                <div className="info-box dashboard-section">
                  <h3>ESG Gap Analysis</h3>

                  {performanceGapMetrics.length > 0 ? (
                    <GapList metrics={performanceGapMetrics} />
                  ) : (
                    <p>
                      {hasPerformanceAssessment
                        ? 'No performance gaps flagged among assessed metrics.'
                        : 'No performance assessment is available for this selection.'}
                    </p>
                  )}

                  {disclosureGapMetrics.length > 0 && (
                    <details className="dashboard-disclosure" key={`gaps-${analyticsRequestKey}`}>
                      <summary>
                        {disclosureGapMetrics.length} disclosure {disclosureGapMetrics.length === 1 ? 'gap' : 'gaps'}
                      </summary>
                      <p className="dashboard-section-note">
                        Missing or incompatible disclosures need attention before these metrics can be assessed.
                      </p>
                      <GapList metrics={disclosureGapMetrics} />
                    </details>
                  )}

                  {unassessedMetrics.length > 0 && (
                    <details className="dashboard-disclosure" key={`unassessed-${analyticsRequestKey}`}>
                      <summary>
                        {unassessedMetrics.length} {unassessedMetrics.length === 1 ? 'metric' : 'metrics'} without a performance assessment
                      </summary>
                      <GapList metrics={unassessedMetrics} />
                    </details>
                  )}
                </div>
              </>
            )}
          </section>
        )}



        {currentPage === 'upload' && (
          <CsvUpload
            onImportSuccess={(job) => {
              pendingUpload.current = job.job_id
              sessionStorage.setItem('spip.pendingUpload', job.job_id)
              previousUploads.current.set(job.job_id, job.status)
              setUploads((previous) => [job, ...previous.filter((item) => item.job_id !== job.job_id)])
              setUploadRefresh((n) => n + 1)
              setCurrentPage('dashboard')
            }}
          />
        )}

        
        {currentPage === 'comparison' && (
          <PropertyComparison
            entities={entities}
            entitiesLoading={entitiesLoading}
            entitiesError={entitiesError}
          />
        )}


      </main>

      <footer>
        CS5224 Group Project | ESG Benchmarking Platform
        <br />
        Prototype using fictional ESG data
      </footer>

    </div>
  )
}

export default App
