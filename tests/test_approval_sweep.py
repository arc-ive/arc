"""Tests for the background approval expiry sweep.

Covers:
- Repository: atomic bulk expire_stale_approvals
- Service: sweep_expired_approvals delegates to repository
- Background runner: start/stop lifecycle, sweep loop, error resilience
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from arc.domain.models import ApprovalRequest, ApprovalStatus
from arc.services.approvals import HumanApprovalService

_T0 = datetime(2026, 8, 25, 12, 0, 0, tzinfo=timezone.utc)
_DIGEST = "a" * 64


def _request(tenant_id="tenant-1", **overrides):
    defaults = dict(
        id=f"appr-{uuid.uuid4().hex[:14]}",
        tenant_id=tenant_id,
        requester_user_id="user-1",
        tool_name="restart_service",
        tool_version="1",
        risk_level="high",
        input_summary='{"target": "svc"}',
        arguments_digest=_DIGEST,
        status=ApprovalStatus.PENDING,
        created_at=_T0,
        expires_at=_T0 + timedelta(hours=24),
    )
    defaults.update(overrides)
    return ApprovalRequest(**defaults)


class FakeApprovalRepository:
    """In-memory fake that supports the sweep interface."""

    def __init__(self, clock=None):
        self.rows = {}
        self.fail_writes = False
        self._clock = clock

    async def expire_stale_approvals(self):
        if self.fail_writes:
            raise RuntimeError("database unavailable")
        now = self._clock() if self._clock else datetime.now(timezone.utc)
        count = 0
        for row in list(self.rows.values()):
            if row.status == ApprovalStatus.PENDING and now >= row.expires_at:
                self.rows[row.id] = ApprovalRequest(
                    **{**row.__dict__, "status": ApprovalStatus.EXPIRED}
                )
                count += 1
        return count

    # Stubs for methods the service calls indirectly
    async def create(self, request):
        self.rows[request.id] = request
        return request

    async def get_by_id(self, approval_id, tenant_id):
        from arc.db.connection import NotFoundError

        row = self.rows.get(approval_id)
        if row is None or row.tenant_id != tenant_id:
            raise NotFoundError("not found")
        return row

    async def find_open(
        self, tenant_id, requester_user_id, tool_name, tool_version, arguments_digest
    ):
        return None

    async def expire_if_due(self, approval_id, tenant_id):
        return False

    async def decide(self, approval_id, tenant_id, decision, decider_user_id):
        return False

    async def consume(
        self,
        approval_id,
        tenant_id,
        requester_user_id,
        tool_name,
        tool_version,
        arguments_digest,
    ):
        return False


def _clock_at(offset_hours=0.0):
    state = {"hours": offset_hours}

    def _now():
        return _T0 + timedelta(hours=state["hours"])

    def _advance(hours):
        state["hours"] += hours

    return _now, _advance


def _service(clock_offset=0.0):
    now_fn, advance = _clock_at(clock_offset)
    repo = FakeApprovalRepository(clock=now_fn)
    svc = HumanApprovalService(repository=repo, clock=now_fn)
    svc._test_advance = advance
    return svc, repo


# -------------------------------------------------------------------
# Service sweep
# -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweep_expired_approvals_delegates_to_repository():
    svc, repo = _service()
    # Create two requests: one past-due, one fresh
    await svc.record_required_approval(
        tenant_id="t1",
        requester_user_id="u1",
        tool_name="tool_a",
        tool_version="1",
        risk_level="high",
        input_summary="{}",
        arguments_digest="a" * 64,
    )
    await svc.record_required_approval(
        tenant_id="t1",
        requester_user_id="u1",
        tool_name="tool_b",
        tool_version="1",
        risk_level="high",
        input_summary="{}",
        arguments_digest="b" * 64,
    )
    # Advance past TTL so both are stale
    svc._test_advance(25.0)
    count = await svc.sweep_expired_approvals()
    assert count == 2
    for row in repo.rows.values():
        assert row.status == ApprovalStatus.EXPIRED


@pytest.mark.asyncio
async def test_sweep_returns_zero_when_nothing_stale():
    svc, repo = _service()
    await svc.record_required_approval(
        tenant_id="t1",
        requester_user_id="u1",
        tool_name="tool_a",
        tool_version="1",
        risk_level="high",
        input_summary="{}",
        arguments_digest="a" * 64,
    )
    # Still within TTL
    count = await svc.sweep_expired_approvals()
    assert count == 0
    row = list(repo.rows.values())[0]
    assert row.status == ApprovalStatus.PENDING


@pytest.mark.asyncio
async def test_sweep_does_not_expire_non_expired_pending_rows():
    """Pending rows with future expiry must survive the sweep."""
    svc, repo = _service()
    pending_id = await svc.record_required_approval(
        tenant_id="t1",
        requester_user_id="u1",
        tool_name="tool_a",
        tool_version="1",
        risk_level="high",
        input_summary="{}",
        arguments_digest="a" * 64,
    )
    # Advance but NOT past the 24h TTL (only 12 hours)
    svc._test_advance(12.0)
    count = await svc.sweep_expired_approvals()
    assert count == 0
    assert repo.rows[pending_id].status == ApprovalStatus.PENDING


@pytest.mark.asyncio
async def test_sweep_does_not_affect_non_pending_rows():
    svc, repo = _service()
    approval_id = await svc.record_required_approval(
        tenant_id="t1",
        requester_user_id="u1",
        tool_name="tool_a",
        tool_version="1",
        risk_level="high",
        input_summary="{}",
        arguments_digest="a" * 64,
    )
    # Approve it manually (bypass lazy expiry check)
    repo.rows[approval_id] = ApprovalRequest(
        **{
            **repo.rows[approval_id].__dict__,
            "status": ApprovalStatus.APPROVED,
            "decided_at": _T0 + timedelta(minutes=5),
            "decided_by_user_id": "approver-1",
        }
    )
    svc._test_advance(25.0)
    count = await svc.sweep_expired_approvals()
    assert count == 0
    assert repo.rows[approval_id].status == ApprovalStatus.APPROVED


@pytest.mark.asyncio
async def test_sweep_is_idempotent():
    svc, repo = _service()
    await svc.record_required_approval(
        tenant_id="t1",
        requester_user_id="u1",
        tool_name="tool_a",
        tool_version="1",
        risk_level="high",
        input_summary="{}",
        arguments_digest="a" * 64,
    )
    svc._test_advance(25.0)
    count1 = await svc.sweep_expired_approvals()
    assert count1 == 1
    # Second sweep finds nothing to expire
    count2 = await svc.sweep_expired_approvals()
    assert count2 == 0


@pytest.mark.asyncio
async def test_sweep_across_multiple_tenants():
    svc, repo = _service()
    for tenant in ("t1", "t2", "t3"):
        await svc.record_required_approval(
            tenant_id=tenant,
            requester_user_id="u1",
            tool_name="tool_a",
            tool_version="1",
            risk_level="high",
            input_summary="{}",
            arguments_digest="a" * 64,
        )
    svc._test_advance(25.0)
    count = await svc.sweep_expired_approvals()
    assert count == 3
    for row in repo.rows.values():
        assert row.status == ApprovalStatus.EXPIRED
