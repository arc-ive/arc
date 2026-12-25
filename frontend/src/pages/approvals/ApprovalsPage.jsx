import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link, useParams } from 'react-router-dom'
import { useCapabilities } from '../../auth/capabilities.js'
import { useAuth } from '../../auth/useAuth.js'
import { listApprovals, decideApproval } from '../../api/endpoints/approvals.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage, toApiError } from '../../api/errors.js'
import { Skeleton } from '../../components/ui/Skeleton.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { Badge } from '../../components/ui/Badge.jsx'
import { ApprovalTimeline } from './ApprovalTimeline.jsx'
import { toolLabel, formatSummary } from '../../lib/approvals.js'
import { executeTool } from '../../api/endpoints/tools.js'
import { resumeRun } from '../../api/endpoints/skills.js'
import { resumeAgentRun } from '../../api/endpoints/agent.js'
import { runFailureReason } from '../../lib/agentRuns.js'
import { useDocumentTitle } from '../../lib/useDocumentTitle.js'
import { usePagedList } from '../../lib/usePagedList.js'
import { LoadMore } from '../../components/ui/LoadMore.jsx'
import { PERMISSIONS } from '../../auth/permissions.js'

/**
 * The decision queue.
 *
 * Recomposed as a queue rather than a stack of cards. Every request was
 * previously the same bordered box at the same weight, so a high-risk
 * action waiting on you looked exactly like one that was settled last
 * week — on a page whose entire purpose is "what needs me".
 *
 * Now the page opens by saying how many are waiting for you specifically
 * (four-eyes excluded), what is waiting sits at full weight with its
 * decision in reach, and what is settled recedes to a rule and a date.
 *
 * Risk leads within a row, because risk is the reason a decision is being
 * asked for at all.
 *
 * The page has two scopes (ADR-012). A holder of `approval:read` sees the
 * whole workspace and decides. A member without it sees only the requests
 * they raised, decides nothing, and comes here to spend an approval once
 * someone else has granted it — which is the only reason the page is
 * reachable to them at all.
 */

const RISK_TONE = { high: 'danger', medium: 'warning', low: 'neutral' }

const FILTERS = [
  { value: null, label: 'All' },
  { value: 'pending', label: 'pending' },
  { value: 'approved', label: 'approved' },
  { value: 'rejected', label: 'rejected' },
]

function ApprovalRow({ approval, onDecide, onRun, running, runError, result, viewerUserId, canDecide, canRun, pending }) {
  const isPending = approval.status === 'pending'

  // approvals.py:255 — the requester may NOT decide their own request.
  // Letting them click and collect a 403 is not a decision surface.
  const viewerIsRequester = approval.requester_user_id === viewerUserId
  const blockedByFourEyes = isPending && viewerIsRequester
  const decidable = isPending && canDecide && !viewerIsRequester
  // Single use: once `consumed_at` is set there is nothing left to spend.
  const runnable =
    canRun && viewerIsRequester && approval.status === 'approved' && !approval.consumed_at

  return (
    <li className="border-b border-line py-6">
      <div className="flex flex-col gap-5 lg:flex-row lg:items-start lg:justify-between lg:gap-10">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <h2
              className={
                isPending
                  ? 'text-[16px] font-medium text-fg'
                  : 'text-[15px] text-fg-subtle'
              }
            >
              {toolLabel(approval.tool_name)}
            </h2>
            <Badge
              variant={RISK_TONE[approval.risk_level] ?? 'neutral'}
              size="sm"
            >
              {approval.risk_level} risk
            </Badge>
            {!isPending && (
              <Badge
                variant={approval.status === 'approved' ? 'success' : 'neutral'}
                size="sm"
                dot
              >
                {approval.status}
              </Badge>
            )}
          </div>

          {approval.input_summary && (
            <p className="measure mt-2.5 break-words text-[13.5px] leading-relaxed text-fg-muted">
              {formatSummary(approval.input_summary)}
            </p>
          )}

          <div className="mt-4">
            <ApprovalTimeline
              approval={approval}
              viewerIsRequester={viewerIsRequester}
            />
          </div>
        </div>

        {/* An approved request is not finished — it is a licence the
            requester still has to use. Without somewhere to spend it, the
            approval is a dead end and the action never runs. */}
        {(runnable || runError || result) && (
          <div className="flex shrink-0 flex-col items-stretch gap-2 lg:w-56">
            {runnable && (
              <>
                <Button size="sm" onClick={() => onRun(approval)} disabled={running}>
                  {running ? 'Running…' : 'Run it now'}
                </Button>
                <p className="text-[11.5px] leading-relaxed text-fg-muted">
                  Runs the action exactly as it was approved. The arguments are
                  not re-entered.
                </p>
              </>
            )}
            {/* A rule saying no, or a question, is an answer and not a fault. */}
            {result?.status === 'refused' && (
              <p role="status" className="text-[12.5px] leading-relaxed text-fg">
                Refused by a rule: {result.reason}
              </p>
            )}
            {result?.status === 'needs_input' && (
              <p role="status" className="text-[12.5px] leading-relaxed text-fg">
                The agent has a question.{' '}
                <Link
                  to="../agents"
                  relative="path"
                  state={{ run: result }}
                  className="underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-indigo-400"
                >
                  Answer it
                </Link>
              </p>
            )}
            {runError && (
              <p role="alert" className="text-[11.5px] leading-relaxed text-danger">
                {runError}
              </p>
            )}
          </div>
        )}

        {/* Only a request that is actually waiting gets a decision column.
            A settled one is a record, and a record with two greyed-out
            buttons beside it reads as something you failed to do. */}
        {isPending && (
          <div className="flex shrink-0 flex-col items-stretch gap-2 lg:w-56">
            {decidable && (
              <>
                <div className="flex gap-2">
                  <Button
                    size="sm"
                    className="flex-1"
                    onClick={() => onDecide(approval.id, 'approve')}
                    disabled={pending}
                  >
                    Approve
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    className="flex-1"
                    onClick={() => onDecide(approval.id, 'reject')}
                    disabled={pending}
                  >
                    Reject
                  </Button>
                </div>
                <p className="text-[11.5px] leading-relaxed text-fg-muted">
                  Approving authorises this action. It does not run it.
                </p>
              </>
            )}

            {blockedByFourEyes && (
              <div className="border-l-2 border-line-strong pl-3">
                <p className="text-[12.5px] font-medium text-fg">
                  You requested this
                </p>
                <p className="mt-0.5 text-[11.5px] leading-relaxed text-fg-muted">
                  Someone else has to decide it. Arc does not let a person
                  approve their own request.
                </p>
              </div>
            )}

            {!canDecide && !viewerIsRequester && (
              <p className="text-[11.5px] leading-relaxed text-fg-muted">
                You don&apos;t have access to decide approvals.
              </p>
            )}
          </div>
        )}
      </div>
    </li>
  )
}

