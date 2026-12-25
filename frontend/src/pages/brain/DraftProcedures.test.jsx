import { it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const mockGet = vi.fn()
const mockPost = vi.fn()
vi.mock('../../api/client.js', () => ({
  default: { get: (...a) => mockGet(...a), post: (...a) => mockPost(...a) },
}))

import { DraftProcedures } from './DraftProcedures.jsx'

function renderBar() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/app/t/t1/knowledge']}>
        <Routes>
          <Route
            path="/app/t/:tenantId/knowledge"
            element={<DraftProcedures selected={['d1']} documents={[]} onClose={() => {}} />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

it.each([
  [
    {
      status: 'succeeded',
      result: {
        skills: [{ id: 's1', name: 'Refunds' }],
        problems: [{ name: 'Escalation', reason: 'A person is editing the draft.' }],
      },
    },
    [/Refunds/, /A person is editing the draft/],
  ],
  [
    { status: 'failed', error: 'Reading skills from documents needs a real AI model.' },
    [/needs a real AI model/],
  ],
])('follows the job and reports what came of it (%#)', async (job, texts) => {
  mockPost.mockResolvedValue({ data: { job_id: 'j1' } })
  mockGet.mockResolvedValue({ data: job })
  renderBar()
  await userEvent.click(screen.getByRole('button', { name: 'Draft procedures' }))

  for (const text of texts) expect(await screen.findByText(text)).toBeInTheDocument()
  expect(mockPost).toHaveBeenCalledWith('/tenants/t1/skill-extractions', { document_ids: ['d1'] })
})
