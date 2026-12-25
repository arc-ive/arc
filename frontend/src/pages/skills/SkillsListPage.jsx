import { Link, useNavigate, useParams } from 'react-router-dom'
import { Workflow } from 'lucide-react'
import { listSkills } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { useCapabilities } from '../../auth/capabilities.js'
import { PERMISSIONS } from '../../auth/permissions.js'
import { Section } from '../../components/layout/Section.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { EmptyState } from '../../components/ui/EmptyState.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { PageHeader } from '../../components/ui/PageHeader.jsx'
import { SkeletonText } from '../../components/ui/Skeleton.jsx'
import { relativeTime } from '../../lib/format.js'
import { humanize } from '../../lib/skillWords.js'
import { usePagedList } from '../../lib/usePagedList.js'
import { SkillBadges } from './badges.jsx'
import { ConflictsSection } from './ConflictsSection.jsx'

function SkillGroup({ title, skills }) {
  if (!skills.length) return null
  return (
    <Section title={`${title} · ${skills.length}`}>
      <ul className="border-t border-line">
        {skills.map((skill) => (
          <li key={skill.id} className="border-b border-line">
            <Link
              to={skill.id}
              className="flex flex-col gap-1.5 py-4 hover:bg-surface-sunk/70 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-primary"
            >
              <span className="flex flex-wrap items-center justify-between gap-x-6 gap-y-1.5">
                <span className="min-w-0 text-[16px] font-semibold break-words text-fg">
                  {skill.name}
                </span>
                <SkillBadges skill={skill} />
              </span>
              <span className="line-clamp-2 text-[13.5px] break-words text-fg-subtle">
                {skill.needs_review?.reason ?? skill.purpose}
              </span>
              <span className="text-[12.5px] text-fg-muted">
                {skill.tools.length
                  ? `Tools: ${skill.tools.map(humanize).join(', ')}`
                  : 'No tools'}
                {' · '}Changed {relativeTime(skill.updated_at)}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </Section>
  )
}

export function SkillsListPage() {
  const { tenantId } = useParams()
  const { can } = useCapabilities()
  const navigate = useNavigate()
  const list = usePagedList({
    queryKey: queryKeys.skills(tenantId),
    queryFn: (page) => listSkills(tenantId, page),
    // Grouped here, so every skill is needed.
    loadAll: true,
  })
  const skills = list.data ?? []
  const attention = skills.filter((s) => s.draft_version != null || s.needs_review)
  const published = skills.filter((s) => s.published_version != null)
  const other = skills.filter((s) => s.published_version == null && s.draft_version == null)
  const knowledge = `/app/t/${encodeURIComponent(tenantId)}/knowledge`

  const write = can(PERMISSIONS.SKILL_CREATE) && (
    <Button onClick={() => navigate('new')}>Write a procedure</Button>
  )

  return (
    <div className="flex flex-col gap-8">
      <PageHeader
        title="Skills"
        description="Procedures ARC can run. Nothing runs until a person has published it."
        actions={write}
      />
      {list.isPending && <SkeletonText lines={6} />}
      {list.isError && (
        <ErrorState
          title="Could not load skills"
          message={errorMessage(list.error)}
          onRetry={() => list.refetch()}
          error={list.error}
        />
      )}
      {list.data && skills.length === 0 && (
        <EmptyState
          icon={Workflow}
          title="No procedures yet"
          description="Choose documents in the Company Brain and ARC drafts procedures from them, or write one yourself."
          action={
            <div className="flex flex-wrap justify-center gap-2">
              <Button variant="secondary" onClick={() => navigate(knowledge)}>
                Choose documents
              </Button>
              {write}
            </div>
          }
        />
      )}
      <SkillGroup title="Needs a person" skills={attention} />
      <ConflictsSection />
      <SkillGroup title="Published" skills={published} />
      <SkillGroup title="Not published" skills={other} />
    </div>
  )
}