/**
 * Decision failures a reader can act on.
 *
 * The most likely one is the four-eyes rule (approvals.py:255), which the
 * row already prevents — but a stale list can still produce it.
 */
function decisionErrorMessage(error) {
  const api = toApiError(error)
  if (api.isForbidden) {
    return "That decision wasn't allowed. A request can't be decided by the person who made it."
  }
  if (api.isNetwork) return "Can't reach Arc. Check your connection and try again."
  return 'The decision could not be recorded. Try again.'
}

/**
 * One line saying what is waiting, in the reader's own scope.
 *
 * A self-scoped reader decides nothing, so "waiting on you" would be
 * false for them however few rows they have; what is true is that their
 * requests are waiting on somebody else.
 */
function headerSummary({ readsWholeTenant, waiting, waitingOnYou }) {
  if (!readsWholeTenant) {
    return waiting === 0
      ? 'Nothing of yours is waiting on a decision.'
      : `${waiting} of your requests waiting on someone else.`
  }
  if (waiting === 0) return 'Nothing is waiting on a decision.'
  // Unknown until every pending request is loaded.
  if (waitingOnYou === null) return `${waiting} waiting on a decision.`
  if (waitingOnYou === waiting) return `${waiting} waiting on you.`
  return `${waiting} waiting · ${waitingOnYou} you can decide.`
}

