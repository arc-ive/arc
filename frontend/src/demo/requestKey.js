/** One spelling per request, shared by the recorder and the demo adapter. */
export function requestKey(url, params = {}) {
  const parsed = new URL(url, 'http://arc.invalid')
  for (const [name, value] of Object.entries(params)) {
    if (value !== undefined && value !== null) parsed.searchParams.set(name, value)
  }
  parsed.searchParams.sort()
  return parsed.pathname + parsed.search
}
