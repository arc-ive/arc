"""Which rows Postgres shows to the current request or task.

The application's connections run under row-level security (migration 0002). Every connection
taken from the pool gets the scope held here, which is one of three:

- a tenant: the rows of that tenant only;
- the platform: every row. For platform-administrator routes, sign-in and sessions, building a
  tenant context, startup and the job worker (each job runs in the scope of its tenant);
- nothing, the default: no tenant rows and no writes.

``with tenant_scope(...)`` and ``with platform_scope()`` cover a block. ``enter_*`` lasts until
the request or task ends, for code that authorizes a request and then returns. A new task starts
with the scope of the code that created it.
"""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

import asyncpg

# Values of the app.tenant_id and app.platform settings that the policies read.
_NOTHING = ("", "")
_PLATFORM = ("", "on")
_scope: ContextVar[tuple[str, str]] = ContextVar("database_scope", default=_NOTHING)


def _tenant(tenant_id: str) -> tuple[str, str]:
    if not tenant_id:
        raise ValueError("A tenant scope needs a tenant id")
    return (tenant_id, "")


@contextmanager
def _scoped(scope: tuple[str, str]) -> Generator[None]:
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


def tenant_scope(tenant_id: str):
    """Limit the block to the rows of one tenant."""
    return _scoped(_tenant(tenant_id))


def platform_scope():
    """Let the block see every tenant. Keep it as small as the cross-tenant query."""
    return _scoped(_PLATFORM)


def no_scope():
    """Start clean, and undo any ``enter_*`` of the block when it ends."""
    return _scoped(_NOTHING)


def enter_tenant_scope(tenant_id: str) -> None:
    """Limit the rest of the request to one tenant. Call only after authorizing it."""
    _scope.set(_tenant(tenant_id))


def enter_platform_scope() -> None:
    """Open the rest of the request to every tenant. Call only after authorizing it."""
    _scope.set(_PLATFORM)


async def apply_scope(conn: asyncpg.Connection) -> None:
    """Pool ``setup`` hook: it runs on every acquire, in the task that acquires."""
    await conn.execute(
        "SELECT set_config('app.tenant_id', $1, false), set_config('app.platform', $2, false)",
        *_scope.get(),
    )
