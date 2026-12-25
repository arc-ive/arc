// Records the public demo from a running local ARC. See docs/ARCHITECTURE.md, "Public demo".
import { execSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { chromium } from '@playwright/test'
import { createServer } from 'vite'
import { personalNav, platformNav, tenantRoutesForCapabilities } from '../src/components/shell/navigation.js'
import { requestKey } from '../src/demo/requestKey.js'
import { crawl } from './crawl.mjs'

const root = fileURLToPath(new URL('..', import.meta.url))
const read = (name) => JSON.parse(readFileSync(new URL(name, import.meta.url), 'utf8'))
const write = (name, value) =>
  writeFileSync(new URL(name, import.meta.url), `${JSON.stringify(value, null, 1)}\n`)

const API = process.env.ARC_API_URL || 'http://localhost:8000'
const people = read('./people.json')
const questions = read('./questions.json')

function setting(name) {
  if (process.env[name]) return process.env[name]
  const env = fileURLToPath(new URL('../../.env', import.meta.url))
  if (!existsSync(env)) return ''
  return readFileSync(env, 'utf8').match(new RegExp(`^${name}=(.*)$`, 'm'))?.[1].trim() ?? ''
}

const quiet = { reducedMotion: 'reduce', viewport: { width: 1280, height: 900 } }

async function record(browser, base, person, model) {
  const context = await browser.newContext(quiet)
  // Recording must never change the local data: only reads and questions go through.
  await context.route('**/api/**', (route) =>
    route.request().method() === 'GET' ? route.continue() : route.abort(),
  )
  const login = await context.request.post(`${base}/api/internal/dev/auth/login`, {
    data: { user_id: person.userId },
  })
  if (!login.ok()) throw new Error(`Sign-in failed for ${person.userId}: ${login.status()}`)
  const me = await (await context.request.get(`${base}/api/auth/me`)).json()
  const tenantId = me.memberships[0]?.tenant_id

  if (person.id === 'admin') {
    const documents = await (await context.request.get(`${base}/api/tenants/${tenantId}/knowledge?limit=1`)).json()
    if (documents.total < 9) throw new Error('Load the demo knowledge first: python demo/load_knowledge.py')
  }

  const answers = {}
  if (tenantId) {
    const csrf = (await context.cookies()).find((c) => c.name === 'arc_csrf_token')?.value
    for (const query of questions) {
      const path = `/tenants/${tenantId}/intelligence/query`
      const reply = await context.request.post(`${base}/api${path}`, {
        data: { query, limit: 5 },
        headers: { 'X-CSRF-Token': csrf },
        timeout: 120_000,
      })
      if (!reply.ok()) throw new Error(`Question failed (${reply.status()}): ${query}`)
      const answer = await reply.json()
      // A stand-in's text must never be published as Arc's answer.
      if (answer.answer?.startsWith('Deterministic response')) model.fake = true
      answers[`${requestKey(path)} ${query}`] = answer
    }
  }

  const responses = {}
  const reads = []
  context.on('response', (response) => {
    const url = new URL(response.url())
    if (!url.pathname.startsWith('/api/') || response.request().method() !== 'GET') return
    if (response.status() === 401 || response.status() >= 500) return
    reads.push(
      response
        .json()
        .then((data) => {
          responses[requestKey(url.pathname.slice(4) + url.search)] = { status: response.status(), data }
        })
        .catch(() => {}),
    )
  })

  const can = (permission) => (me.memberships[0]?.permissions ?? []).includes(permission)
  const seeds = [
    '/app',
    ...personalNav.map((item) => item.to),
    ...(me.role ? platformNav.map((item) => item.to) : []),
    ...(tenantId ? tenantRoutesForCapabilities(can).map((item) => `/app/t/${tenantId}/${item.to}`) : []),
  ]
  const pages = await crawl(await context.newPage(), base, seeds)
  await Promise.all(reads)
  await context.close()
  console.log(`${person.id}: ${pages.size} pages, ${Object.keys(responses).length} responses`)
  return { responses: Object.fromEntries(Object.entries(responses).sort()), answers }
}

/** Walks the built demo and lists every page or control that ends without a recording. */
async function verify(browser) {
  const { serve } = await import('./serve.mjs')
  const server = await serve(4181)
  const problems = new Set()
  for (const person of people) {
    const context = await browser.newContext(quiet)
    await context.addInitScript((id) => sessionStorage.setItem('arc.demo.person', id), person.id)
    const page = await context.newPage()
    page.on('console', (message) => {
      const text = message.text()
      if (text.startsWith('demo: not recorded') || message.type() === 'error') {
        problems.add(`${person.id} at ${new URL(page.url()).pathname}: ${text}`)
      }
    })
    const recording = read(`./data/person-${person.id}.json`)
    const me = recording.responses['/auth/me'].data
    const tenantId = me.memberships[0]?.tenant_id
    const can = (permission) => (me.memberships[0]?.permissions ?? []).includes(permission)
    const pages = await crawl(page, 'http://127.0.0.1:4181', [
      '/app',
      ...personalNav.map((item) => item.to),
      ...(me.role ? platformNav.map((item) => item.to) : []),
      ...(tenantId ? tenantRoutesForCapabilities(can).map((item) => `/app/t/${tenantId}/${item.to}`) : []),
    ])
    console.log(`Checked ${person.id}: ${pages.size} pages`)
    await context.close()
  }
  server.close()
  return [...problems]
}

mkdirSync(new URL('./data/', import.meta.url), { recursive: true })

const provider = setting('LLM_PROVIDER')
// Workers AI may leave the model blank and use its default.
const modelName = setting('LLM_MODEL') || `${provider} default`
const model = { fake: !provider || provider === 'deterministic' }

const vite = await createServer({
  root,
  server: { port: 5199, strictPort: true, proxy: { '/api': { target: API } } },
})
await vite.listen()
const browser = await chromium.launch()
try {
  const recordings = []
  for (const person of people) recordings.push(await record(browser, 'http://localhost:5199', person, model))
  await vite.close()

  people.forEach((person, i) => {
    const { responses, answers } = recordings[i]
    write(`./data/person-${person.id}.json`, { responses, answers: model.fake ? {} : answers })
  })
  write('./data/meta.json', {
    recordedAt: new Date().toISOString(),
    model: model.fake ? null : { provider, name: modelName },
    answers: !model.fake,
    questions,
  })
  console.log(model.fake ? 'Fake model: no answers stored.' : `Answers recorded from ${modelName}.`)

  // Vite set NODE_ENV for its dev server above; the site must be a production build.
  execSync('npm run build:demo', { cwd: root, stdio: 'inherit', env: { ...process.env, NODE_ENV: 'production' } })
  const problems = await verify(browser)
  if (problems.length) {
    console.error(`Pages that would break on the public site:\n${problems.join('\n')}`)
    process.exitCode = 1
  }
} finally {
  await browser.close()
  await vite.close()
}
