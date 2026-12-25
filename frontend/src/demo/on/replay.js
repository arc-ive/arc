import { AxiosError } from 'axios'
import { requestKey } from '../requestKey.js'
import { shiftTimes } from '../shiftTimes.js'
import {
  NO_SEARCH_MESSAGE,
  READ_ONLY_MESSAGE,
  REFUSED_EVENT,
  UNLISTED_MESSAGE,
  choosePerson,
  currentPerson,
} from './session.js'

/** An axios adapter that answers from one person's recording. Nothing leaves the browser. */
export function createAdapter({ load, recordedAt }) {
  return async function replay(config) {
    const respond = (status, data) => {
      const response = { data, status, statusText: '', headers: {}, config, request: {} }
      if (status < 400) return response
      throw new AxiosError(data?.detail, 'ERR_BAD_REQUEST', config, {}, response)
    }
    const method = config.method.toLowerCase()
    const key = requestKey(config.url, config.params)

    if (method === 'post' && key === '/auth/logout') {
      choosePerson(null)
      return respond(200, {})
    }

    const person = currentPerson()
    const recording = person ? await load(person) : null
    if (!recording) return respond(401, { detail: 'Choose who to be first.' })

    if (method === 'post' && key.endsWith('/intelligence/query')) {
      const { query, source_type: source } = JSON.parse(config.data)
      const answer = !source && recording.answers?.[`${key} ${query}`]
      return answer
        ? respond(200, shiftTimes(answer, recordedAt))
        : respond(405, { detail: UNLISTED_MESSAGE })
    }

    if (method !== 'get') {
      window.dispatchEvent(new CustomEvent(REFUSED_EVENT))
      return respond(405, { detail: READ_ONLY_MESSAGE })
    }

    const hit = recording.responses[key]
    if (hit) return respond(hit.status, shiftTimes(hit.data, recordedAt))
    if (key.includes('/knowledge/search?')) return respond(405, { detail: NO_SEARCH_MESSAGE })
    // The recorder's check reads this line, so a page without a recording fails it.
    console.warn(`demo: not recorded ${key}`)
    return respond(404, { detail: 'Not found' })
  }
}
