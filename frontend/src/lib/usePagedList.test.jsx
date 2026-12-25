import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import client from '../api/client.js'
import { getAll, getPage, PAGE_SIZE } from '../api/pages.js'
import { usePagedList } from './usePagedList.js'
import { LoadMore } from '../components/ui/LoadMore.jsx'

vi.mock('../api/client.js', () => ({ default: { get: vi.fn() } }))

const TOTAL = PAGE_SIZE + 1

// Behaves like the backend: slices by offset, counts everything.
beforeEach(() => {
  client.get.mockReset()
  client.get.mockImplementation((_url, { params: { offset, limit } }) =>
    Promise.resolve({
      data: {
        items: Array.from({ length: Math.min(limit, TOTAL - offset) }, (_, i) => ({
          id: offset + i,
        })),
        total: TOTAL,
        page: offset / limit + 1,
        page_size: limit,
      },
    }),
  )
})

function List({ loadAll }) {
  const list = usePagedList({
    queryKey: ['things'],
    queryFn: (page) => getPage('/things', page),
    loadAll,
  })
  return (
    <>
      <p>loaded {list.data?.length ?? 0}</p>
      <LoadMore list={list} />
    </>
  )
}

const renderList = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <List {...props} />
    </QueryClientProvider>,
  )

describe('paged lists', () => {
  it('getAll returns entries past the first page', async () => {
    await expect(getAll('/things')).resolves.toHaveLength(TOTAL)
  })

  it('loads the next page on request', async () => {
    const user = userEvent.setup()
    renderList()

    await screen.findByText(`loaded ${PAGE_SIZE}`)
    expect(screen.getByText(`Showing ${PAGE_SIZE} of ${TOTAL}`)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Load more' }))

    expect(await screen.findByText(`loaded ${TOTAL}`)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument()
  })

  it('loads every page unprompted with loadAll', async () => {
    renderList({ loadAll: true })

    expect(await screen.findByText(`loaded ${TOTAL}`)).toBeInTheDocument()
  })
})
