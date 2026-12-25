import { Button } from './Button.jsx'
import { InlineError } from './InlineError.jsx'

/** The footer of a `usePagedList` list. Renders nothing once all is shown. */
export function LoadMore({ list }) {
  if (!list.hasNextPage) return null

  return (
    <div className="mt-5 flex flex-wrap items-center gap-3">
      <Button
        variant="secondary"
        size="sm"
        onClick={() => list.fetchNextPage()}
        isLoading={list.isFetchingNextPage}
        loadingText="Loading…"
      >
        Load more
      </Button>
      <span className="text-[12.5px] text-fg-muted">
        Showing {list.data.length} of {list.total}
      </span>
      {list.isFetchNextPageError && <InlineError>Could not load more. Try again.</InlineError>}
    </div>
  )
}
