import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const mockListApprovals = vi.fn()
const mockDecideApproval = vi.fn()

const mockExecuteTool = vi.fn()
vi.mock('../../api/endpoints/tools.js', () => ({
  executeTool: (...args) => mockExecuteTool(...args),
}))

// Only the resume calls reach the client, so their URL and body are asserted.
const mockPost = vi.fn()
vi.mock('../../api/client.js', () => ({
  default: { post: (...args) => mockPost(...args) },
}))

vi.mock('../../api/endpoints/approvals.js', () => ({
  listApprovals: async (...args) => {
    const result = await mockListApprovals(...args)
    // An array is a whole list; an object is a page with its own total.
    if (!Array.isArray(result)) return result
    return { items: result, total: result.length, page: 1, page_size: 100 }
  },
  decideApproval: (...args) => mockDecideApproval(...args),
}))

const mockUseAuth = vi.fn()
vi.mock('../../auth/useAuth.js', () => ({
  useAuth: (...args) => mockUseAuth(...args),
}))

const mockCan = vi.fn()
vi.mock('../../auth/capabilities.js', () => ({
  useCapabilities: () => ({ can: mockCan, role: 'company_administrator' }),
}))

import { ApprovalsPage } from './ApprovalsPage.jsx'
import { queryKeys } from '../../api/queryKeys.js'

function renderWithProviders() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={['/app/t/t-123/approvals']}>
        <Routes>
          <Route path="/app/t/:tenantId/approvals" element={<ApprovalsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

// Mirrors the reported reproduction: three approvals, none pending.
const MOCK_APPROVALS = [
  {
    id: 'ap-approved',
    tool_name: 'check_service_health',
    tool_version: '1',
    status: 'approved',
    risk_level: 'low',
    requester_user_id: 'user-1',
    created_at: '2026-09-01T10:00:00Z',
  },
  {
    id: 'ap-rejected',
    tool_name: 'send_notification',
    tool_version: '1',
    status: 'rejected',
    risk_level: 'medium',
    requester_user_id: 'user-2',
    created_at: '2026-09-02T10:00:00Z',
  },
  {
    id: 'ap-expired',
    tool_name: 'rotate_credentials',
    tool_version: '2',
    status: 'expired',
    risk_level: 'high',
    requester_user_id: 'user-3',
    created_at: '2026-09-03T10:00:00Z',
  },
]

describe('ApprovalsPage status filter', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockUseAuth.mockReturnValue({ principal: { sub: 'user-1' } })
    mockCan.mockReturnValue(true)
    // Filtering is server-side: the mock honours the status argument the
    // same way the API does, so a stale cache entry is observable.
    mockListApprovals.mockImplementation((_tenantId, { status } = {}) =>
      Promise.resolve(
        status ? MOCK_APPROVALS.filter((a) => a.status === status) : MOCK_APPROVALS,
      ),
    )
  })

  it('includes the status filter in the query key', () => {
    // Regression guard: the key must change with the filter,
    // otherwise React Query serves the previous status from cache.
    expect(queryKeys.approvalsList('t-123', null)).not.toEqual(
      queryKeys.approvalsList('t-123', 'pending'),
    )
    expect(queryKeys.approvalsList('t-123', 'pending')).toContain('pending')
  })

  it('keeps the unfiltered key as a prefix so a decision invalidates every filter', () => {
    const prefix = queryKeys.approvals('t-123')
    for (const status of [null, 'pending', 'approved', 'rejected']) {
      const key = queryKeys.approvalsList('t-123', status)
      expect(key.slice(0, prefix.length)).toEqual(prefix)
    }
  })

  it('refetches with the selected status instead of serving the cached list', async () => {
    const user = userEvent.setup()
    renderWithProviders()

    expect(await screen.findByText('Check service health')).toBeInTheDocument()
    // The second call is the headline's own count of what is pending.
    expect(mockListApprovals).toHaveBeenCalledTimes(2)
    expect(mockListApprovals).toHaveBeenCalledWith('t-123', { status: null, offset: 0 })

    await user.click(screen.getByRole('button', { name: 'pending' }))

    // The bug: no second call was ever issued for the whole page lifetime.
    await waitFor(() => expect(mockListApprovals).toHaveBeenCalledTimes(3))
    expect(mockListApprovals).toHaveBeenLastCalledWith('t-123', { status: 'pending', offset: 0 })
  })

  it('renders only approvals matching the selected status', async () => {
    const user = userEvent.setup()
    renderWithProviders()

    expect(await screen.findByText('Check service health')).toBeInTheDocument()
    expect(screen.getByText('Send notification')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'approved' }))

    await waitFor(() =>
      expect(screen.queryByText('Send notification')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Check service health')).toBeInTheDocument()
    expect(screen.queryByText('Rotate credentials')).not.toBeInTheDocument()
  })

  it('renders an explicit empty state when the filter matches nothing', async () => {
    const user = userEvent.setup()
    renderWithProviders()

    expect(await screen.findByText('Check service health')).toBeInTheDocument()

    // None of the seeded approvals are pending — the reproduction case.
    await user.click(screen.getByRole('button', { name: 'pending' }))

    expect(await screen.findByText('No pending approvals')).toBeInTheDocument()
    expect(screen.queryByText('Check service health')).not.toBeInTheDocument()
  })

  it('returns to the full list when All is selected again', async () => {
    const user = userEvent.setup()
    renderWithProviders()

    expect(await screen.findByText('Check service health')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'approved' }))
    await waitFor(() =>
      expect(screen.queryByText('Send notification')).not.toBeInTheDocument(),
    )

    await user.click(screen.getByRole('button', { name: 'All' }))

    expect(await screen.findByText('Send notification')).toBeInTheDocument()
    expect(screen.getByText('Rotate credentials')).toBeInTheDocument()
  })
})