export function ApprovalsPage() {
  useDocumentTitle('Approvals')
  const { tenantId } = useParams()
  const { principal } = useAuth()
  const { can } = useCapabilities()
  const queryClient = useQueryClient()
  const [statusFilter, setStatusFilter] = useState(null)

  // ADR-012. `approval:read` is the TENANT-WIDE read. Without it a member
  // still reaches this page, and the endpoint returns only the requests
  // they raised themselves — narrowed in SQL, not here. Nothing on this
  // page decides what the reader may see; it only says which of the two
  // scopes they are in, so a short list reads as intentional.
  const readsWholeTenant = can('approval:read')
  const canDecide = can('approval:decide')

  const list = usePagedList({
    queryKey: queryKeys.approvalsList(tenantId, statusFilter),
    queryFn: (page) => listApprovals(tenantId, { status: statusFilter, ...page }),
    enabled: Boolean(tenantId),
  })
  const { data: approvals, isPending, isError, error } = list

  // The headline counts what is waiting whatever filter is on screen.
  const pendingList = usePagedList({
    queryKey: queryKeys.approvalsList(tenantId, 'pending'),
    queryFn: (page) => listApprovals(tenantId, { status: 'pending', ...page }),
    enabled: Boolean(tenantId),
  })

  const decideMutation = useMutation({
    mutationFn: ({ approvalId, decision }) =>
      decideApproval(tenantId, approvalId, decision),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.approvals(tenantId) })
    },
  })

  const handleDecide = (approvalId, decision) => {
    decideMutation.mutate({ approvalId, decision })
  }

  // Spending an approval. The client sends the approval alone: the exact
  // approved arguments live server-side and are re-checked against the
  // approval digest, so nothing here re-asserts what was approved.
  const runMutation = useMutation({
    mutationFn: async ({ approval }) => {
      // The approval says what waits for it: an agent run, a skill run or one tool call.
      if (!approval.agent_run_id && !approval.run_id) {
        return executeTool(tenantId, approval.tool_name, {}, approval.id)
      }
      const result = approval.agent_run_id
        ? await resumeAgentRun(tenantId, approval.agent_run_id)
        : await resumeRun(tenantId, approval.run_id)
      // A resume that did not finish is still a 200.
      if (result.status === 'approval_required') {
        throw new Error('A later step needs its own approval before the run can finish.')
      }
      if (!['succeeded', 'refused', 'needs_input'].includes(result.status)) {
        throw new Error(
          result.reason || (runFailureReason(result.error_kind) ?? 'The run did not finish.'),
        )
      }
      return result
    },
    // On failure too: the refusal may mean the row on screen is stale.
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.approvals(tenantId) })
    },
  })

  const handleRun = (approval) => runMutation.mutate({ approval })
  const canRun = (approval) => {
    if (approval.agent_run_id) return can(PERMISSIONS.AGENT_EXECUTE)
    return can(approval.run_id ? PERMISSIONS.SKILL_EXECUTE : PERMISSIONS.TOOL_EXECUTE)
  }

  const rows = approvals ?? []
  const waiting = pendingList.total
  // What is waiting on the reader is not the same as what is waiting:
  // their own requests are someone else's to decide.
  const waitingOnYou = pendingList.hasNextPage
    ? null
    : (pendingList.data ?? []).filter(
        (a) => canDecide && a.requester_user_id !== principal?.sub,
      ).length

  return (
    <div className="flex flex-col">
      <header>
        <h1 className="type-display-lg text-fg">
          {readsWholeTenant ? 'Approvals' : 'Your requests'}
        </h1>
        {waiting !== undefined && !pendingList.isError && (
          <p className="measure mt-2 text-[14px] text-fg-muted">
            {headerSummary({ readsWholeTenant, waiting, waitingOnYou })}
          </p>
        )}
        {/* Said once, at the top. A reader who cannot tell their list is
            scoped will read three rows as "my colleagues barely use
            this", which is a wrong conclusion the page can prevent. */}
        {!readsWholeTenant && (
          <p className="measure mt-1.5 text-[12.5px] leading-relaxed text-fg-muted">
            This is every approval you have asked for. Requests raised by
            other people in this workspace are not shown.
          </p>
        )}
      </header>

      <div className="mt-8 flex flex-wrap gap-1 border-b border-line pb-3">
        {FILTERS.map((f) => (
          <button
            key={f.value ?? 'all'}
            onClick={() => setStatusFilter(f.value)}
            aria-pressed={statusFilter === f.value}
            className={`rounded px-2.5 py-1 text-[13px] transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400 ${
              statusFilter === f.value
                ? 'text-fg underline decoration-fg-muted decoration-1 underline-offset-[6px]'
                : 'text-fg-muted hover:text-fg-subtle'
            }`}
          >
            {f.label}
          </button>
        ))}
      </div>

      {isPending && (
        <div className="mt-8 flex flex-col gap-7">
          {Array.from({ length: 3 }, (_, i) => (
            <div key={i} className="flex flex-col gap-2.5">
              <Skeleton className="h-5 w-56" />
              <Skeleton className="h-4 w-full max-w-lg" />
              <Skeleton className="h-3 w-40" />
            </div>
          ))}
        </div>
      )}

      {isError && (
        <div className="mt-8">
          <ErrorState message={errorMessage(error)} />
        </div>
      )}

      {decideMutation.isError && (
        <p
          role="alert"
          className="measure mt-6 border-l-2 border-danger pl-3 text-[13.5px] leading-relaxed text-danger"
        >
          {decisionErrorMessage(decideMutation.error)}
        </p>
      )}

      {!isPending && !isError && rows.length === 0 && (
        <p className="measure mt-8 type-prose text-fg-subtle">
          {statusFilter
            ? `No ${statusFilter} approvals`
            : readsWholeTenant
              ? 'No approval requests have been raised in this workspace yet. Arc asks for one when a skill reaches a tool classified high risk.'
              : 'You have not asked for an approval yet. Arc raises one for you when an action you take reaches a tool classified high risk.'}
        </p>
      )}

      {!isPending && !isError && rows.length > 0 && (
        <ul className="stagger mt-2 border-t border-line">
          {[...rows]
            .sort(
              (a, b) =>
                Number(b.status === 'pending') - Number(a.status === 'pending'),
            )
            .map((approval) => (
              <ApprovalRow
                key={approval.id}
                approval={approval}
                onDecide={handleDecide}
                onRun={handleRun}
                running={
                  runMutation.isPending &&
                  runMutation.variables?.approval?.id === approval.id
                }
                runError={
                  runMutation.isError &&
                  runMutation.variables?.approval?.id === approval.id
                    ? errorMessage(runMutation.error)
                    : null
                }
                result={
                  runMutation.variables?.approval?.id === approval.id ? runMutation.data : null
                }
                viewerUserId={principal?.sub}
                canDecide={canDecide}
                canRun={canRun(approval)}
                pending={decideMutation.isPending}
              />
            ))}
        </ul>
      )}
      <LoadMore list={list} />
    </div>
  )
}
