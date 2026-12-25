import meta from '../../../demo/data/meta.json'
import { createAdapter } from './replay.js'

// One chunk per person, fetched from this origin when they are chosen.
const recordings = import.meta.glob('../../../demo/data/person-*.json', { import: 'default' })

export const adapter = createAdapter({
  recordedAt: meta.recordedAt,
  load: (id) => recordings[`../../../demo/data/person-${id}.json`]?.(),
})
