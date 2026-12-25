const TIMESTAMP = /^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?$/
const DATE = /^\d{4}-\d\d-\d\d$/
const DAY = 24 * 60 * 60 * 1000

/**
 * Moves every timestamp and date forward by the whole days since the recording, so a
 * run recorded as "yesterday" still reads that way months later and the time
 * of day stays as recorded. Only values that are a time and nothing else
 * change: dates written inside documents are content.
 */
export function shiftTimes(value, recordedAt, now = Date.now()) {
  const offset = Math.floor((now - Date.parse(recordedAt)) / DAY) * DAY
  const shift = (item) => {
    if (typeof item === 'string' && TIMESTAMP.test(item)) {
      const zoned = /(Z|[+-]\d\d:?\d\d)$/.test(item) ? item : `${item}Z`
      return new Date(Date.parse(zoned) + offset).toISOString()
    }
    if (typeof item === 'string' && DATE.test(item)) {
      return new Date(Date.parse(item) + offset).toISOString().slice(0, 10)
    }
    if (Array.isArray(item)) return item.map(shift)
    if (item && typeof item === 'object') {
      return Object.fromEntries(Object.entries(item).map(([k, v]) => [k, shift(v)]))
    }
    return item
  }
  return offset > 0 ? shift(value) : value
}
