// Serves dist-demo the way Cloudflare Pages does: files, `_headers` for every path, and
// index.html for anything else (Pages' single-page fallback when there is no 404.html).
import { readFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { extname, join, normalize } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT = fileURLToPath(new URL('../dist-demo', import.meta.url))
const TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript',
  '.css': 'text/css',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.woff2': 'font/woff2',
}

export async function serve(port) {
  const headers = Object.fromEntries(
    (await readFile(join(ROOT, '_headers'), 'utf8'))
      .split(/\r?\n/)
      .filter((line) => line.startsWith('  '))
      .map((line) => [line.slice(2, line.indexOf(':')), line.slice(line.indexOf(':') + 2)]),
  )
  const server = createServer(async (request, response) => {
    const path = normalize(new URL(request.url, 'http://localhost').pathname)
    let file = join(ROOT, path)
    let body = extname(file) && (await readFile(file).catch(() => null))
    if (!body) {
      file = join(ROOT, 'index.html')
      body = await readFile(file)
    }
    response.writeHead(200, { ...headers, 'Content-Type': TYPES[extname(file)] })
    response.end(body)
  })
  await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve))
  return server
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  await serve(Number(process.env.PORT) || 4180)
}
