import { Link } from 'react-router-dom'
import meta from '../../../demo/data/meta.json'
import { AskArcPage } from '../../pages/tenant/AskArcPage.jsx'

export function AskPage() {
  if (meta.answers) return <AskArcPage questions={meta.questions} />
  return (
    <div className="flex flex-col gap-3">
      <h1 className="type-display-lg text-fg">Ask Arc</h1>
      <p className="measure type-prose text-fg-subtle">
        Answers are not recorded yet. The documents Arc answers from are all here.
      </p>
      <Link to="../knowledge" className="w-fit text-[14px] text-accent underline underline-offset-4">
        Open the Company Brain
      </Link>
    </div>
  )
}
