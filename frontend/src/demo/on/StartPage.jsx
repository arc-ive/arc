import { useLocation } from 'react-router-dom'
import people from '../../../demo/people.json'
import { choosePerson, currentPerson } from './session.js'
import { Mark } from './site/Mark.jsx'
import './start.css'

/** Takes the place of the sign-in page. It belongs to the front page: the same field, paper and type. */
export function StartPage() {
  const location = useLocation()

  const enter = (id) => {
    choosePerson(id)
    // A full load, so nothing the previous person fetched survives the switch.
    window.location.assign(location.state?.from?.pathname || '/app')
  }

  return (
    <main className="start">
      <div className="start-field">
        <a className="start-brand" href="/"><Mark />ARC</a>
        <div>
          <h1>Choose who to be</h1>
          <p>
            This is the real web app, playing back a recording with fictional companies. Look anywhere, change nothing.
            What you can see depends on who you are.
          </p>
        </div>
      </div>
      <ul className="start-people">
        {people.map((person) => (
          <li key={person.id}>
            <button
              type="button"
              onClick={() => enter(person.id)}
              aria-current={currentPerson() === person.id ? 'true' : undefined}
            >
              <span className="start-title">{person.title}</span>
              <span>{person.description}</span>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h17m-7-7 7 7-7 7" /></svg>
            </button>
          </li>
        ))}
      </ul>
    </main>
  )
}
