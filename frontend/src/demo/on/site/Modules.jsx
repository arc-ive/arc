import { useEffect, useRef, useState } from 'react'
import Core from 'smooothy'

const { modules } = __SITE_FACTS__

const counts = Object.entries(Object.groupBy(modules, (item) => item.status))
  .map(([status, items]) => `${items.length} ${status.toLowerCase()}`)
  .join(', ')

/** Smooothy moves the row; the folders hang from it and swing with its speed. */
function slide(row, onChange) {
  const cards = [...row.querySelectorAll('.folder')]
  const slider = new Core(row, {
    infinite: false,
    bounceLimit: 0.4,
    lerpFactor: 0.14,
    // The last folders fill the row instead of leaving it empty.
    setOffset: ({ itemWidth, wrapperWidth }) => Math.max(1, Math.floor(wrapperWidth / itemWidth + 0.05)) * itemWidth,
    onSlideChange: onChange,
    // One pixel of the hand is one pixel of the row.
    onResize: (core) => (core.config.dragSensitivity = 1 / core.viewport.itemWidth),
  })

  let swing = 0
  let before = slider.current
  let frame = 0
  const update = () => {
    slider.update()
    swing += ((slider.current - before) * 60 - swing) * 0.12
    before = slider.current
    const angle = Math.max(-7, Math.min(7, swing * -4)).toFixed(2)
    for (const card of cards) card.style.transform = `rotate(${angle}deg)`
    frame = requestAnimationFrame(update)
  }
  const seen = new IntersectionObserver(([entry]) => {
    cancelAnimationFrame(frame)
    if (entry.isIntersecting) frame = requestAnimationFrame(update)
  })
  seen.observe(row)
  return {
    slider,
    stop: () => {
      seen.disconnect()
      cancelAnimationFrame(frame)
      slider.destroy()
    },
  }
}

export function Modules({ still }) {
  const row = useRef(null)
  const moving = useRef(null)
  const [at, setAt] = useState(0)

  useEffect(() => {
    if (still) return undefined
    const { slider, stop } = slide(row.current, setAt)
    moving.current = slider
    return () => {
      moving.current = null
      stop()
    }
  }, [still])

  const step = (by) => {
    if (!moving.current) row.current.scrollBy({ left: by * row.current.firstElementChild.offsetWidth })
    else if (by > 0) moving.current.goToNext()
    else moving.current.goToPrev()
  }
  const onKeyDown = (event) => {
    const by = { ArrowRight: 1, ArrowLeft: -1 }[event.key]
    if (!by) return
    event.preventDefault()
    step(by)
  }

  return (
    <section id="modules" className="modules" aria-labelledby="modules-title">
      <div className="lead">
        <h2 id="modules-title">Thirteen modules, <span>not all built</span></h2>
        <p>
          Today: {counts}. The solid part of a folder is built, the dashed part is not. This list is read from the{' '}
          <a href="https://github.com/crystalknife/arc#the-13-modules">README</a>.
        </p>
      </div>
      <div className="arrows">
        <button type="button" aria-label="Previous module" onClick={() => step(-1)}>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12H4m7-7-7 7 7 7" /></svg>
        </button>
        <button type="button" aria-label="Next module" onClick={() => step(1)}>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h17m-7-7 7 7-7 7" /></svg>
        </button>
      </div>
      <div className="rail">
        <ul
          className={still ? 'row row-still' : 'row'}
          ref={row}
          tabIndex={0}
          role="group"
          aria-roledescription="slider"
          aria-label="Modules. Use the arrow keys to move."
          data-at={at}
          onKeyDown={onKeyDown}
        >
          {modules.map(({ number, name, status, works, missing }) => (
            <li key={number}>
              <article className="folder" data-status={status}>
                <div className="folder-built">
                  <p className="folder-top"><span>{number}</span> <span>{status}</span></p>
                  <h3>{name}</h3>
                  {works && <p>{works}</p>}
                </div>
                {missing && (
                  <div className="folder-missing">
                    <h4>Still missing</h4>
                    <p>{missing}</p>
                  </div>
                )}
              </article>
            </li>
          ))}
        </ul>
      </div>
    </section>
  )
}
