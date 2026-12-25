import { Ban, CheckCircle2, CircleHelp, Clock, ShieldAlert, XCircle } from 'lucide-react'
import { Badge } from '../../components/ui/Badge.jsx'

const STATUS_STYLE = {
  succeeded: { variant: 'success', icon: CheckCircle2, label: 'Succeeded' },
  // A company rule or a person saying no is an answer, not a failure.
  refused: { variant: 'neutral', icon: Ban, label: 'Refused' },
  needs_input: { variant: 'info', icon: CircleHelp, label: 'Has a question' },
  failed: { variant: 'danger', icon: XCircle, label: 'Failed' },
  denied: { variant: 'danger', icon: XCircle, label: 'Not allowed' },
  approval_required: { variant: 'warning', icon: ShieldAlert, label: 'Approval required' },
  max_steps_reached: { variant: 'neutral', icon: Clock, label: 'Max steps reached' },
}

export function StatusBadge({ status }) {
  const style = STATUS_STYLE[status] ?? { variant: 'neutral', icon: Clock, label: status ?? 'Unknown' }
  const Icon = style.icon
  return (
    <Badge variant={style.variant}>
      <span className="flex items-center gap-1">
        <Icon className="size-3" aria-hidden />
        {style.label}
      </span>
    </Badge>
  )
}
