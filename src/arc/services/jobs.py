"""Work that runs outside the request that asked for it.

Delivery is at least once, so every handler must be idempotent.
"""

import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from arc.db.scope import no_scope, platform_scope, tenant_scope
from arc.domain.models import Job
from arc.repositories.jobs import JobUpload, PostgreSQLJobRepository
from arc.security.models import Permission

logger = logging.getLogger("arc.jobs")

Handler = Callable[[Job], Awaitable[Optional[dict]]]

CONCURRENCY = 4
POLL_SECONDS = 2.0
LEASE_SECONDS = 60.0
SHUTDOWN_GRACE_SECONDS = 5.0
RETRY_BASE_SECONDS = 10.0
RETRY_MAX_SECONDS = 3600.0


class JobError(Exception):
    """A failed attempt, named by a category and never by a message with content.

    ``retry_at`` replaces the usual back-off when the handler knows when to come back.
    """

    def __init__(self, error_kind: str, retry_at: Optional[datetime] = None):
        super().__init__(error_kind)
        self.error_kind = error_kind
        self.retry_at = retry_at


class DoNotRetry(JobError):
    """Raised by a handler when another attempt cannot succeed."""


async def run_handler(tenant_id: Optional[str], handler: Handler, job: Job) -> Optional[dict]:
    """The one place a handler is called; ``tenant_id`` is None for platform jobs."""
    with platform_scope() if tenant_id is None else tenant_scope(tenant_id):
        return await handler(job)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobService:
    def __init__(
        self,
        repository: PostgreSQLJobRepository,
        *,
        clock: Callable[[], datetime] = _utcnow,
        jitter: Callable[[], float] = random.random,
        shutdown_grace: float = SHUTDOWN_GRACE_SECONDS,
    ):
        self.repository = repository
        self._clock = clock
        self._jitter = jitter
        self._shutdown_grace = shutdown_grace
        self._handlers: dict[str, tuple[Handler, Optional[Permission]]] = {}
        self._retryable: set[str] = set()
        self._running: dict[asyncio.Task, Job] = {}
        self._wake = asyncio.Event()
        self._stopping = False
        self._loop_task: Optional[asyncio.Task] = None

    def register(
        self,
        kind: str,
        handler: Handler,
        *,
        permission: Optional[Permission] = None,
        retryable: bool = True,
    ) -> None:
        """``permission`` is what a person needs to retry it; ``retryable`` allows that."""
        self._handlers[kind] = (handler, permission)
        if retryable:
            self._retryable.add(kind)

    def permission_for(self, kind: str) -> Optional[Permission]:
        """The permission needed to retry this kind by hand, or None if nobody may."""
        return self._handlers[kind][1] if kind in self._retryable else None

    async def enqueue(
        self,
        kind: str,
        *,
        tenant_id: Optional[str],
        payload: Optional[dict] = None,
        created_by: Optional[str] = None,
        unique_key: Optional[str] = None,
        run_at: Optional[datetime] = None,
        max_attempts: int = 5,
        repeat_seconds: Optional[int] = None,
        upload: Optional[JobUpload] = None,
    ) -> Job:
        """Queue work. The caller has already checked that the person may ask for it.

        ``payload`` holds ids only. With ``repeat_seconds`` the same job is queued
        again after every run, whether it worked or not.
        """
        now = self._clock()
        job = await self.repository.add(
            kind=kind,
            tenant_id=tenant_id,
            payload=payload or {},
            created_by=created_by,
            unique_key=unique_key or (kind if repeat_seconds else None),
            run_at=run_at or now,
            now=now,
            max_attempts=max_attempts,
            repeat_seconds=repeat_seconds,
            upload=upload,
        )
        self._wake.set()
        return job

    async def retry(self, tenant_id: str, job_id: str, user_id: str) -> Optional[Job]:
        job = await self.repository.retry(tenant_id, job_id, user_id, self._clock())
        self._wake.set()
        return job

    async def claim(self) -> Optional[Job]:
        with platform_scope():  # the queue serves every company
            return await self.repository.claim(self._clock(), LEASE_SECONDS)

    async def execute(self, job: Job) -> None:
        """Run a claimed job and record how it ended."""
        error_kind, result, retry_at = None, None, None
        heartbeat = asyncio.create_task(self._renew(job))
        try:
            if job.kind not in self._handlers:
                raise DoNotRetry("unknown_kind")
            result = await run_handler(job.tenant_id, self._handlers[job.kind][0], job)
        except Exception as exc:
            error_kind = exc.error_kind if isinstance(exc, JobError) else "internal_error"
            retry = not isinstance(exc, DoNotRetry) and job.attempts < job.max_attempts
            if retry and job.repeat_seconds is None:
                delay = min(RETRY_BASE_SECONDS * 2 ** (job.attempts - 1), RETRY_MAX_SECONDS)
                retry_at = getattr(exc, "retry_at", None) or (
                    self._clock() + timedelta(seconds=delay * (1 + self._jitter() / 4))
                )
            # Type only: an exception message may quote content.
            logger.warning(
                "job_failed id=%s kind=%s attempt=%d error_kind=%s error=%s",
                job.id,
                job.kind,
                job.attempts,
                error_kind,
                type(exc).__name__,
            )
        finally:
            heartbeat.cancel()
        with platform_scope():
            await self.repository.finish(
                job, self._clock(), error_kind=error_kind, result=result, retry_at=retry_at
            )

    async def _renew(self, job: Job) -> None:
        while True:
            await asyncio.sleep(LEASE_SECONDS / 3)
            try:
                with platform_scope():
                    await self.repository.renew(
                        job, self._clock() + timedelta(seconds=LEASE_SECONDS)
                    )
            except Exception as exc:
                logger.warning("job_renew_failed id=%s error=%s", job.id, type(exc).__name__)

    def start(self) -> None:
        self._stopping = False
        with no_scope():  # the tasks of the worker start with the scope held here
            self._loop_task = asyncio.create_task(self._loop(), name="job-worker")

    async def _loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            try:
                while len(self._running) < CONCURRENCY and not self._stopping:
                    job = await self.claim()
                    if job is None:
                        break
                    task = asyncio.create_task(self.execute(job))
                    self._running[task] = job
                    task.add_done_callback(self._done)
            except Exception as exc:
                logger.error("job_claim_failed error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                pass

    def _done(self, task: asyncio.Task) -> None:
        job = self._running.pop(task, None)
        # An unrecorded outcome is picked up again when the lock expires.
        if not task.cancelled() and task.exception() is not None:
            logger.error("job_unrecorded id=%s error=%s", job.id, type(task.exception()).__name__)
        self._wake.set()

    async def stop(self) -> None:
        """Take no new jobs, wait briefly, release the rest."""
        if self._loop_task is None:
            return
        self._stopping = True
        self._wake.set()
        await self._loop_task
        self._loop_task = None
        if not self._running:
            return
        _, pending = await asyncio.wait(set(self._running), timeout=self._shutdown_grace)
        unfinished = [(task, self._running[task]) for task in pending if task in self._running]
        for task, job in unfinished:
            # Released first: a handler inside a worker thread cannot be interrupted.
            with platform_scope():
                await self.repository.release(job, self._clock())
            task.cancel()
        if unfinished:
            await asyncio.wait([task for task, _ in unfinished], timeout=self._shutdown_grace)
