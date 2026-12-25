/** ARC's sign on this site: four strokes, one for each kind of step. */
export function Mark() {
  return (
    <svg className="mark" viewBox="0 0 32 32" aria-hidden="true">
      <path className="mark-check" d="M5 6h20l2 3.5-2 1H5z" />
      <path className="mark-decide" d="M5 12h14l2 3.5-2 1H5z" />
      <path className="mark-approval" d="M5 18h18l2 3.5-2 1H5z" />
      <path className="mark-tool" d="M5 24h10l2 3.5-2 1H5z" />
    </svg>
  )
}
