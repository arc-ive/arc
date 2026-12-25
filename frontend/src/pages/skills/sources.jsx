import { Link, useParams } from 'react-router-dom'

export function DocumentLink({ documentId, children }) {
  const { tenantId } = useParams()
  return (
    <Link
      to={`/app/t/${encodeURIComponent(tenantId)}/knowledge/${encodeURIComponent(documentId)}`}
      className="rounded break-words underline underline-offset-2 hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400"
    >
      {children}
    </Link>
  )
}

/** The exact words a rule comes from. */
export function Quotes({ sources, titles }) {
  return sources.map((source, i) => (
    <figure key={i} className="border-l-2 border-primary/50 pl-3 [&+&]:mt-3">
      <blockquote className="text-[14px] leading-relaxed break-words whitespace-pre-wrap text-fg">
        “{source.quote}”
      </blockquote>
      <figcaption className="mt-1 text-[12.5px] text-fg-muted">
        <DocumentLink documentId={source.document_id}>
          {titles[source.document_id] ?? 'Document'}
        </DocumentLink>
      </figcaption>
    </figure>
  ))
}
