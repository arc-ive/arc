import { useParams } from 'react-router-dom'
import { useQueries } from '@tanstack/react-query'
import { getKnowledgeDocument } from '../../api/endpoints/knowledge.js'
import { queryKeys } from '../../api/queryKeys.js'
import { documentTitle } from '../../lib/knowledge.js'

/** Titles of the documents that are quoted, by id. */
export function useDocumentTitles(ids) {
  const { tenantId } = useParams()
  const unique = [...new Set(ids)].sort()
  const results = useQueries({
    queries: unique.map((id) => ({
      queryKey: queryKeys.knowledgeDocument(tenantId, id),
      queryFn: () => getKnowledgeDocument(tenantId, id),
      staleTime: 60000,
    })),
  })
  return Object.fromEntries(
    unique.map((id, i) => {
      const { data, isError } = results[i]
      return [id, data ? documentTitle(data) : isError ? 'Document you cannot open' : 'Document']
    }),
  )
}
