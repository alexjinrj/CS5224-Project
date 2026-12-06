import { useRef, useState } from 'react'
import { MAX_UPLOAD_BYTES, importCsv } from './csvUploadHandler'
import {
  SPIP_MAPPING_FIELDS, SPIP_REQUIRED_FIELDS, buildDefaultColumnMap, generateStandardisedCsv, makeMappedFile, parseCsvText,
} from './csvColumnMapper'

function CsvUpload({ onImportSuccess, importHandler = importCsv }) {
  const [file, setFile] = useState(null)
  const [mapping, setMapping] = useState(null)
  const [summary, setSummary] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const attempt = useRef({})

  function changeFile(event) {
    const next = event.target.files?.[0]
    setMapping(null)
    setError('')
    attempt.current = {}
    if (next && (!next.name.toLowerCase().endsWith('.csv') || next.size === 0 || next.size > MAX_UPLOAD_BYTES)) {
      setFile(null)
      setError('Choose a non-empty CSV file up to 100 MB.')
      return
    }
    setFile(next || null)
  }

  async function openMapping() {
    try {
      const parsed = parseCsvText(await file.text())
      if (parsed.parseErrors.length) throw new Error('The CSV could not be parsed. Check its columns and quoting.')
      if (!parsed.rows.length) throw new Error('The CSV has no data rows.')
      setMapping({ ...parsed, fields: buildDefaultColumnMap(parsed.headers) })
      setError('')
    } catch (err) { setError(err.message) }
  }

  function applyMapping() {
    try {
      const result = generateStandardisedCsv(mapping.rows, mapping.fields)
      const mapped = makeMappedFile(result.csvText, file.name)
      // Mapping adds standard columns, so a file near the limit can grow past it.
      if (mapped.size > MAX_UPLOAD_BYTES) throw new Error('The mapped CSV is larger than 100 MB. Split the file and upload each part.')
      setFile(mapped)
      attempt.current = {}
      setMapping(null)
      setError('')
    } catch (err) { setError(err.message) }
  }

  async function handleImport(event) {
    event.preventDefault()
    if (!file || busy) return
    setBusy('import')
    setError('')
    setSummary(null)
    try {
      const imported = await importHandler(file, { attempt: attempt.current })
      setSummary(imported)
      attempt.current = {}
      await onImportSuccess?.(imported)
    } catch (err) { setError(err.message) }
    finally { setBusy('') }
  }

  return (
    <section>
      <h1>Upload ESG Data</h1>
      <p className="subtitle">Upload your data, then view it on the Dashboard. Processing starts automatically.</p>
      <div className="info-box csv-upload-card">
        <h2>Upload data</h2>
        <p>Your file can contain new properties and multiple reporting years. Existing observations are updated.</p>
        <form onSubmit={handleImport}>
          <label className="csv-file-label" htmlFor="csv-file">Choose a CSV file</label>
          <input id="csv-file" className="csv-file-input" type="file" accept=".csv,text/csv" disabled={Boolean(busy)} onChange={changeFile} />
          <p className="csv-file-help">CSV, up to 100 MB. Metric and unit checks are performed by the backend.</p>
          {file && <p className="csv-file-name">{file.name}</p>}
          {file && !mapping && <button className="csv-secondary-button" type="button" disabled={Boolean(busy)} onClick={openMapping}>Map CSV columns</button>}
          {mapping && (
            <div className="csv-mapping">
              <h3>Map CSV columns</h3>
              <p>Use a source column or enter a fixed value. Property IDs come from your file.</p>
              {[false, true].map((advanced) => {
                const basic = [...SPIP_REQUIRED_FIELDS, 'entity_name', 'postal_code', 'source_reference']
                const fields = SPIP_MAPPING_FIELDS.filter((field) => advanced ? !basic.includes(field) : basic.includes(field))
                const editors = fields.map((field) => {
                const config = mapping.fields[field]
                return (
                  <div className="csv-mapping-row" key={field}>
                    <label htmlFor={`map-${field}`}>{field}</label>
                    <select id={`map-${field}`} value={config.type === 'source' ? config.header : '__fixed__'} onChange={(event) => {
                      const value = event.target.value
                      setMapping({ ...mapping, fields: { ...mapping.fields, [field]: value === '__fixed__' ? { type: 'fixed', value: '' } : { type: 'source', header: value } } })
                    }}>
                      <option value="__fixed__">Fixed value</option>
                      {mapping.headers.map((header) => <option key={header} value={header}>{header}</option>)}
                    </select>
                    {config.type === 'fixed' && <input aria-label={`Fixed ${field}`} value={config.value} onChange={(event) => setMapping({ ...mapping, fields: { ...mapping.fields, [field]: { type: 'fixed', value: event.target.value } } })} />}
                  </div>
                )
                })
                return advanced
                  ? <details key="advanced"><summary>Measurement boundary and source fields (optional)</summary>{editors}</details>
                  : <div key="basic">{editors}</div>
              })}
              <details><summary>Source preview</summary><pre>{JSON.stringify(mapping.rows.slice(0, 3), null, 2)}</pre></details>
              <button type="button" onClick={applyMapping}>Use mapped CSV</button>
              <button type="button" onClick={() => setMapping(null)}>Cancel mapping</button>
            </div>
          )}
          <p><button className="csv-upload-button" type="submit" disabled={!file || Boolean(busy) || Boolean(mapping)}>{busy === 'import' ? 'Uploading…' : 'Upload data'}</button></p>
        </form>
        {summary && <div role="status" className="csv-status-success">
          <p>Upload received. Your results will update automatically.</p>
        </div>}
      </div>
      {error && <p className="csv-status csv-status-error" role="alert">{error}</p>}
    </section>
  )
}

export default CsvUpload
