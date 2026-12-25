import { useState } from 'react'

function Isolation() {
  const companies = ['Acme Technologies', 'Nova Systems']
  const files = [
    ['Leave policy', 0], ['Price list', 1], ['Benefits', 0], ['Travel rules', 1],
    ['Support hours', 1], ['IT and security', 0], ['Welcome guide', 1], ['Service catalogue', 0],
  ]
  const [company, setCompany] = useState(0)
  return (
    <div className="cell cell-isolation">
      <h3>Show one company another company&apos;s documents</h3>
      <fieldset className="choice">
        <legend>You are signed in at</legend>
        {companies.map((name, i) => (
          <label key={name}>
            <input type="radio" name="company" checked={company === i} onChange={() => setCompany(i)} />
            <span>{name}</span>
          </label>
        ))}
      </fieldset>
      <ul className="shelf" aria-label={`Documents found for ${companies[company]}`}>
        {files.map(([name, owner]) => (
          <li key={name} aria-hidden={owner !== company}>
            <span className={owner === company ? 'file' : 'file file-gone'}>{name}</span>
          </li>
        ))}
      </ul>
      <p>
        Every query asks for one company only, and Postgres checks it again. The server takes the company from your
        membership, never from the request. So the other files are not hidden from you. They are never found.
      </p>
    </div>
  )
}

const APPROVAL = {
  waiting: 'Asha asked for this refund. It waits for a yes.',
  self: 'Not possible. Asha asked for it, so someone else has to decide.',
  approved: 'Approved, for exactly this amount and this order.',
  used: 'Sent. That used the approval up.',
  again: 'Stopped. This approval was already used.',
}

function Approval() {
  const [state, setState] = useState('waiting')
  const open = state === 'waiting' || state === 'self'
  return (
    <div className="cell cell-approval">
      <h3>Let you approve your own request</h3>
      <div className="slip">
        <p className="slip-title">Refund 14,500 for order 1042</p>
        <p role="status">{APPROVAL[state]}</p>
        <dl>
          <dt>Asked by</dt><dd>Asha</dd>
          <dt>Decided by</dt><dd>{open ? 'Nobody yet' : 'Ravi'}</dd>
          <dt>Good for</dt><dd>{open ? 'Nothing yet' : state === 'approved' ? 'One use' : 'Nothing more'}</dd>
        </dl>
        <span className={open ? 'stamp' : 'stamp stamp-on'} aria-hidden="true">Approved</span>
      </div>
      <div className="acts">
        {open && <button type="button" onClick={() => setState('self')}>Approve as Asha</button>}
        {open && <button type="button" onClick={() => setState('approved')}>Approve as Ravi</button>}
        {!open && (
          <button type="button" onClick={() => setState(state === 'approved' ? 'used' : 'again')}>
            {state === 'approved' ? 'Send it' : 'Send it again'}
          </button>
        )}
        {!open && <button type="button" className="quiet" onClick={() => setState('waiting')}>Start over</button>}
      </div>
    </div>
  )
}

const LETTER = [
  'Hello, this is ', ['Meera Nair', 'PERSON'], '. My kettle arrived cracked. Please call me on ',
  ['+44 20 7946 0958', 'PHONE_NUMBER'], ' or write to ', ['meera@example.com', 'EMAIL_ADDRESS'], '.',
]

function Masking() {
  const [stored, setStored] = useState(false)
  return (
    <div className="cell cell-masking">
      <h3>Store a customer&apos;s name and number as they were written</h3>
      <p className={stored ? 'letter is-stored' : 'letter'}>
        {LETTER.map((part) =>
          typeof part === 'string' ? part : (
            <span key={part[1]} className="secret">
              <span aria-hidden={stored}>{part[0]}</span>
              <span className="bar" aria-hidden={!stored}>{`<${part[1]}>`}</span>
            </span>
          ),
        )}
      </p>
      <div className="acts">
        <button type="button" aria-pressed={stored} onClick={() => setStored(!stored)}>
          {stored ? 'Show what was sent' : 'Show what ARC stores'}
        </button>
      </div>
      <p>
        No filter is perfect: this one found 79 of 80 names in our test. If masking itself fails, nothing is stored.
      </p>
    </div>
  )
}

const QUESTIONS = [
  {
    ask: 'How many days of annual leave do I get?',
    answer: '26 days, plus UK public holidays.',
    quote: 'Every permanent employee receives 26 days of paid annual leave per year',
    source: 'Leave Policy',
  },
  { ask: 'What were sales in Portugal?', answer: 'Nothing in your Company Brain covers this yet.' },
]

function Sources() {
  const [chosen, setChosen] = useState(0)
  const { answer, quote, source } = QUESTIONS[chosen]
  return (
    <div className="cell cell-sources">
      <h3>Answer without showing where it read that</h3>
      <div className="acts">
        {QUESTIONS.map(({ ask }, i) => (
          <button key={ask} type="button" aria-pressed={chosen === i} onClick={() => setChosen(i)}>{ask}</button>
        ))}
      </div>
      <div className="answer" role="status">
        <p className="answer-text" key={answer}>{answer}</p>
        {quote ? (
          <p className="answer-source"><q>{quote}</q> <cite>{source}</cite></p>
        ) : (
          <p className="answer-source">No document matched, so no model was asked.</p>
        )}
      </div>
    </div>
  )
}

export function Safety() {
  return (
    <section id="safety" className="safety" aria-labelledby="safety-title">
      <div className="lead">
        <h2 id="safety-title">What ARC will not do</h2>
        <p>Try each one. These are small models of the real checks, with invented people and orders.</p>
      </div>
      <div className="cells">
        <Isolation />
        <Approval />
        <Masking />
        <Sources />
      </div>
    </section>
  )
}
