import { useCallback, useState, useSyncExternalStore } from 'react'
import { Mark } from './Mark.jsx'
import { Modules } from './Modules.jsx'
import { Quickstart } from './Quickstart.jsx'
import { Safety } from './Safety.jsx'
import { MarkedSheet, StoryStage, StoryText } from './Story.jsx'

const REPOSITORY = 'https://github.com/crystalknife/arc'

// Less motion, or a window too low for the scene (a phone on its side, a page zoomed in).
const still = window.matchMedia('(prefers-reduced-motion: reduce), (max-height: 520px)')
const onStill = (changed) => {
  still.addEventListener('change', changed)
  return () => still.removeEventListener('change', changed)
}

function Hero() {
  return (
    <>
      <h1>
        Your company already wrote{' '}
        <span className="h1-mark" data-text="the rules.">the rules.</span>{' '}
        <span className="h1-run">ARC makes them run.</span>
      </h1>
      <p className="hero-what">
        ARC turns a company&apos;s documents into step-by-step procedures that an AI agent can follow. Every rule keeps
        the sentence it came from, and a person approves what matters.
      </p>
      <p className="hero-links">
        <a className="button" href="/login">See the demo</a>
        <a className="link" href={REPOSITORY}>Code on GitHub</a>
      </p>
    </>
  )
}

export function Site() {
  const wantsStill = useSyncExternalStore(onStill, () => still.matches)
  const [failed, setFailed] = useState(false)
  const onFail = useCallback(() => setFailed(true), [])
  const isStill = wantsStill || failed

  return (
    <div className={isStill ? 'site is-still' : 'site'}>
      <a className="skip" href="#safety">Skip the story</a>
      <header className="top">
        <a className="brand" href="/" aria-label="ARC, front page"><Mark />ARC</a>
        <nav aria-label="On this page">
          <a href="#safety">Safety</a>
          <a href="#modules">Modules</a>
          <a href="#run">Run it</a>
        </nav>
      </header>
      <main>
        {isStill ? (
          <section className="still-hero"><div><Hero /></div><MarkedSheet /></section>
        ) : (
          <StoryStage onFail={onFail}><Hero /></StoryStage>
        )}
        <StoryText hidden={!isStill} />
        <Safety />
        <Modules still={isStill} />
        <Quickstart repository={REPOSITORY} />
      </main>
      <footer className="foot">
        <p className="brand"><Mark />ARC</p>
        <p>
          Open source under <a href={`${REPOSITORY}/blob/main/LICENSE`}>Apache-2.0</a>. Made by one maintainer,{' '}
          <a href="https://github.com/crystalknife">@crystalknife</a>.
        </p>
        <p><a href="/login">Demo</a> <a href={REPOSITORY}>GitHub</a> <a href={`${REPOSITORY}/blob/main/docs/PRODUCT.md`}>What ARC is for</a></p>
      </footer>
    </div>
  )
}
