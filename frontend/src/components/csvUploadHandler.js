import { API_BASE_URL, classifyApiError } from '../api'
import { authenticatedFetch } from '../auth'

// Must match MAX_UPLOAD_BYTES in src/spip/api.py.
export const MAX_UPLOAD_BYTES = 100 * 1024 * 1024

export function createIdempotencyKey(prefix = 'spip-upload') {
  const suffix =
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`

  return `${prefix}-${suffix}`
}

function normalizeErrorDetail(value) {
  if (typeof value === 'string') {
    const normalized = value.trim()
    if (!normalized) {
      return ''
    }

    if (/<[a-z!]/i.test(normalized) || /traceback|stack trace|stacktrace|exception/i.test(normalized)) {
      return ''
    }

    return normalized.replace(/\s+/g, ' ').slice(0, 500)
  }

  if (Array.isArray(value)) {
    for (const item of value) {
      const normalized = normalizeErrorDetail(item)
      if (normalized) {
        return normalized
      }
    }

    return ''
  }

  if (value && typeof value === 'object') {
    const preferredKeys = ['message', 'detail', 'error', 'title', 'description', 'reason']
    for (const key of preferredKeys) {
      const normalized = normalizeErrorDetail(value[key])
      if (normalized) {
        return normalized
      }
    }

    for (const [key, nestedValue] of Object.entries(value)) {
      if (/stack|traceback|html|body/.test(key.toLowerCase())) {
        continue
      }

      const normalized = normalizeErrorDetail(nestedValue)
      if (normalized) {
        return normalized
      }
    }
  }

  return ''
}

function getJsonErrorMessage(response, fallbackMessage) {
  if (!response || typeof response.status !== 'number') {
    return fallbackMessage
  }

  switch (response.status) {
    case 401:
      return classifyApiError('HTTP 401').message
    case 403:
      return classifyApiError('HTTP 403').message
    case 404:
      return 'The requested resource is unavailable or not accessible.'
    case 409:
      return 'This analysis request conflicts with an earlier request. Please select the target again.'
    case 503:
      return fallbackMessage || 'The backend services are not configured or are temporarily unavailable.'
    default:
      return fallbackMessage
  }
}

async function readErrorDetails(response, fallbackMessage) {
  let detail = ''

  try {
    const text = await response.text()
    if (text) {
      const parsed = JSON.parse(text)
      const candidate = parsed?.detail || parsed?.error || parsed?.message
      const normalized = normalizeErrorDetail(candidate)
      if (normalized) {
        detail = normalized
      }
    }
  } catch {
    // Response body may not be JSON; keep the status-aware fallback.
  }

  if (response.status === 503 && !detail) {
    return 'The backend services are not configured or are temporarily unavailable.'
  }

  return getJsonErrorMessage(response, detail || fallbackMessage)
}

async function requestJson(url, options, apiFetch) {
  const response = await apiFetch(url, options)
  if (!response.ok) throw new Error(await readErrorDetails(response, `API returned HTTP ${response.status}`))
  return response.json()
}

export async function importCsv(file, { apiFetch = authenticatedFetch, objectFetch = fetch, baseUrl = API_BASE_URL, attempt = {} } = {}) {
  attempt.idempotencyKey ||= createIdempotencyKey('spip-upload')
  const config = await requestJson(`${baseUrl}/imports/config`, undefined, apiFetch)
  if (config.mode === 's3') {
    if (!attempt.source) {
      const bytes = await file.arrayBuffer()
      const digest = await crypto.subtle.digest('SHA-256', bytes)
      const sha256 = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
      // Declaring the size lets the API refuse oversized files and sign the exact length.
      const upload = await requestJson(`${baseUrl}/uploads`, { method: 'POST', body: JSON.stringify({ size: file.size }),
        headers: { 'Content-Type': 'application/json' } }, apiFetch)
      // The signed URL supplies authentication; never forward Cognito tokens to S3.
      const response = await objectFetch(upload.upload_url, { method: 'PUT', body: file, headers: { 'Content-Type': 'text/csv' } })
      if (!response.ok) throw new Error('The file could not be uploaded. Please retry.')
      const version = response.headers.get('x-amz-version-id')
      if (!version) throw new Error('The uploaded file version could not be confirmed. Please retry.')
      attempt.source = { key: upload.key, version_id: version, sha256, size: file.size, filename: file.name }
    }
    return requestJson(`${baseUrl}/imports/s3`, { method: 'POST', body: JSON.stringify(attempt.source),
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': attempt.idempotencyKey } }, apiFetch)
  }
  const body = new FormData()
  body.append('file', file)
  return requestJson(`${baseUrl}/imports`, { method: 'POST', body, headers: { 'Idempotency-Key': attempt.idempotencyKey } }, apiFetch)
}
