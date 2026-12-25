import { useContext, useMemo } from 'react'
import { useMatch } from 'react-router-dom'
import { TenantContext } from '../tenant/context.js'
import { APPLICATION_ROLES, useMe } from './useMe.js'

/**
 * Centralized frontend capability layer.
 *
 * Capability names are derived from the backend's actual authorization
 * model: `GET /auth/me` returns, per company membership, the application role
 * and its permissions exactly as the backend defines them (platform
 * administrators get theirs at the top level). There is no
 * independent frontend RBAC system and no hardcoded `role === "admin"`
 * checks.
 *
 * This layer only decides PRESENTATION. The backend independently verifies
 * authentication, tenant context, role, and permission on every request.
 *
 * It fails closed. While the profile is loading, or if it failed to load,
 * `permissions` is empty and `can()` is false for everything — the UI offers
 * nothing until the backend has said what this principal may do. `isLoaded`
 * distinguishes "not yet known" from "known to have no permissions" so
 * guards can hold rather than redirect on an unresolved profile.
 *
 * Roles differ per company, so the answer is for the active one: the company
 * in the URL, else the last one opened, else the first membership.
 */
export function useCapabilities() {
  const me = useMe()
  const inUrl = useMatch('/app/t/:tenantId/*')?.params.tenantId
  const remembered = useContext(TenantContext)?.tenantId

  return useMemo(() => {
    const memberships = me.data?.memberships ?? []
    const named = memberships.find((m) => m.tenant_id === (inUrl ?? remembered))
    const active = named ?? (inUrl ? undefined : memberships[0])
    // A top-level role is a platform administrator's, and applies everywhere.
    const source = me.data?.role ? me.data : active
    const role = me.data?.role ?? active?.application_role ?? null
    const permissions = new Set(source?.permissions ?? [])

    const can = (permission) => permissions.has(permission)
    const hasRole = (candidate) => role === candidate

    /** Membership of a specific tenant, independent of application role. */
    const isMemberOf = (tenantId) =>
      Boolean(tenantId) && memberships.some((m) => m.tenant_id === tenantId)

    return {
      me,
      role,
      permissions,
      memberships,
      can,
      hasRole,
      isMemberOf,
      isLoaded: Boolean(me.data),
      isPending: me.isPending,
      isPlatformAdministrator: hasRole(APPLICATION_ROLES.PLATFORM_ADMINISTRATOR),
      isCompanyAdministrator: hasRole(APPLICATION_ROLES.COMPANY_ADMINISTRATOR),
      isOperationsUser: hasRole(APPLICATION_ROLES.OPERATIONS_USER),
      isEmployee: hasRole(APPLICATION_ROLES.EMPLOYEE),
    }
  }, [me, inUrl, remembered])
}
