import { describe, it, expect, vi } from 'vitest'
import { render, screen, within, waitFor } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { PlatformTenantDetailPage } from './PlatformTenantDetailPage.jsx'

const mockSetTenantStatus = vi.fn().mockResolvedValue({})

vi.mock('../../auth/useAuth.js', () => ({ useAuth: () => ({ principal: { sub: 'admin' } }) }))
vi.mock('../../auth/capabilities.js', () => ({ useCapabilities: () => ({ can: () => true }) }))
vi.mock('../../api/endpoints/tenants.js', () => ({
  getPlatformTenants: () => Promise.resolve([{ id: 't-1', name: 'Acme', status: 'active' }]),
  getUserTenants: () => Promise.resolve([]),
  setTenantStatus: (...args) => mockSetTenantStatus(...args),
}))

describe('PlatformTenantDetailPage status control', () => {
  it('suspends only after confirmation', async () => {
    const user = userEvent.setup()
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={['/platform/tenants/t-1']}>
          <Routes>
            <Route path="/platform/tenants/:tenantId" element={<PlatformTenantDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    )

    await user.click(await screen.findByRole('button', { name: 'Suspend tenant' }))
    expect(mockSetTenantStatus).not.toHaveBeenCalled()

    await user.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Suspend' }),
    )

    expect(mockSetTenantStatus).toHaveBeenCalledWith('t-1', 'suspended')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })
})
