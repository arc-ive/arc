import { Fragment, useLayoutEffect, useRef } from 'react'
import { KINDS, REFUSAL, REQUESTS, STEPS, sentence } from './story.js'
import { startScene } from './scene.js'

/** A sentence cut where narrow screens break it. `ink` puts the marker under it. */
function Lines({ step, ink = false }) {
  return step.lines.map((line, i) => (
    <Fragment key={line}>
      {i > 0 && ' '}
      <span className="line">
        {ink && <i data-ink className="ink" />}
        <span>{line}</span>
      </span>
    </Fragment>
  ))
}

function Sheet({ children, ...rest }) {
  return (
    <div className="sheet" {...rest}>
      <p className="sheet-title">Refund policy</p>
      <p className="sheet-plain">We want people to keep what they buy because they like it.</p>
      {children}
      <p className="sheet-plain sheet-last">Be kind. Most people had a bad day before they wrote to us.</p>
    </div>
  )
}

function Ticket({ request, children, ...rest }) {
  return (
    <div className="ticket" {...rest}>
      <p className="ticket-order">Order {request.order}</p>
      <p>{request.amount}</p>
      <p>Delivered {request.delivered}</p>
      {children}
    </div>
  )
}

/** Drawn as long as the page is open; the text of the story is in StoryText. */
export function StoryStage({ children, onFail }) {
  const section = useRef(null)

  useLayoutEffect(() => {
    try {
      return startScene(section.current)
    } catch (error) {
      console.warn('The animation could not start, showing the still version.', error)
      onFail()
      return undefined
    }
  }, [onFail])

  return (
    <section className="story" ref={section} aria-label="What ARC does">
      <div className="story-hero" data-part="hero">
        {children}
      </div>
      <div className="stage" data-part="stage" data-act="hero" data-past="hero" aria-hidden="true">
        {['check', 'decide', 'approval', 'tool', 'next', 'refuse'].map((name) => (
          <div key={name} className={`field field-${name}`} />
        ))}
        <div className="stage-in">
          <div className="caps">
            <div className="cap cap-mark">
              <p>ARC marks the rules.</p>
              <ul className="legend">
                {Object.entries(KINDS).map(([kind, { name, means }]) => (
                  <li key={kind} data-kind={kind}>
                    <b>{name}</b> <span>{means}</span>
                  </li>
                ))}
              </ul>
            </div>
            <div className="cap cap-build">
              <p>Each rule becomes a step.</p>
              <small>The step keeps its sentence, so a person can check one against the other.</small>
            </div>
            <div className="cap cap-arrive"><p>A request comes in.</p></div>
            <div className="cap cap-check cap-ink"><p>The date is fine.</p></div>
            <div className="cap cap-decide cap-ink"><p>The amount needs a manager.</p></div>
            <div className="cap cap-wait cap-ink">
              <p>So it stops, and waits.</p>
              <small><code>approval_required</code></small>
            </div>
            <div className="cap cap-stamp cap-ink"><p>The manager says yes.</p></div>
            <div className="cap cap-tool cap-ink">
              <p>Finance is told.</p>
              <small><code>succeeded</code></small>
            </div>
            <div className="cap cap-next"><p>The next one is late.</p></div>
            <div className="cap cap-refuse cap-ink">
              <p>Refused, and here is why.</p>
              <small><code>refused</code> {REFUSAL}</small>
            </div>
          </div>

          <div className="plane" data-part="plane">
            <Sheet data-part="sheet">
              {STEPS.map((step) => (
                <p key={step.kind} className="slot" data-part="slot">
                  <Lines step={step} />
                </p>
              ))}
            </Sheet>
            <div className="stack" data-part="stack">
              {STEPS.map((step) => (
                <div key={step.kind} className="step" data-kind={step.kind} data-part="step">
                  <div className="step-body" data-part="body">
                    <b className="step-kind">{KINDS[step.kind].name}</b>
                    <p className="step-rule">{step.rule}</p>
                    <p className="step-result">{step.result}</p>
                  </div>
                  <p className="strip" data-part="strip">
                    <Lines step={step} ink />
                  </p>
                  {step.kind === 'approval' && <span className="stamp">Approved</span>}
                </div>
              ))}
            </div>
            {REQUESTS.map((request, i) => (
              <Ticket key={request.order} request={request} data-part="ticket">
                {i === 1 && <span className="stamp stamp-no">Refused</span>}
              </Ticket>
            ))}
            <svg className="pen" data-part="pen" data-ink="0" viewBox="0 0 150 190">
              <path className="pen-tip" d="M2 6 18 0l15 24-14 9z" />
              <path className="pen-neck" d="m15 32 19-12 17 17-20 15z" />
              <path className="pen-body" d="m29 51 24-17 92 128c5 7 3 15-4 20s-16 4-21-3z" />
              <path className="pen-tip" d="m44 72 24-17 9 12-24 17z" />
            </svg>
          </div>
        </div>
      </div>
    </section>
  )
}

function Marked({ step }) {
  return (
    <mark data-kind={step.kind}>
      <Lines step={step} />
    </mark>
  )
}

export function MarkedSheet() {
  return (
    <Sheet>
      {STEPS.map((step) => (
        <p key={step.kind} className="slot"><Marked step={step} /></p>
      ))}
    </Sheet>
  )
}

/** The whole story without movement: what a screen reader reads, and what is shown when motion is off. */
export function StoryText({ hidden }) {
  const [first, late] = REQUESTS
  return (
    <section className={hidden ? 'sr-only' : 'still'} aria-labelledby="story-title">
      <h2 id="story-title">From a policy to a procedure</h2>
      {/* When it is shown, the marked sheet is already next to the title of the page. */}
      {hidden && <MarkedSheet />}
      <div className="still-part still-build">
        <h3>ARC marks the rules. Each one becomes a step that keeps its sentence.</h3>
        <ol className="still-steps">
          {STEPS.map((step) => (
            <li key={step.kind} data-kind={step.kind}>
              <b className="step-kind">{KINDS[step.kind].name}</b>
              <span className="still-means">{KINDS[step.kind].means}</span>
              <Marked step={step} />
              <code className="step-rule">{step.rule}</code>
            </li>
          ))}
        </ol>
      </div>
      <div className="still-part still-run">
        <h3>A request runs down the steps and waits for a person.</h3>
        <Ticket request={first} />
        <ol className="still-log">
          {STEPS.map((step) => (
            <li key={step.kind} data-kind={step.kind}><b>{KINDS[step.kind].name}</b> {step.result}</li>
          ))}
        </ol>
        <p>While it waits, the status is <code>approval_required</code>. At the end it is <code>succeeded</code>.</p>
      </div>
      <div className="still-part still-refused">
        <h3>A request that breaks a rule is refused, with the sentence that says why.</h3>
        <Ticket request={late} />
        <div className="still-reason">
          <p>{REFUSAL}</p>
          <p>The status is <code>refused</code>.</p>
          <p>The policy says: <q>{sentence(STEPS[0])}</q></p>
        </div>
      </div>
    </section>
  )
}
