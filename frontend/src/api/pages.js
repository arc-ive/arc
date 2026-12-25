import client from './client.js'

// The backend clamps `limit` to this (src/arc/api/pagination.py).
export const PAGE_SIZE = 100

/** One page of a list endpoint: `{ items, total, page, page_size }`. */
export async function getPage(url, { offset = 0, ...params } = {}) {
  const { data } = await client.get(url, {
    params: { ...params, limit: PAGE_SIZE, offset },
  })
  return data
}

/** Every item, for pickers and membership checks that must not miss one. */
export async function getAll(url) {
  const items = []
  let total = 0
  let offset = 0
  do {
    const page = await getPage(url, { offset })
    items.push(...page.items)
    total = page.total
    offset += PAGE_SIZE
  } while (offset < total)
  return items
}
