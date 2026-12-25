// The site's facts come from the README, so the site cannot claim more than the README does.
import { readFileSync } from 'node:fs'

const plain = (cell) => cell.replace(/\*\*|`/g, '').trim()

export function modulesIn(readme) {
  const section = readme.split('\n## The 13 modules')[1]?.split('\n## ')[0] ?? ''
  const modules = section
    .split(/\r?\n/)
    .filter((line) => /^\|\s*\d+\s*\|/.test(line))
    .map((line) => {
      const [number, name, status, works, missing] = line.split('|').slice(1, -1).map(plain)
      return { number: Number(number), name, status, works, missing }
    })
  if (modules.length !== 13) throw new Error(`README: expected 13 modules, found ${modules.length}`)
  return modules
}

export function quickstartIn(readme) {
  const section = readme.split('\n## Quickstart')[1] ?? ''
  const commands = section.match(/```bash\r?\n([\s\S]*?)```/)?.[1].trim().replaceAll('\r', '')
  const needs = section.match(/^Requires .+$/m)?.[0].trim()
  if (!commands || !needs) throw new Error('README: the quickstart is not where the site looks for it')
  return { commands, needs }
}

export function siteFacts() {
  const readme = readFileSync(new URL('../../README.md', import.meta.url), 'utf8')
  return { modules: modulesIn(readme), quickstart: quickstartIn(readme) }
}
