import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// Mock all dependencies before importing the component
vi.mock('../../api/client.js', () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))

vi.mock('../../api/endpoints/memberships.js', () => ({
  createTenantMembership: vi.fn(),
  deleteTenantMembership: vi.fn(),
  setTenantMemberRole: vi.fn(),
}))

vi.mock('../../api/endpoints/users.js', () => ({
  getTenantUsers: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, page_size: 100 }),
}))

vi.mock('../../api/errors.js', () => ({
  errorMessage: (err) => err?.message || 'Unknown error',
}))

vi.mock('../../lib/format.js', async (importOriginal) => ({
  ...(await importOriginal()),
  formatDate: (date) => new Date(date).toLocaleDateString(),
}))

const mockUseAuth = vi.fn()
vi.mock('../../auth/useAuth.js', () => ({
  useAuth: (...args) => mockUseAuth(...args),
}))

const mockCan = vi.fn()
vi.mock('../../auth/capabilities.js', () => ({
  useCapabilities: () => ({ can: (p) => mockCan(p) }),
}))

import { TenantUsersPage } from './TenantUsersPage.jsx'
import { setTenantMemberRole } from '../../api/endpoints/memberships.js'
import { getTenantUsers } from '../../api/endpoints/users.js'

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={['/tenants/t-123/users']}>
        <Routes>
          <Route path="/tenants/:tenantId/users" element={ui} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('TenantUsersPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockCan.mockReturnValue(true)
    mockUseAuth.mockReturnValue({
      user: { user_id: 'test-user', role: 'platform_administrator', permissions: ['membership:create'] },
    })
  })

  it('names the page for the people on it, not the data model', async () => {
    // Was "Tenant users", with "as authorized by the backend" underneath.
    // A person in their own workspace is not in "a tenant" — that is the
    // platform's word for a customer, and the product keeps
    // implementation vocabulary out of the product. The nav has always
    // said "People"; the page now agrees with it.
    renderWithProviders(<TenantUsersPage />)

    expect(screen.getByRole('heading', { level: 1, name: 'People' })).toBeInTheDocument()
    expect(screen.queryByText(/tenant users/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/authorized by the backend/i)).not.toBeInTheDocument()
  })

  it('says plainly when nobody has access yet', async () => {
    // Was "No users in this tenant" inside an icon tile and a card, with
    // "Click 'Add member' to provision a membership" underneath — the word
    // "provision" is the data model talking, and the Add member button is
    // already on the page saying what it does.
    renderWithProviders(<TenantUsersPage />)

    expect(
      await screen.findByText(/nobody has been given access to this workspace/i),
    ).toBeInTheDocument()
  })

  it('changes a role and shows why the server refused', async () => {
    getTenantUsers.mockResolvedValueOnce({
      items: [
        {
          id: 'u-1',
          username: 'Ada',
          email: 'ada@example.com',
          status: 'active',
          application_role: 'company_administrator',
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
      total: 1,
    })
    setTenantMemberRole.mockRejectedValue(new Error('You cannot change your own role.'))
    renderWithProviders(<TenantUsersPage />)

    const picker = await screen.findByLabelText('Role for Ada')
    expect(picker).toHaveValue('company_administrator')
    fireEvent.change(picker, { target: { value: 'employee' } })

    expect(await screen.findByText('You cannot change your own role.')).toBeInTheDocument()
    expect(setTenantMemberRole).toHaveBeenCalledWith('t-123', 'u-1', 'employee')
  })

  it('shows Add member button', async () => {
    renderWithProviders(<TenantUsersPage />)

    const addButton = await screen.findByText('Add member')
    expect(addButton).toBeInTheDocument()
  })

  it('hides Add member from a reader who cannot manage membership', async () => {
    mockCan.mockReturnValue(false)
    renderWithProviders(<TenantUsersPage />)

    await screen.findByText(/nobody has been given access/i)
    expect(screen.queryByText('Add member')).not.toBeInTheDocument()
  })

  it('renders the member list for a user who can read the workspace', async () => {
    // Replaces a demo-mode test. Demo Mode is gone.
    // Reaching this page at all now requires tenant:read, enforced by the
    // route guard, so the page itself no longer has a disabled variant.
    renderWithProviders(<TenantUsersPage />)
    expect(await screen.findByText('Add member')).toBeInTheDocument()
  })
})
