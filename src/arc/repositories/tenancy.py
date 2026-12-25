"""PostgreSQL implementations of tenancy repositories.

Each class implements exactly one repository Protocol from
``arc.repositories``. They are split into three classes because the three
protocols define colliding generic method names (``create``, ``get_by_id``,
``exists``, ``delete``) that a single shared class cannot satisfy cleanly.
"""

from typing import List, Tuple

from arc.db.connection import ArcDatabase, NotFoundError
from arc.domain.models import Membership, Tenant, User
from arc.repositories import DEFAULT_LIST_LIMIT
from arc.security.models import ApplicationRole


class PostgreSQLTenantRepository:
    """PostgreSQL implementation of the TenantRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create(self, tenant: Tenant) -> Tenant:
        """Create a new tenant."""
        return await self.db.create_tenant(tenant)

    async def create_with_owner(self, tenant: Tenant, membership: Membership) -> Tenant:
        """Create a new tenant with an initial OWNER membership atomically."""
        return await self.db.create_tenant_with_owner(tenant, membership)

    async def get_by_id(self, tenant_id: str) -> Tenant:
        """Get tenant by ID."""
        return await self.db.get_tenant(tenant_id)

    async def list_all(self, limit: int = DEFAULT_LIST_LIMIT) -> List[Tenant]:
        """List all tenants (platform-scoped, no membership filter)."""
        return await self.db.list_tenants(limit)

    async def list_all_paginated(self, limit: int, offset: int) -> Tuple[List[Tenant], int]:
        """List tenants with LIMIT/OFFSET and total count."""
        return await self.db.list_tenants_paginated(limit, offset)

    async def update(self, tenant: Tenant) -> Tenant:
        """Update tenant."""
        return await self.db.update_tenant(tenant)

    async def set_status(self, tenant_id: str, new_status: str) -> Tenant:
        """Write only the status column, leaving other fields untouched."""
        return await self.db.set_tenant_status(tenant_id, new_status)

    async def exists(self, tenant_id: str) -> bool:
        """Check if tenant exists."""
        try:
            await self.db.get_tenant(tenant_id)
            return True
        except NotFoundError:
            return False

    async def delete(self, tenant_id: str) -> None:
        """Delete tenant."""
        async with self.db.transaction() as conn:
            await conn.execute("DELETE FROM tenants WHERE id = $1", tenant_id)


class PostgreSQLUserRepository:
    """PostgreSQL implementation of the UserRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create(self, user: User) -> User:
        """Create a new user."""
        return await self.db.create_user(user)

    async def get_by_id(self, user_id: str) -> User:
        """Get user by ID."""
        return await self.db.get_user(user_id)

    async def get_by_email(self, email: str) -> User:
        """Get user by email."""
        async with self.db._connection_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, email, username, status, created_at, updated_at "
                "FROM users WHERE email = $1",
                email,
            )
            if not row:
                raise NotFoundError(f"User with email {email} not found")
            return User(
                id=row["id"],
                email=row["email"],
                username=row["username"],
                status=row["status"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    async def get_by_tenant(self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT) -> List[User]:
        """Get all users for a tenant."""
        return await self.db.get_users_for_tenant(tenant_id, limit)

    async def get_by_tenant_paginated(
        self, tenant_id: str, limit: int, offset: int
    ) -> Tuple[List[User], int]:
        """Get users for a tenant with LIMIT/OFFSET and total count."""
        async with self.db._connection_pool.acquire() as conn:
            count_row = await conn.fetchrow(
                "SELECT COUNT(*) AS cnt FROM memberships WHERE tenant_id = $1",
                tenant_id,
            )
            total = count_row["cnt"]
            rows = await conn.fetch(
                """
                SELECT u.id, u.email, u.username, u.status,
                       u.created_at, u.updated_at
                FROM users u
                JOIN memberships m ON u.id = m.user_id
                WHERE m.tenant_id = $1
                ORDER BY u.created_at DESC, u.id ASC
                LIMIT $2 OFFSET $3
                """,
                tenant_id,
                limit,
                offset,
            )
            items = [
                User(
                    id=row["id"],
                    email=row["email"],
                    username=row["username"],
                    status=row["status"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]
            return items, total

    async def list_all(self, limit: int = DEFAULT_LIST_LIMIT) -> List[User]:
        """List all users."""
        async with self.db._connection_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, email, username, status, created_at, updated_at "
                "FROM users ORDER BY created_at DESC, id ASC "
                "LIMIT $1",
                limit,
            )
            return [
                User(
                    id=row["id"],
                    email=row["email"],
                    username=row["username"],
                    status=row["status"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]

    async def list_all_paginated(self, limit: int, offset: int) -> Tuple[List[User], int]:
        """List all users with LIMIT/OFFSET and total count."""
        async with self.db._connection_pool.acquire() as conn:
            count_row = await conn.fetchrow("SELECT COUNT(*) AS cnt FROM users")
            total = count_row["cnt"]
            rows = await conn.fetch(
                "SELECT id, email, username, status, created_at, updated_at "
                "FROM users ORDER BY created_at DESC, id ASC "
                "LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
            items = [
                User(
                    id=row["id"],
                    email=row["email"],
                    username=row["username"],
                    status=row["status"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]
            return items, total

    async def exists(self, user_id: str) -> bool:
        """Check if user exists."""
        try:
            await self.db.get_user(user_id)
            return True
        except NotFoundError:
            return False

    async def delete(self, user_id: str) -> None:
        """Delete user."""
        async with self.db.transaction() as conn:
            await conn.execute("DELETE FROM users WHERE id = $1", user_id)


class PostgreSQLMembershipRepository:
    """PostgreSQL implementation of the MembershipRepository contract."""

    def __init__(self, db: ArcDatabase):
        self.db = db

    async def create(self, membership: Membership) -> Membership:
        """Create a new membership."""
        return await self.db.create_membership(membership)

    async def get_by_user_and_tenant(self, user_id: str, tenant_id: str) -> Membership:
        """Get membership by user and tenant IDs."""
        return await self.db.get_membership(user_id, tenant_id)

    async def get_memberships_with_tenant_for_users(self, user_ids: list) -> dict:
        """Map user ids to their memberships, with tenant names."""
        return await self.db.get_memberships_with_tenant_for_users(user_ids)

    async def remove_membership_preserving_last_owner(self, user_id: str, tenant_id: str) -> str:
        """Atomic removal that never leaves a tenant ownerless."""
        return await self.db.remove_membership_preserving_last_owner(user_id, tenant_id)

    async def set_application_role(
        self, user_id: str, tenant_id: str, role: ApplicationRole
    ) -> str:
        """Atomic role change that keeps a company administrator."""
        return await self.db.set_application_role(user_id, tenant_id, role)

    async def get_application_roles(self, tenant_id: str, user_ids: list) -> dict:
        """Map user ids to their application role in one tenant."""
        return await self.db.get_application_roles(tenant_id, user_ids)

    async def exists(self, user_id: str, tenant_id: str) -> bool:
        """Check if membership exists."""
        try:
            await self.db.get_membership(user_id, tenant_id)
            return True
        except NotFoundError:
            return False

    async def delete(self, membership_id: str) -> None:
        """Delete membership."""
        async with self.db.transaction() as conn:
            await conn.execute("DELETE FROM memberships WHERE id = $1", membership_id)

    async def get_tenants_for_user(
        self, user_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[Tenant]:
        """Get all tenants for a user."""
        return await self.db.get_tenants_for_user(user_id, limit)

    async def get_tenants_for_user_paginated(
        self, user_id: str, limit: int, offset: int
    ) -> Tuple[List[Tenant], int]:
        """Get tenants for a user with LIMIT/OFFSET and total count."""
        return await self.db.get_tenants_for_user_paginated(user_id, limit, offset)

    async def get_users_for_tenant(
        self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[User]:
        """Get all users for a tenant."""
        return await self.db.get_users_for_tenant(tenant_id, limit)

    async def get_memberships_for_user(
        self, user_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[Membership]:
        """Get all memberships for a user."""
        return await self.db.get_memberships_for_user(user_id, limit)

    async def get_memberships_for_tenant(
        self, tenant_id: str, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[Membership]:
        """Get all memberships for a tenant."""
        return await self.db.get_memberships_for_tenant(tenant_id, limit)


__all__ = [
    "PostgreSQLTenantRepository",
    "PostgreSQLUserRepository",
    "PostgreSQLMembershipRepository",
]
