const labels = {
  COMBINED_COMPONENT: 'Combined reporting — no independent reading',
  UNRESOLVED: 'Measurement boundary needs verification',
  AGGREGATED_DEVELOPMENT: 'Aggregated development — not an individual building',
}

export function MeasurementBoundary({ data, onSelectParent }) {
  const boundary = data?.measurement_boundary
  if (!boundary || !labels[boundary.type]) return null
  return <aside className="measurement-boundary" aria-label="Measurement boundary">
    <strong>{labels[boundary.type]}</strong>
    <p>{boundary.note}</p>
    {boundary.type === 'COMBINED_COMPONENT' && <p>
      Parent reporting unit: {boundary.parent_entity_id || 'Not identified in the source. No allocation has been assumed.'}
      {boundary.parent_observation && <span className="parent-observation">
        {boundary.parent_observation.reported_value != null
          ? ` Parent reporting-unit value (${boundary.parent_observation.reporting_year}): ${boundary.parent_observation.reported_value} ${boundary.parent_observation.reported_unit}. This is not allocated to this component.`
          : ` No parent metric value is available for ${boundary.parent_observation.reporting_year}.`}
      </span>}
      {boundary.parent_entity_id && onSelectParent && <button type="button" onClick={() => onSelectParent(boundary.parent_entity_id)}>View parent reporting unit</button>}
    </p>}
    {boundary.type === 'UNRESOLVED' && <p>Reported values are retained for reference; they do not participate in benchmarking or performance-gap assessment.</p>}
    {boundary.source_location && <p className="measurement-source">Source: {boundary.source_location}</p>}
  </aside>
}

export function MetricEvidence({ metric }) {
  const quality = metric?.data_quality
  if (!quality || (!quality.source_location && !quality.source_reference && quality.reason === 'NOT_DISCLOSED')) return null
  return <details className="metric-evidence">
    <summary>Source and data notes</summary>
    <p>{quality.explanation}</p>
    {quality.boundary_note && <p>{quality.boundary_note}</p>}
    {quality.raw_value != null && <p>Source value: {quality.raw_value} {quality.raw_unit}</p>}
    {quality.source_reference && <p>Reference: {quality.source_reference}</p>}
    {quality.source_location && <p className="measurement-source">Location: {quality.source_location}</p>}
  </details>
}
