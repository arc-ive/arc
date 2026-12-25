import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const mockGet = vi.fn()
const mockPost = vi.fn()
vi.mock('../../api/client.js', () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: vi.fn(),
    delete: vi.fn(),
  },
}))
vi.mock('../../auth/useAuth.js', () => ({ useAuth: () => ({ principal: { sub: 'me' } }) }))
const mockCan = vi.fn()
vi.mock('../../auth/capabilities.js', () => ({ useCapabilities: () => ({ can: mockCan }) }))

import { SkillPage } from './SkillPage.jsx'
import { RunPage } from './RunPage.jsx'

const DEFINITION = {
  inputs: [{ name: 'amount', label: 'Amount', type: 'number', required: true, choices: [] }],
  steps: [
    {
      id: 'limit',
      kind: 'check',
      title: 'Refund limit',
      when: [],
      require: [{ left: 'inputs.amount', op: 'lte', right: 10000 }],
      otherwise: 'Too large.',
      sources: [{ document_id: 'doc-1', quote: 'Refunds stop at 10000.' }],
    },
  ],
}

const SKILL = {
  id: 's1',
  name: 'Refunds',
  purpose: 'Refund an order',
  status: 'active',
  published_version: null,
  draft_version: 2,
  needs_review: null,
  tools: [],
  updated_at: '2026-12-01T00:00:00Z',
  published: null,
  draft: { version: 2, definition: DEFINITION, origin: 'extracted', problems: [], hints: [] },
}

const RUN = {
  id: 'r1',
  skill_id: 's1',
  skill_name: 'Refunds',
  version: 1,
  status: 'approval_required',
  reason: null,
  outputs: {},
  agent_run_id: null,
  started_by: 'me',
  started_at: '2026-12-01T00:00:00Z',
  steps: [],
}

function serve({ skill = SKILL, run = RUN } = {}) {
  mockGet.mockImplementation(async (url) => {
    if (url.endsWith('/skills/s1')) return { data: skill }
    if (url.includes('/knowledge/')) return { data: { id: 'doc-1', provenance: 'Refund policy' } }
    if (url.endsWith('/skill-runs/r1')) return { data: run }
    return { data: { items: [], total: 0, page: 1, page_size: 100 } }
  })
}

function renderAt(path) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/app/t/t1/${path}`]}>
        <Routes>
          <Route path="/app/t/:tenantId/skills/:skillId" element={<SkillPage />} />
          <Route path="/app/t/:tenantId/runs/:runId" element={<RunPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return client
}

beforeEach(() => {
  vi.clearAllMocks()
  mockCan.mockReturnValue(true)
})

describe('reviewing a draft', () => {
  it('shows the rule in words next to the quote and its document', async () => {
    serve()
    renderAt('skills/s1')
    expect(await screen.findByText('Amount is at most 10,000')).toBeInTheDocument()
    expect(screen.getByText('“Refunds stop at 10000.”')).toBeInTheDocument()
    expect((await screen.findAllByRole('link', { name: 'Refund policy' }))[0]).toHaveAttribute(
      'href',
      '/app/t/t1/knowledge/doc-1',
    )
  })

  it('publishes the draft version that is on screen', async () => {
    serve()
    mockPost.mockResolvedValue({ data: {} })
    const user = userEvent.setup()
    renderAt('skills/s1')
    await user.click(await screen.findByRole('button', { name: 'Publish' }))
    await user.click(screen.getAllByRole('button', { name: 'Publish' }).at(-1))
    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith('/tenants/t1/skills/s1/versions/2/publish', {
        note: undefined,
      }),
    )
  })

  it('publishes the version that was read, not one that arrived meanwhile', async () => {
    serve()
    mockPost.mockResolvedValue({ data: SKILL })
    const client = renderAt('skills/s1')
    await userEvent.click(await screen.findByRole('button', { name: 'Publish' }))
    serve({ skill: { ...SKILL, draft_version: 3, draft: { ...SKILL.draft, version: 3 } } })
    await client.refetchQueries()
    await screen.findByText('Draft version 3')
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Publish' }))
    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith(
        '/tenants/t1/skills/s1/versions/2/publish',
        expect.anything(),
      ),
    )
  })

  it('blocks publishing while there are problems, and says why', async () => {
    const problems = ['Step Refund limit: there is no tool named pay.']
    serve({ skill: { ...SKILL, draft: { ...SKILL.draft, problems } } })
    renderAt('skills/s1')
    expect(await screen.findByRole('button', { name: 'Publish' })).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(problems[0])
  })

  it('offers no review actions without the permission', async () => {
    mockCan.mockImplementation((p) => p !== 'skill:publish')
    serve()
    renderAt('skills/s1')
    await screen.findByText('Amount is at most 10,000')
    for (const name of ['Publish', 'Reject', 'Archive']) {
      expect(screen.queryByRole('button', { name })).not.toBeInTheDocument()
    }
  })

  it('offers Delete only for a procedure that was never published', async () => {
    serve({
      skill: { ...SKILL, published: { version: 1, definition: DEFINITION }, published_version: 1 },
    })
    renderAt('skills/s1')
    await screen.findByRole('button', { name: 'Archive' })
    expect(screen.queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument()
  })
})

it('takes back a complaint about a field as soon as it is filled in', async () => {
  serve({ skill: { ...SKILL, published: { version: 1, definition: DEFINITION }, published_version: 1 } })
  renderAt('skills/s1')
  await userEvent.click(await screen.findByRole('button', { name: 'Run procedure' }))
  expect(screen.getByText('This is required.')).toBeInTheDocument()
  await userEvent.type(screen.getByLabelText(/Amount/), '5')
  expect(screen.queryByText('This is required.')).not.toBeInTheDocument()
})

describe('a run', () => {
  it('shows the values it used, exactly as they were', async () => {
    serve({ run: { ...RUN, inputs: { order_id: 'order_1042', damaged: false } } })
    renderAt('runs/r1')
    expect(await screen.findByText('Values used')).toBeInTheDocument()
    expect(screen.getByText('order_1042')).toBeInTheDocument()
    expect(screen.getByText('no')).toBeInTheDocument()
  })

  it('shows a refusal as an answer, not as an error', async () => {
    serve({ run: { ...RUN, status: 'refused', reason: 'Too large.' } })
    renderAt('runs/r1')
    expect(await screen.findByText('Refused by a rule')).toBeInTheDocument()
    expect(screen.getByText('Too large.')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('lets the person who started it continue', async () => {
    serve()
    mockPost.mockResolvedValue({ data: { ...RUN, status: 'succeeded' } })
    const user = userEvent.setup()
    renderAt('runs/r1')
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    expect(mockPost).toHaveBeenCalledWith('/tenants/t1/skill-runs/r1/resume')
    expect(await screen.findByText('Succeeded')).toBeInTheDocument()
  })

  it('does not offer it to anybody else', async () => {
    serve({ run: { ...RUN, started_by: 'someone' } })
    renderAt('runs/r1')
    expect(await screen.findByText('Waiting for approval')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Continue' })).not.toBeInTheDocument()
  })
})
