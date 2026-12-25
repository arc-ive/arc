// Fails the build if the public site holds anything it must not, or if the
// normal build picked up any of the demo.
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs'
import { extname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const ALLOWED = new Set(['.html', '.js', '.css', '.svg', '.png', '.woff2'])
const MAX_BYTES = 5 * 1024 * 1024

const FORBIDDEN = {
  'API key': /\b(sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}|lin_api_\w{20,})/,
  'private key': /-----BEGIN [A-Z ]*PRIVATE KEY/,
  'signed token': /\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}/,
  'bearer token': /Bearer\s+[A-Za-z0-9._~+/-]{20,}/,
  'session or CSRF value': /\b(session_id|csrf_token|access_token|refresh_token)\\?["']?\s*:\s*\\?["'][\w.-]{12,}/,
  'development secret': /arc-(dev|test)-[\w-]*(password|secret)/,
  'absolute local path': /\b[A-Za-z]:\\\\?(Users|balasubrahmanya)\b|\b[A-Z]:\/Users\/|["'`\s]\/(home|Users)\/\w+\//,
  "the fake model's answer": /Deterministic response using/,
}
// Reserved example domains only.
const EMAIL = /[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}/g
const EXAMPLE_EMAIL = /@([\w-]+\.)*(example\.(com|org|net)|example)$/
// Strings only the demo has.
const DEMO_MARKERS = ['arc.demo.person', 'arc:demo-refused', 'Choose who to be', 'Your company already wrote', 'site-check']

export function problemsIn(name, text) {
  const found = Object.entries(FORBIDDEN)
    .filter(([, pattern]) => pattern.test(text))
    .map(([what]) => `${name}: ${what}`)
  for (const [email] of text.matchAll(EMAIL)) {
    if (!EXAMPLE_EMAIL.test(email)) found.push(`${name}: email address ${email}`)
  }
  return found
}

const files = (dir) =>
  readdirSync(dir, { recursive: true })
    .map((entry) => join(dir, entry))
    .filter((path) => statSync(path).isFile())

export function checkSite(dir) {
  const problems = []
  let bytes = 0
  for (const file of files(dir)) {
    const name = relative(dir, file).replaceAll('\\', '/')
    bytes += statSync(file).size
    if (name !== '_headers' && !ALLOWED.has(extname(file))) problems.push(`${name}: unexpected file type`)
    if (!['.woff2', '.png'].includes(extname(file))) problems.push(...problemsIn(name, readFileSync(file, 'utf8')))
  }
  if (bytes > MAX_BYTES) problems.push(`site is ${bytes} bytes, over ${MAX_BYTES}`)
  return { problems, bytes }
}

const root = fileURLToPath(new URL('..', import.meta.url))
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const { problems, bytes } = checkSite(join(root, 'dist-demo'))
  const normal = join(root, 'dist')
  if (existsSync(normal)) {
    for (const file of files(normal)) {
      const text = readFileSync(file, 'utf8')
      for (const marker of DEMO_MARKERS) {
        if (text.includes(marker)) problems.push(`dist/${relative(normal, file)}: demo code (${marker})`)
      }
    }
  }
  if (problems.length) {
    console.error(problems.join('\n'))
    process.exit(1)
  }
  console.log(`Demo site is safe to publish (${Math.round(bytes / 1024)} KiB).`)
}
