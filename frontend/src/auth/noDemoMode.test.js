import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const SRC = dirname(dirname(fileURLToPath(import.meta.url)))

describe('Demo Mode stays removed', () => {
  it('no source file references a demo escape hatch', () => {
    // A guard that reads `!isDemo` is a client-controlled authorization
    // bypass in UX terms: a value the browser owns widening what the UI
    // offers. Grepping the shipped source is the cheapest way to keep it
    // from coming back by accident.
    const files = [
      'auth/AuthContext.jsx',
      'auth/capabilities.js',
      'auth/useMe.js',
      'auth/RequirePlatformAdmin.jsx',
      'auth/RequirePermission.jsx',
      'components/shell/Sidebar.jsx',
      'components/shell/navigation.js',
    ]
    for (const file of files) {
      const body = readFileSync(join(SRC, file), 'utf8')
      expect(body, `${file} still references demo mode`).not.toMatch(/isDemo|demoMode|enterDemo/)
    }
  })
})
