import { useState } from 'react'

const { commands, needs } = __SITE_FACTS__.quickstart

export function Quickstart({ repository }) {
  const [copied, setCopied] = useState('')
  const copy = () =>
    navigator.clipboard.writeText(commands).then(
      () => setCopied('Copied'),
      () => setCopied('Your browser said no. Select the text instead.'),
    )
  return (
    <section id="run" className="run" aria-labelledby="run-title">
      <div className="run-text">
        <h2 id="run-title">Run it on your own machine</h2>
        <p>{needs} No AI key: until you add one, local stand-ins take the model&apos;s place and answer with placeholder text.</p>
        <p>
          Then open localhost:5173 and pick a demo person. It is open source under{' '}
          <a href={`${repository}/blob/main/LICENSE`}>Apache-2.0</a>. The{' '}
          <a href={`${repository}#quickstart`}>full quickstart</a> covers sample documents and real models.
        </p>
      </div>
      <div className="commands">
        <pre tabIndex={0} aria-label="Quickstart commands"><code>{commands}</code></pre>
        <button type="button" onClick={copy}>Copy</button>
        <p role="status">{copied}</p>
      </div>
      <div className="last">
        <h2>Or look around first</h2>
        <p>
          The demo is the real web app, playing back a recording with fictional companies. Pick a person, open anything,
          change nothing.
        </p>
        <a className="button" href="/login">Look around the demo</a>
      </div>
    </section>
  )
}
