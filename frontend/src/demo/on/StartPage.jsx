import { useLocation } from 'react-router-dom'
import { ArrowUpRight } from 'lucide-react'
import people from '../../../demo/people.json'
import { choosePerson, currentPerson } from './session.js'

const QUICKSTART = 'https://github.com/crystalknife/arc#quickstart'

/** Takes the place of the sign-in page: the same composition, with a choice of person instead. */
export function StartPage() {
  const location = useLocation()

  const enter = (id) => {
    choosePerson(id)
    // A full load, so nothing the previous person fetched survives the switch.
    window.location.assign(location.state?.from?.pathname || '/app')
  }

  return (
    <div className="min-h-dvh bg-canvas px-6 py-12 sm:px-10">
      <div className="mx-auto grid min-h-[calc(100dvh-10rem)] w-full max-w-5xl items-center gap-x-20 gap-y-12 lg:grid-cols-2">
        <div className="min-w-0">
          <p className="type-display-lg leading-none text-fg">Arc</p>
          <p className="mt-3 text-[15px] text-fg-muted">
            Answers from your company&apos;s own knowledge.
          </p>
          <p className="measure-tight mt-8 text-[13.5px] leading-relaxed text-fg-muted">
            Arc is a company brain: it turns a company&apos;s documents into cited answers and
            skills that agents can run, inside tenant, permission and approval boundaries.
          </p>
          <p className="measure-tight mt-3 text-[13.5px] leading-relaxed text-fg-muted">
            This is a recording of the real app with fictional companies. You can look around,
            but nothing can be changed.
          </p>
          <a
            href={QUICKSTART}
            rel="noreferrer"
            className="mt-5 inline-flex items-center gap-1 text-[13.5px] font-medium text-accent underline underline-offset-4"
          >
            Run the real product on your machine
            <ArrowUpRight className="size-3.5" aria-hidden />
          </a>
        </div>

        <div className="min-w-0">
          <h1 className="type-label border-t border-fg pt-6 text-fg-muted">Choose who to be</h1>
          <ul className="mt-4 border-t border-line">
            {people.map((person) => (
              <li key={person.id}>
                <button
                  type="button"
                  onClick={() => enter(person.id)}
                  aria-current={currentPerson() === person.id ? 'true' : undefined}
                  className="flex w-full flex-col gap-1 border-b border-line px-1 py-4 text-left transition-colors duration-150 hover:bg-surface-sunk/60 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-primary"
                >
                  <span className="text-[15px] font-medium text-fg">{person.title}</span>
                  <span className="text-[13px] text-fg-muted">{person.description}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </div>
  )
}
