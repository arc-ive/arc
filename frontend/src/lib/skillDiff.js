/** What a draft changes against the published version, step by step (matched by id). */

const stable = (value) =>
  JSON.stringify(value, (_, item) =>
    item && typeof item === 'object' && !Array.isArray(item)
      ? Object.fromEntries(Object.entries(item).sort(([a], [b]) => a.localeCompare(b)))
      : item,
  )

export function diffDefinitions(published, draft) {
  const before = new Map(published.steps.map((step) => [step.id, step]))
  const changes = {}
  for (const step of draft.steps) {
    const old = before.get(step.id)
    if (!old) changes[step.id] = { change: 'added' }
    else if (stable(old) !== stable(step)) changes[step.id] = { change: 'changed', old }
  }
  const kept = new Set(draft.steps.map((step) => step.id))
  const shared = (steps, other) => steps.filter((s) => other.has(s.id)).map((s) => s.id)
  const other = ['inputs', 'outputs', 'verify', 'allowed_roles']
  const labels = { inputs: 'inputs', outputs: 'outputs', verify: 'final checks', allowed_roles: 'who may run it' }
  return {
    changes,
    removed: published.steps.filter((step) => !kept.has(step.id)),
    reordered: stable(shared(published.steps, kept)) !== stable(shared(draft.steps, before)),
    other: other
      .filter((key) => stable(published[key] ?? null) !== stable(draft[key] ?? null))
      .map((key) => labels[key]),
  }
}
