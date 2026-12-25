import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { READ_ONLY_MESSAGE, REFUSED_EVENT } from './session.js'

/** The label on every page, and the one notice for any refused change. */
export function Banner() {
  const { pathname } = useLocation()
  const [refused, setRefused] = useState(0)

  useEffect(() => {
    const onRefused = () => setRefused((count) => count + 1)
    window.addEventListener(REFUSED_EVENT, onRefused)
    return () => window.removeEventListener(REFUSED_EVENT, onRefused)
  }, [])

  useEffect(() => {
    if (!refused) return undefined
    const timer = setTimeout(() => setRefused(0), 6000)
    return () => clearTimeout(timer)
  }, [refused])

  return (
    <div className="pointer-events-none fixed inset-x-0 bottom-0 z-[110] flex flex-col items-start gap-2 p-3">
      <div role="status">
        {refused > 0 && (
          <p className="pointer-events-auto rounded-lg border border-line-strong bg-fg px-4 py-2.5 text-[13.5px] text-surface shadow-overlay">
            {READ_ONLY_MESSAGE}
          </p>
        )}
      </div>
      <p className="pointer-events-auto flex flex-wrap items-center gap-x-3 rounded-full border border-line-strong bg-surface px-3.5 py-1.5 text-[12px] text-fg-muted shadow-raised">
        <span>Sample data · recorded · read-only</span>
        {pathname !== '/login' && (
          <Link to="/login" className="font-medium text-accent underline underline-offset-2">
            Switch person
          </Link>
        )}
      </p>
    </div>
  )
}
