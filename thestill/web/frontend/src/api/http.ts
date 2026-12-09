// A JSON fetch that surfaces the server's reason (spec #104 refusals carry
// a readable ``message``) and sends a disabled session to /login.
import { apiErrorMessage, redirectIfAccountDisabled } from './errors'

export async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    credentials: 'include',
    ...init,
    headers: init?.body ? { 'Content-Type': 'application/json', ...init.headers } : init?.headers,
  })
  if (!response.ok) {
    const body = await readErrorBody(response)
    redirectIfAccountDisabled(body)
    throw new Error(apiErrorMessage(body, response.status))
  }
  return readJson(response)
}

/** ``?a=1&b=2`` from an object, skipping undefined and empty values. */
export function queryString(query: object): string {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null && value !== '') params.set(key, String(value))
  }
  const text = params.toString()
  return text ? `?${text}` : ''
}

/**
 * A successful response's JSON body, as ``T``.
 *
 * ``response.json()`` is typed ``any``, which switches off checking wherever
 * it flows; this is the one place an API body is given a type. What makes
 * the cast true is the server's Pydantic response model (see
 * tests/integration/web/test_api_response_models.py), so a route without one
 * is a cast on trust.
 */
export function readJson<T>(response: Response): Promise<T> {
  return response.json() as Promise<T>
}

/** A failed response's body for ``apiErrorMessage``: JSON, or null if it has none. */
export async function readErrorBody(response: Response): Promise<unknown> {
  try {
    return (await response.json()) as unknown
  } catch {
    return null
  }
}
