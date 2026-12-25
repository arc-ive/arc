// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { modulesIn, quickstartIn, siteFacts } from '../../demo/readme.mjs'
import { STEPS } from './on/site/story.js'
import { ACT_NAMES, END, sceneAt } from './on/site/timeline.js'

const actAt = (p) => ACT_NAMES[sceneAt(p).act]
const positions = Array.from({ length: END * 100 + 1 }, (_, i) => i / 100)

describe('the facts of the front page', () => {
  it('are what the README says', () => {
    const { modules, quickstart } = siteFacts()
    expect(modules.map((item) => item.number)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13])
    // Every status needs a look in site.css. A new word must get one before it can be shown.
    for (const { status } of modules) expect(['Works', 'Partial', 'Early', 'Planned']).toContain(status)
    for (const { status, works, missing } of modules) {
      expect(Boolean(works)).toBe(status !== 'Planned')
      if (status !== 'Works') expect(missing).not.toBe('')
    }
    expect(quickstart.commands).toContain('docker compose up')
    expect(quickstart.needs).toContain('Docker')
  })

  it('stop the build when the README no longer has them', () => {
    expect(() => modulesIn('## Something else')).toThrow('expected 13 modules')
    expect(() => quickstartIn('## Something else')).toThrow('quickstart')
  })
})

describe('the scene', () => {
  it('waits at the approval until the stamp, and only then uses the tool', () => {
    for (const p of positions) {
      const { first } = sceneAt(p)
      if (actAt(p) === 'wait') expect(first).toBe(2)
      if (first > 2) expect(p).toBeGreaterThan(5.7)
    }
  })

  it('never lets the late request past the first step, and ends with its sentence back on the sheet', () => {
    expect(Math.max(...positions.map((p) => sceneAt(p).second))).toBe(0)
    const last = sceneAt(END)
    expect(ACT_NAMES[last.act]).toBe('refuse')
    expect(last.lift).toEqual([0, 1, 1, 1])
    expect(last.sheet).toBe(0)
  })

  it('has no jumps', () => {
    for (const p of positions.slice(1)) {
      const [now, before] = [sceneAt(p), sceneAt(p - 0.01)]
      expect(Math.abs(now.first - before.first)).toBeLessThan(0.15)
      now.lift.forEach((lift, i) => expect(Math.abs(lift - before.lift[i])).toBeLessThan(0.15))
      expect(Math.abs(now.sheet - before.sheet)).toBeLessThan(0.15)
    }
  })

  it('uses the four kinds of step of the skill format, each once', () => {
    expect(STEPS.map((step) => step.kind).sort()).toEqual(['approval', 'check', 'decide', 'tool'])
  })
})

it('every text colour on the site reaches AA on its field', () => {
  const css = readFileSync(new URL('./on/fonts.css', import.meta.url), 'utf8')
  const light = (name) => {
    const hex = css.match(new RegExp(`--site-${name}: #([0-9a-f]{6})`))[1]
    const [r, g, b] = [0, 2, 4]
      .map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
      .map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b
  }
  const pairs = [
    ['paper', 'blue'], ['paper', 'ink'], ['ink', 'paper'], ['quiet', 'paper'], ['blue', 'paper'],
    ['ink', 'check'], ['ink', 'decide'], ['ink', 'approval'], ['ink', 'tool'],
  ]
  for (const pair of pairs) {
    const [low, high] = pair.map(light).sort((a, b) => a - b)
    expect((high + 0.05) / (low + 0.05), pair.join(' on ')).toBeGreaterThan(4.5)
  }
})
