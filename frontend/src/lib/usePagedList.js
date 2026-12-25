import { useEffect } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'

/**
 * A "load more" list over a limit/offset endpoint.
 *
 * `data` is every item loaded so far and `total` is the server's count.
 * `loadAll` fetches the remaining pages, for views that filter or group on
 * the client and would otherwise silently miss entries.
 */
export function usePagedList({ queryKey, queryFn, enabled = true, loadAll = false, refetchInterval }) {
  const query = useInfiniteQuery({
    // Suffixed so it never shares a cache entry with a plain query.
    queryKey: [...queryKey, 'paged'],
    queryFn: ({ pageParam }) => queryFn({ offset: pageParam }),
    initialPageParam: 0,
    // Offsets come from the page number, not from `items.length`: a server
    // that filters after slicing returns short pages.
    getNextPageParam: (last) => {
      const next = last.page * last.page_size
      return next < last.total ? next : undefined
    },
    enabled,
    refetchInterval,
  })

  const { hasNextPage, isFetching, isFetchNextPageError, fetchNextPage } = query

  useEffect(() => {
    if (loadAll && hasNextPage && !isFetching && !isFetchNextPageError) fetchNextPage()
  }, [loadAll, hasNextPage, isFetching, isFetchNextPageError, fetchNextPage])

  const pages = query.data?.pages
  // Keyed, because rows created between two fetches shift the offsets and
  // would repeat an entry.
  const data =
    pages && [
      ...new Map(
        pages.flatMap((page) => page.items).map((item) => [item.id ?? item.name, item]),
      ).values(),
    ]

  return {
    ...query,
    data,
    total: pages?.[pages.length - 1].total,
    // A failed "load more" keeps what is on screen; LoadMore reports it.
    isError: query.isError && !isFetchNextPageError,
  }
}
