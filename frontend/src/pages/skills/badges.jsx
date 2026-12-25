import { Badge } from '../../components/ui/Badge.jsx'

const SKILL_STATUS = {
  active: ['success', 'Active'],
  paused: ['warning', 'Paused'],
  archived: ['neutral', 'Archived'],
}

/** Status, drafts and flags of one skill. Each badge says it in words. */
export function SkillBadges({ skill }) {
  const published = skill.published_version ?? skill.published?.version
  const draft = skill.draft_version ?? skill.draft?.version
  const [variant, label] = SKILL_STATUS[skill.status] ?? ['neutral', skill.status]
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      {published != null ? (
        <Badge variant={variant} size="sm">
          {label} · v{published}
        </Badge>
      ) : (
        <Badge size="sm">Not published</Badge>
      )}
      {draft != null && (
        <Badge variant="info" size="sm">
          Draft to review
        </Badge>
      )}
      {skill.needs_review && (
        <Badge variant="warning" size="sm">
          Needs review
        </Badge>
      )}
    </span>
  )
}

const RUN_STATUS = {
  succeeded: ['success', 'Succeeded'],
  // A company rule saying no is a normal result, so it is not coloured as a failure.
  refused: ['neutral', 'Refused by a rule'],
  failed: ['danger', 'Failed'],
  approval_required: ['warning', 'Waiting for approval'],
  denied: ['danger', 'Not allowed'],
}

export function RunBadge({ status }) {
  const [variant, label] = RUN_STATUS[status] ?? ['neutral', status]
  return <Badge variant={variant}>{label}</Badge>
}
