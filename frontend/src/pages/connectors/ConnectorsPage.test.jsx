import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const mockList = vi.fn()
const mockSync = vi.fn()

vi.mock('../../api/endpoints/connectors.js', () => ({
  listConnectors: (...a) => mockList(...a),
  syncConnector: (...a) => mockSync(...a),
  createConnector: vi.fn(),
}))
vi.mock('../../tenant/useTenant.js', () => ({ useTenant: () => ({ tenantId: 't-1' }) }))
vi.mock('../../auth/capabilities.js', () => ({ useCapabilities: () => ({ can: () => true }) }))

import { ConnectorsPage } from './ConnectorsPage.jsx'

const page = (sync) => ({
  items: [{ id: 'c-1', name: 'Main repo', provider: 'github', status: 'active', sync }],
  total: 1,
  page: 1,
  page_size: 20,
})

describe('ConnectorsPage sync status', () => {
  it('shows the last failure, then that a new sync is running', async () => {
    mockList
      .mockResolvedValueOnce(
        page({ running: false, last_success_at: null, last_error: 'The provider could not be reached.' }),
      )
      .mockResolvedValue(page({ running: true, last_success_at: null, last_error: null }))
    mockSync.mockResolvedValue({ job_id: 'job-1', status: 'queued' })
    const user = userEvent.setup()
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectorsPage />
      </QueryClientProvider>,
    )

    expect(await screen.findByText(/The provider could not be reached/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /sync now/i }))

    expect(await screen.findByText('Sync running')).toBeInTheDocument()
    expect(mockSync).toHaveBeenCalledWith('t-1', 'c-1')
  })
})
