// @vitest-environment node
import { describe, it, expect, beforeAll, beforeEach, vi } from 'vitest'
import { problemsIn } from '../../demo/check.mjs'
import { createAdapter } from './on/replay.js'
import { REFUSED_EVENT } from './on/session.js'
import { requestKey } from './requestKey.js'
import { shiftTimes } from './shiftTimes.js'

const ask = '/tenants/t/intelligence/query'
const recording = {
  responses: { '/tenants/t/knowledge?limit=100&offset=0': { status: 200, data: { total: 1 } } },
  answers: { [`${ask} Leave?`]: { answer: '26 days', citations: ['doc#c0'] } },
}
const replay = createAdapter({ recordedAt: new Date().toISOString(), load: async () => recording })
const call = (method, url, extra = {}) => replay({ method, url, ...extra })
const askFor = (body) => call('post', ask, { data: JSON.stringify(body) })

describe('the demo adapter', () => {
  const stored = new Map()
  const events = []
  beforeAll(() => {
    vi.stubGlobal('sessionStorage', {
      getItem: (k) => stored.get(k) ?? null,
      setItem: (k, v) => stored.set(k, v),
      removeItem: (k) => stored.delete(k),
    })
    vi.stubGlobal('window', { dispatchEvent: (e) => events.push(e.type) })
  })
  beforeEach(() => {
    stored.set('arc.demo.person', 'admin')
    events.length = 0
  })

  it('answers a recorded GET whatever order the parameters come in', async () => {
    const response = await call('get', '/tenants/t/knowledge', { params: { offset: 0, limit: 100 } })
    expect(response.data).toEqual({ total: 1 })
  })

  it('says not found for a GET with no recording', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    await expect(call('get', '/nope')).rejects.toMatchObject({ response: { status: 404 } })
  })

  it('refuses every change and never reports success', async () => {
    for (const method of ['post', 'put', 'patch', 'delete']) {
      await expect(call(method, '/tenants/t/knowledge')).rejects.toMatchObject({
        response: { status: 405, data: { detail: expect.stringContaining('read-only') } },
      })
    }
    expect(events).toEqual(Array(4).fill(REFUSED_EVENT))
  })

  it('answers only the recorded questions, unfiltered', async () => {
    expect((await askFor({ query: 'Leave?', limit: 5 })).data.answer).toBe('26 days')
    for (const body of [{ query: 'Other?' }, { query: 'Leave?', source_type: 'policy' }]) {
      await expect(askFor(body)).rejects.toMatchObject({
        response: { data: { detail: 'This demo only answers the listed questions.' } },
      })
    }
  })

  it('asks for a person before showing anything', async () => {
    stored.clear()
    await expect(call('get', '/auth/me')).rejects.toMatchObject({ response: { status: 401 } })
  })
})

describe('recorded times', () => {
  const now = Date.parse('2027-03-11T12:00:00Z')

  it('moves timestamps by whole days and leaves text alone', () => {
    const data = { at: '2027-01-01T09:30:00+00:00', day: '2026-12-30', note: 'due 2027-01-01', items: [null, 3] }
    expect(shiftTimes(data, '2027-01-01T10:00:00Z', now)).toEqual({
      at: '2027-03-11T09:30:00.000Z',
      day: '2027-03-09',
      note: 'due 2027-01-01',
      items: [null, 3],
    })
  })

  it('builds one key for one request', () => {
    expect(requestKey('/a?b=2', { a: 1, c: undefined })).toBe('/a?a=1&b=2')
  })
})

describe('the publish check', () => {
  it('passes example addresses and catches secrets, real addresses and local paths', () => {
    expect(problemsIn('x', 'admin@acme.example kim@mail.example.com')).toEqual([])
    const bad = [
      `sk-${'a'.repeat(30)}`,
      'someone@company.com',
      'C:\\Users\\someone\\arc',
      '"csrf_token":"abcdefabcdefabcdef"',
    ]
    for (const text of bad) expect(problemsIn('x', text), text).toHaveLength(1)
  })
})
