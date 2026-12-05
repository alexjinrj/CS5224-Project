import { authenticatedFetch } from '../auth'

// A 202 means the worker has not yet published statistics. Never interpret it
// as an empty report or trigger synchronous analysis from a browser read.
export async function readPublishedAnalysis(url, { signal, apiFetch = authenticatedFetch } = {}) {
  while (!signal?.aborted) {
    const response = await apiFetch(url, { signal })
    if (response.status !== 202) return response
    await new Promise((resolve) => {
      const finish = () => { clearTimeout(timer); signal?.removeEventListener('abort', finish); resolve() }
      const timer = setTimeout(finish, 1000)
      signal?.addEventListener('abort', finish, { once: true })
    })
  }
  throw new DOMException('Aborted', 'AbortError')
}