describe('spending an approved request', () => {
  const APPROVED = {
    id: 'appr-run-1',
    tool_name: 'grant_temporary_access',
    tool_version: '1',
    risk_level: 'high',
    status: 'approved',
    requester_user_id: 'demo-user',
    input_summary: '{"justification": "INC-1"}',
    created_at: '2026-01-01T00:00:00Z',
    expires_at: '2026-01-02T00:00:00Z',
    decided_at: '2026-01-01T01:00:00Z',
    decided_by_user_id: 'someone-else',
  }

  beforeEach(() => {
    vi.clearAllMocks()
    mockCan.mockReturnValue(true)
    mockUseAuth.mockReturnValue({ principal: { sub: 'demo-user' } })
  })

  it('offers the requester a way to run what was approved', async () => {
    // An approved request is a licence the requester still has to use.
    // With nowhere to spend it the approval is a dead end.
    mockListApprovals.mockResolvedValue([APPROVED])
    mockExecuteTool.mockResolvedValue({ status: 'executed', output: {} })
    const user = userEvent.setup()
    renderWithProviders()

    const run = await screen.findByRole('button', { name: /run it now/i })
    await user.click(run)

    await waitFor(() => expect(mockExecuteTool).toHaveBeenCalled())
    // The approval alone — the arguments are not re-asserted by the client.
    expect(mockExecuteTool).toHaveBeenCalledWith(
      't-123',
      'grant_temporary_access',
      {},
      'appr-run-1',
    )
  })

  const SKILL_APPROVAL = {
    ...APPROVED,
    tool_name: 'skill:refund-flow',
    skill_id: 'skill-1',
    run_id: 'run-1',
    input_summary: 'grant_temporary_access justification=INC-1',
  }

  it('resumes the Skill run for a skill approval', async () => {
    mockListApprovals.mockResolvedValue([SKILL_APPROVAL])
    mockPost.mockResolvedValue({ data: { status: 'succeeded' } })
    const user = userEvent.setup()
    renderWithProviders()

    expect(await screen.findByText('Skill: refund flow')).toBeInTheDocument()
    expect(screen.getByText(SKILL_APPROVAL.input_summary)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /run it now/i }))

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith('/tenants/t-123/skill-runs/run-1/resume'),
    )
    expect(mockExecuteTool).not.toHaveBeenCalled()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('resumes the agent run when the approval has both ids', async () => {
    mockListApprovals.mockResolvedValue([{ ...SKILL_APPROVAL, agent_run_id: 'agent-1' }])
    mockPost.mockResolvedValue({ data: { status: 'succeeded' } })
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith('/agent/runs/resume', {
        tenant_id: 't-123',
        run_id: 'agent-1',
      }),
    )
    expect(mockPost).toHaveBeenCalledTimes(1)
  })

  it('links to the question when the agent needs input after resuming', async () => {
    mockListApprovals.mockResolvedValue([{ ...SKILL_APPROVAL, agent_run_id: 'agent-1' }])
    mockPost.mockResolvedValue({ data: { status: 'needs_input', question: 'Which order?' } })
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    expect(await screen.findByRole('link', { name: 'Answer it' })).toHaveAttribute(
      'href',
      '/app/t/t-123/agents',
    )
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('shows a refused resume as an answer, not an error', async () => {
    mockListApprovals.mockResolvedValue([SKILL_APPROVAL])
    mockPost.mockResolvedValue({ data: { status: 'refused', reason: 'Too late to refund.' } })
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    expect(await screen.findByRole('status')).toHaveTextContent('Too late to refund.')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it.each([
    [{ status: 'failed', error_kind: 'invalid_approval' }, 'Invalid approval.'],
    [{ status: 'approval_required' }, 'needs its own approval'],
  ])('says so when a resume answers 200 without finishing (%o)', async (data, message) => {
    mockListApprovals.mockResolvedValue([SKILL_APPROVAL])
    mockPost.mockResolvedValue({ data })
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent(message)
  })

  it('shows the server message when the calls must be sent again', async () => {
    const detail = 'Stored tool calls could not be recovered; resend them'
    mockListApprovals.mockResolvedValue([SKILL_APPROVAL])
    mockPost.mockRejectedValue({ isAxiosError: true, response: { status: 400, data: { detail } } })
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent(detail)
  })

  it('does not offer it to someone who did not request it', async () => {
    mockListApprovals.mockResolvedValue([
      { ...APPROVED, requester_user_id: 'another-person' },
    ])
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(
      screen.queryByRole('button', { name: /run it now/i }),
    ).not.toBeInTheDocument()
  })

  it('does not offer it once the approval has been used', async () => {
    mockListApprovals.mockResolvedValue([
      { ...APPROVED, consumed_at: '2026-01-01T02:00:00Z' },
    ])
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(screen.queryByRole('button', { name: /run it now/i })).not.toBeInTheDocument()
  })

  it('does not offer it without tool:execute', async () => {
    mockCan.mockImplementation((p) => p !== 'tool:execute')
    mockListApprovals.mockResolvedValue([APPROVED])
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(screen.queryByRole('button', { name: /run it now/i })).not.toBeInTheDocument()
  })

  it('reports the reason the server gave when a run is refused', async () => {
    mockListApprovals.mockResolvedValue([APPROVED])
    mockExecuteTool.mockRejectedValue(new Error('Tool execution is not permitted'))
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Tool execution is not permitted')
  })

  it('does not offer it while a request is still pending', async () => {
    mockListApprovals.mockResolvedValue([{ ...APPROVED, status: 'pending' }])
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(
      screen.queryByRole('button', { name: /run it now/i }),
    ).not.toBeInTheDocument()
  })
})

describe('the self-scoped reader (ADR-012)', () => {
  // A requester who holds neither approval:read nor approval:decide. Before
  // ADR-012 this page refused to render for them, which stranded the
  // approval they had been granted: "Run it now" lives here and nowhere
  // else.
  const OWN_APPROVED = {
    id: 'appr-mine-1',
    tool_name: 'grant_temporary_access',
    tool_version: '1',
    risk_level: 'high',
    status: 'approved',
    requester_user_id: 'ops-user',
    input_summary: '{"justification": "INC-9"}',
    created_at: '2026-01-01T00:00:00Z',
    expires_at: '2026-01-02T00:00:00Z',
    decided_at: '2026-01-01T01:00:00Z',
    decided_by_user_id: 'someone-else',
  }

  beforeEach(() => {
    vi.clearAllMocks()
    mockUseAuth.mockReturnValue({ principal: { sub: 'ops-user' } })
    mockCan.mockImplementation((p) => p === 'tool:execute')
    mockListApprovals.mockResolvedValue([OWN_APPROVED])
  })

  it('renders the page instead of refusing it', async () => {
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(
      screen.queryByText(/don't have access to approvals/i),
    ).not.toBeInTheDocument()
  })

  it('still fetches, rather than leaving the query disabled', async () => {
    renderWithProviders()

    await waitFor(() => expect(mockListApprovals).toHaveBeenCalled())
    expect(mockListApprovals).toHaveBeenCalledWith('t-123', { status: null, offset: 0 })
  })

  it('lets the requester spend the approval they were granted', async () => {
    mockExecuteTool.mockResolvedValue({ status: 'executed', output: {} })
    const user = userEvent.setup()
    renderWithProviders()

    await user.click(await screen.findByRole('button', { name: /run it now/i }))

    expect(mockExecuteTool).toHaveBeenCalledWith(
      't-123',
      'grant_temporary_access',
      {},
      'appr-mine-1',
    )
  })

  it('says the list is only their own requests', async () => {
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(
      screen.getByText(/requests raised by other people/i),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('heading', { name: /your requests/i }),
    ).toBeInTheDocument()
  })

  it('offers no decision on their own pending request', async () => {
    mockListApprovals.mockResolvedValue([
      { ...OWN_APPROVED, status: 'pending', decided_at: null, decided_by_user_id: null },
    ])
    renderWithProviders()

    await screen.findByText(/grant temporary access/i)
    expect(screen.queryByRole('button', { name: /^approve$/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^reject$/i })).not.toBeInTheDocument()
    // Not "you don't have access to decide" either — the four-eyes rule is
    // the honest reason, and it applies to every role.
    expect(screen.getByText(/you requested this/i)).toBeInTheDocument()
  })

  it('does not describe an empty list as the whole workspace being empty', async () => {
    mockListApprovals.mockResolvedValue([])
    renderWithProviders()

    expect(
      await screen.findByText(/you have not asked for an approval yet/i),
    ).toBeInTheDocument()
  })
})

describe('the pending headline', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockUseAuth.mockReturnValue({ principal: { sub: 'admin-user' } })
    mockCan.mockReturnValue(true)
  })

  it('counts from the server total without reading further pages', async () => {
    mockListApprovals.mockResolvedValue({
      items: [{ ...MOCK_APPROVALS[0], status: 'pending' }],
      total: 150,
      page: 1,
      page_size: 100,
    })
    renderWithProviders()

    expect(await screen.findByText('150 waiting on a decision.')).toBeInTheDocument()
    expect(mockListApprovals).not.toHaveBeenCalledWith('t-123', { status: 'pending', offset: 100 })
  })
})

describe('the tenant-wide reader keeps its own copy', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockUseAuth.mockReturnValue({ principal: { sub: 'admin-user' } })
    mockCan.mockReturnValue(true)
  })

  it('is not told the list is scoped to them', async () => {
    mockListApprovals.mockResolvedValue(MOCK_APPROVALS)
    renderWithProviders()

    await screen.findByText(/check service health/i)
    expect(
      screen.queryByText(/requests raised by other people/i),
    ).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: /^approvals$/i })).toBeInTheDocument()
  })
})
