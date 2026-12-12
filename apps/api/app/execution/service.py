"""Durable, transaction-owned workflow and job operations."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.app.audit.contracts import AuditEventCreate
from apps.api.app.audit.enums import AuditActorType, AuditResult
from apps.api.app.audit.metadata import JsonValue
from apps.api.app.audit.service import AuditEventService
from apps.api.app.execution.automations import (
    BLOCKING_STATUSES,
    RETIRED_LOCATIONS,
    RUN_NOW_WORKFLOWS,
)
from apps.api.app.execution.contracts import (
    JobOutcome,
    ScheduleCreate,
    ScheduleUpdate,
    WorkflowSubmit,
)
from apps.api.app.execution.errors import (
    AutomationLocationRetiredError,
    AutomationPausedError,
    AutomationRunInProgressError,
    AutomationRunNotAllowedError,
    WorkflowIdempotencyConflictError,
    WorkflowKeyUnknownError,
    WorkflowLocationScopeError,
    WorkflowRunNotAvailableError,
    WorkflowRunNotFoundError,
    WorkflowRunTypeMismatchError,
)
from apps.api.app.execution.models import (
    Job,
    JobAttempt,
    Schedule,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowVersion,
)
from apps.api.app.execution.workflow_catalog import (
    WORKFLOW_TYPES,
    is_known_workflow_key,
    is_tenant_workflow_key,
)
from apps.api.app.locations.models import Location
from apps.api.app.organizations.enums import OrganizationStatus
from apps.api.app.organizations.models import Organization

CONSUMABLE_WORKFLOW_RUN_STATUSES = {"created", "queued"}
# Resumable workflows that legitimately run longer than the default job budget.
LONG_RUNNING = frozenset({"organization.remove"})
# Per-workflow durable job budget, in seconds, where the 300s queue default is too
# short. Content AI calls may run up to 180s (plan) + 240s (draft) + one 240s
# quality repair; the budget must outlast that so the worker neither abandons nor
# re-runs a slow draft. The worker renews the 60s lease by heartbeat throughout.
WORKFLOW_JOB_TIMEOUT_SECONDS = {"content.compose": 900, "content.draft_revision": 900}
# Attempts for workflows whose later attempts are read-only waits on a provider. A review
# reply is written once; every attempt after the write only re-reads Google until it shows the
# reply, which takes minutes, not seconds.
WORKFLOW_JOB_MAX_ATTEMPTS = {"reviews.publish_response": 8}


class IdempotencyConflict(ValueError):
    pass


class ExecutionService:
    def __init__(self) -> None:
        self.audit = AuditEventService()

    async def _audit(
        self,
        session: AsyncSession,
        *,
        event: str,
        organization_id: UUID,
        location_id: UUID | None,
        actor_id: UUID | None,
        resource_type: str,
        resource_id: UUID,
        correlation_id: str,
        summary: str,
        metadata: dict[str, object],
    ) -> None:
        await self.audit.record(
            session,
            AuditEventCreate(
                event_type=event,
                action=event,
                result=AuditResult.SUCCEEDED,
                actor_type=AuditActorType.USER if actor_id else AuditActorType.SYSTEM,
                actor_id=actor_id,
                organization_id=organization_id,
                location_id=location_id,
                product_key="workflows",
                resource_type=resource_type,
                resource_id=resource_id,
                correlation_id=correlation_id,
                summary=summary,
                metadata=cast(dict[str, JsonValue], metadata),
            ),
        )

    async def record_run_outcome(
        self,
        session: AsyncSession,
        run: WorkflowRun,
        workflow_key: str,
        outcome: JobOutcome,
    ) -> None:
        """Append the system audit event for a durable execution outcome."""
        if outcome.result == "succeeded":
            event = "workflow.run.completed"
            result = AuditResult.SUCCEEDED
            summary = f"Workflow run completed: {workflow_key}."
        elif outcome.result == "retryable_failure":
            event = "workflow.run.retry_scheduled"
            result = AuditResult.FAILED
            summary = f"Workflow run requires retry: {workflow_key}."
        elif outcome.result == "ambiguous":
            event = "workflow.run.reconciliation_required"
            result = AuditResult.PARTIALLY_SUCCEEDED
            summary = f"Workflow run requires reconciliation: {workflow_key}."
        elif outcome.result == "cancelled":
            event = "workflow.run.settled_cancelled"
            result = AuditResult.CANCELLED
            summary = f"Workflow run settled without its effect: {workflow_key}."
        else:
            event = "workflow.run.failed"
            result = AuditResult.FAILED
            summary = f"Workflow run failed: {workflow_key}."
        await self.audit.record(
            session,
            AuditEventCreate(
                event_type=event,
                action=event,
                result=result,
                actor_type=AuditActorType.WORKFLOW,
                organization_id=run.organization_id,
                location_id=run.location_id,
                product_key="workflows",
                resource_type="workflow_run",
                resource_id=run.id,
                correlation_id=run.correlation_id,
                workflow_execution_id=run.id,
                summary=summary,
                metadata={
                    "workflow_key": workflow_key,
                    "status": run.status,
                    "outcome": outcome.result,
                    "safe_error": outcome.safe_error,
                },
            ),
        )

    async def settle_cancelled(
        self,
        session: AsyncSession,
        run: WorkflowRun,
        workflow_key: str,
        code: str,
    ) -> bool:
        """Settle a failed or escalated run whose intended effect was deliberately retired.

        The run ends ``cancelled`` with a typed code, so it stops counting as a failure and is
        never mistaken for a completed publication. Returns False when the run is not in a
        state this may settle, so it is safe to call repeatedly.
        """
        if run.status not in ("failed", "escalated"):
            return False
        run.status = "cancelled"
        run.cancelled_at = run.cancelled_at or datetime.now(UTC)
        run.failure_code = code
        await self.record_run_outcome(
            session, run, workflow_key, JobOutcome(result="cancelled", safe_error=code)
        )
        return True

    @staticmethod
    def request_hash(command: WorkflowSubmit) -> str:
        payload = command.model_dump(mode="json", exclude={"idempotency_key"})
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    async def submit(
        self,
        session: AsyncSession,
        organization_id: UUID,
        command: WorkflowSubmit,
        correlation_id: str,
        *,
        trigger_type: str = "api",
        enqueue_job: bool = True,
        job_timeout_seconds: int | None = None,
        job_max_attempts: int | None = None,
    ) -> tuple[WorkflowRun, bool]:
        """Create (or idempotently return) a durable workflow run.

        Returns `(run, created)`, where `created` is False when an existing run
        with the same idempotency key was returned instead of a new one being made.

        When *enqueue_job* is True (the default), an initial ``workflow.execute``
        Job is also created so a background worker will process the run.
        Set *enqueue_job* to False when a product endpoint intends to consume
        the run via ``resolve_for_consumption``, avoiding a worker race.
        """
        digest = self.request_hash(command)
        existing = await session.scalar(
            select(WorkflowRun).where(
                WorkflowRun.organization_id == organization_id,
                WorkflowRun.idempotency_key == command.idempotency_key,
            )
        )
        if existing:
            if existing.request_hash != digest:
                raise IdempotencyConflict("idempotency key request mismatch")
            return existing, False
        run = WorkflowRun(
            organization_id=organization_id,
            location_id=command.location_id,
            workflow_version_id=command.workflow_version_id,
            status="queued",
            trigger_type=trigger_type,
            idempotency_key=command.idempotency_key,
            request_hash=digest,
            input_document=command.input_document,
            correlation_id=correlation_id,
        )
        session.add(run)
        await session.flush()
        if enqueue_job:
            session.add(
                Job(
                    organization_id=organization_id,
                    workflow_run_id=run.id,
                    job_type="workflow.execute",
                    status="queued",
                    idempotency_key=f"run:{run.id}",
                    payload={"run_id": str(run.id)},
                    **(
                        {}
                        if job_timeout_seconds is None
                        else {"timeout_seconds": job_timeout_seconds}
                    ),
                    **({} if job_max_attempts is None else {"max_attempts": job_max_attempts}),
                )
            )
            await session.flush()
        return run, True

    async def enqueue_run_job(
        self,
        session: AsyncSession,
        run: WorkflowRun,
        *,
        max_attempts: int | None = None,
        timeout_seconds: int | None = None,
    ) -> None:
        """Queue the durable worker job for a run that was started un-enqueued.

        Products that must bind a domain row to a run before it executes start the
        run with ``enqueue_job=False``, write the row, then call this. Enqueuing at
        start time instead would let the worker claim the job before the row exists
        and fail permanently on a missing record.

        The job idempotency key is derived from the run, so a repeated call cannot
        queue the same run twice. ``max_attempts`` and ``timeout_seconds`` override the
        queue defaults for long, resumable work.
        """
        existing = await session.scalar(
            select(Job).where(
                Job.organization_id == run.organization_id,
                Job.idempotency_key == f"run:{run.id}",
            )
        )
        if existing is not None:
            return
        limits: dict[str, int] = {}
        if max_attempts is not None:
            limits["max_attempts"] = max_attempts
        if timeout_seconds is not None:
            limits["timeout_seconds"] = timeout_seconds
        session.add(
            Job(
                organization_id=run.organization_id,
                workflow_run_id=run.id,
                job_type="workflow.execute",
                status="queued",
                idempotency_key=f"run:{run.id}",
                payload={"run_id": str(run.id)},
                **limits,
            )
        )
        await session.flush()

    async def dispatch_due_schedule(
        self, session: AsyncSession, correlation_id: str
    ) -> WorkflowRun | None:
        """Atomically advance and dispatch one due durable schedule."""
        now = datetime.now(UTC)
        # A schedule whose location is archived or closed for good, or whose client is archived
        # or removed, is never selected, so it can neither run nor sit at the head of the queue
        # ahead of schedules that can. Its row is left exactly as it is.
        schedule = await session.scalar(
            select(Schedule)
            .join(Organization, Organization.id == Schedule.organization_id)
            .outerjoin(
                Location,
                (Location.organization_id == Schedule.organization_id)
                & (Location.id == Schedule.location_id),
            )
            .where(
                Schedule.status == "active",
                Schedule.next_run_at <= now,
                Organization.status != OrganizationStatus.ARCHIVED,
                Organization.removed_at.is_(None),
                or_(Schedule.location_id.is_(None), Location.status.notin_(RETIRED_LOCATIONS)),
            )
            .order_by(Schedule.next_run_at, Schedule.created_at)
            .with_for_update(skip_locked=True, of=Schedule)
            .limit(1)
        )
        if schedule is None:
            return None

        scheduled_for = schedule.next_run_at
        try:
            local_scheduled_for = scheduled_for.astimezone(ZoneInfo(schedule.timezone))
        except ZoneInfoNotFoundError as exc:
            raise ValueError("schedule timezone is invalid") from exc
        next_run = croniter(schedule.cron_expression, local_scheduled_for).get_next(datetime)
        if next_run.tzinfo is None:
            raise ValueError("schedule produced a timezone-naive next run")

        run, _created = await self.submit(
            session,
            schedule.organization_id,
            WorkflowSubmit(
                workflow_version_id=schedule.workflow_version_id,
                location_id=schedule.location_id,
                idempotency_key=f"schedule:{schedule.id}:{scheduled_for.isoformat()}",
                input_document={
                    "schedule_id": str(schedule.id),
                    "scheduled_for": scheduled_for.isoformat(),
                },
            ),
            correlation_id,
            trigger_type="schedule",
        )
        schedule.last_run_at = scheduled_for
        schedule.next_run_at = next_run.astimezone(UTC)
        await session.flush()
        return run

    async def _resolve_workflow_version(
        self, session: AsyncSession, workflow_key: str
    ) -> WorkflowVersion:
        if not is_known_workflow_key(workflow_key):
            raise WorkflowKeyUnknownError
        name, owner = WORKFLOW_TYPES[workflow_key]
        definition = await session.scalar(
            select(WorkflowDefinition).where(WorkflowDefinition.key == workflow_key)
        )
        if definition is None:
            definition = WorkflowDefinition(
                key=workflow_key, name=name, owner=owner, status="active"
            )
            session.add(definition)
            await session.flush()
        version = await session.scalar(
            select(WorkflowVersion)
            .where(
                WorkflowVersion.definition_id == definition.id,
                WorkflowVersion.status == "approved",
            )
            .order_by(WorkflowVersion.version.desc())
            .limit(1)
        )
        if version is None:
            version = WorkflowVersion(
                definition_id=definition.id,
                version=1,
                status="approved",
                input_schema={},
                output_schema={},
                step_specification=[],
                retry_policy={},
                timeout_seconds=(
                    900
                    if workflow_key.startswith("agent.") or workflow_key in LONG_RUNNING
                    else 300
                ),
            )
            session.add(version)
            await session.flush()
        return version

    async def run_schedule_now(
        self,
        session: AsyncSession,
        schedule_id: UUID,
        organization_id: UUID,
        idempotency_key: str,
        *,
        correlation_id: str,
        actor_id: UUID | None,
    ) -> tuple[WorkflowRun, bool]:
        """Run one scheduled, read-only workflow now, through the canonical run path.

        Only the explicit ``RUN_NOW_WORKFLOWS`` allowlist may run, and only while the schedule
        is active. The same key from the same schedule returns the same run (``False``), so a
        double submit starts one run. A second key while the schedule already has a queued or
        running run is refused. Returns ``(run, created)``.
        """
        schedule = await session.scalar(
            select(Schedule)
            .where(Schedule.organization_id == organization_id, Schedule.id == schedule_id)
            .with_for_update()
        )
        if schedule is None:
            raise WorkflowRunNotFoundError
        version = await session.get(WorkflowVersion, schedule.workflow_version_id)
        definition = (
            await session.get(WorkflowDefinition, version.definition_id) if version else None
        )
        if definition is None or definition.key not in RUN_NOW_WORKFLOWS:
            raise AutomationRunNotAllowedError
        if schedule.location_id is not None:
            status = await session.scalar(
                select(Location.status).where(
                    Location.organization_id == organization_id,
                    Location.id == schedule.location_id,
                )
            )
            if status in RETIRED_LOCATIONS:
                raise AutomationLocationRetiredError
        if schedule.status != "active":
            raise AutomationPausedError
        run_key = f"run-now:{schedule.id}:{idempotency_key}"
        replay = await session.scalar(
            select(WorkflowRun).where(
                WorkflowRun.organization_id == organization_id,
                WorkflowRun.idempotency_key == run_key,
            )
        )
        if replay is not None:
            return replay, False
        busy = await session.scalar(
            select(WorkflowRun.id)
            .join(WorkflowVersion, WorkflowVersion.id == WorkflowRun.workflow_version_id)
            .where(
                WorkflowRun.organization_id == organization_id,
                WorkflowVersion.definition_id == definition.id,
                WorkflowRun.location_id.is_not_distinct_from(schedule.location_id),
                WorkflowRun.status.in_(BLOCKING_STATUSES),
            )
            .limit(1)
        )
        if busy is not None:
            raise AutomationRunInProgressError
        run = await self.start_named(
            session,
            organization_id,
            definition.key,
            run_key,
            location_id=schedule.location_id,
            input_document={"schedule_id": str(schedule.id), "trigger": "run_now"},
            correlation_id=correlation_id,
            actor_id=actor_id,
        )
        await self._audit(
            session,
            event="automation.run_now.requested",
            organization_id=organization_id,
            location_id=schedule.location_id,
            actor_id=actor_id,
            resource_type="workflow_schedule",
            resource_id=schedule.id,
            correlation_id=correlation_id,
            summary=f"Automation run requested: {definition.key}.",
            metadata={"workflow_key": definition.key, "workflow_run_id": str(run.id)},
        )
        return run, True

    async def run_now_for_location(
        self,
        session: AsyncSession,
        organization_id: UUID,
        location_id: UUID,
        workflow_key: str,
        idempotency_key: str,
        *,
        correlation_id: str,
        actor_id: UUID | None,
    ) -> tuple[WorkflowRun, bool]:
        """Run one read-only workflow now for a location, with no schedule row required.

        Goes through the same run-creation path as ``run_schedule_now``. The same key returns
        the same run, and a queued or running run of this workflow for the location is
        returned instead of starting another, so a double click imports once. Returns
        ``(run, created)``.
        """
        if workflow_key not in RUN_NOW_WORKFLOWS:
            raise AutomationRunNotAllowedError
        status = await session.scalar(
            select(Location.status).where(
                Location.organization_id == organization_id, Location.id == location_id
            )
        )
        if status is None:
            raise WorkflowLocationScopeError
        if status in RETIRED_LOCATIONS:
            raise AutomationLocationRetiredError
        # Serialise concurrent clicks for this location so only one run is created.
        await session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"{workflow_key}:{location_id}", 0)
                )
            )
        )
        run_key = f"run-now:{workflow_key}:{location_id}:{idempotency_key}"
        replay = await session.scalar(
            select(WorkflowRun).where(
                WorkflowRun.organization_id == organization_id,
                WorkflowRun.idempotency_key == run_key,
            )
        )
        if replay is not None:
            return replay, False
        busy = await session.scalar(
            select(WorkflowRun)
            .join(WorkflowVersion, WorkflowVersion.id == WorkflowRun.workflow_version_id)
            .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowVersion.definition_id)
            .where(
                WorkflowRun.organization_id == organization_id,
                WorkflowDefinition.key == workflow_key,
                WorkflowRun.location_id == location_id,
                WorkflowRun.status.in_(BLOCKING_STATUSES),
            )
            .order_by(WorkflowRun.created_at.desc())
            .limit(1)
        )
        if busy is not None:
            return busy, False
        run = await self.start_named(
            session,
            organization_id,
            workflow_key,
            run_key,
            location_id=location_id,
            input_document={"trigger": "run_now"},
            correlation_id=correlation_id,
            actor_id=actor_id,
        )
        await self._audit(
            session,
            event="workflow.run_now.requested",
            organization_id=organization_id,
            location_id=location_id,
            actor_id=actor_id,
            resource_type="workflow_run",
            resource_id=run.id,
            correlation_id=correlation_id,
            summary=f"Run now requested: {workflow_key}.",
            metadata={"workflow_key": workflow_key, "workflow_run_id": str(run.id)},
        )
        return run, True

    async def find_location_run(
        self,
        session: AsyncSession,
        organization_id: UUID,
        location_id: UUID,
        workflow_key: str,
        run_id: UUID,
    ) -> WorkflowRun:
        """One run of a workflow for a location; anything else is not found."""
        run = await session.scalar(
            select(WorkflowRun)
            .join(WorkflowVersion, WorkflowVersion.id == WorkflowRun.workflow_version_id)
            .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowVersion.definition_id)
            .where(
                WorkflowRun.organization_id == organization_id,
                WorkflowRun.id == run_id,
                WorkflowRun.location_id == location_id,
                WorkflowDefinition.key == workflow_key,
            )
        )
        if run is None:
            raise WorkflowRunNotFoundError
        return run

    async def start_named(
        self,
        session: AsyncSession,
        organization_id: UUID,
        workflow_key: str,
        idempotency_key: str,
        *,
        location_id: UUID | None = None,
        input_document: dict[str, object] | None = None,
        correlation_id: str,
        actor_id: UUID | None = None,
        enqueue_job: bool = True,
    ) -> WorkflowRun:
        """Start (or idempotently resolve) a named, persisted workflow run.

        This is the only supported way to obtain a `workflow_run_id` for a
        product action. Callers never supply their own workflow_run_id: it is
        always the id of a row this method creates or resolves, scoped to the
        caller's organization and validated against the fixed workflow-type
        catalog. `workflow_key` must be one of `WORKFLOW_TYPES`; unknown keys
        are rejected before any row is created.

        Set *enqueue_job* to False when the caller intends to consume the
        reserved run through `resolve_for_consumption` and does not want a
        background worker to race for it.
        """
        if location_id is not None:
            location = await session.scalar(
                select(Location).where(
                    Location.organization_id == organization_id, Location.id == location_id
                )
            )
            if not location:
                raise WorkflowLocationScopeError
        version = await self._resolve_workflow_version(session, workflow_key)
        command = WorkflowSubmit(
            workflow_version_id=version.id,
            location_id=location_id,
            idempotency_key=idempotency_key,
            input_document=input_document or {},
        )
        try:
            run, created = await self.submit(
                session,
                organization_id,
                command,
                correlation_id,
                trigger_type="api",
                enqueue_job=enqueue_job,
                job_timeout_seconds=WORKFLOW_JOB_TIMEOUT_SECONDS.get(workflow_key),
                job_max_attempts=WORKFLOW_JOB_MAX_ATTEMPTS.get(workflow_key),
            )
        except IdempotencyConflict as error:
            raise WorkflowIdempotencyConflictError from error
        if run.product_key != WORKFLOW_TYPES[workflow_key][1]:
            run.product_key = WORKFLOW_TYPES[workflow_key][1]
            await session.flush()
        if created:
            await self._audit(
                session,
                event="workflow.run.started",
                organization_id=organization_id,
                location_id=location_id,
                actor_id=actor_id,
                resource_type="workflow_run",
                resource_id=run.id,
                correlation_id=correlation_id,
                summary=f"Workflow run started: {workflow_key}.",
                metadata={"workflow_key": workflow_key, "status": run.status},
            )
        return run

    async def resolve_for_consumption(
        self,
        session: AsyncSession,
        organization_id: UUID,
        workflow_run_id: UUID,
        expected_workflow_key: str,
        *,
        mark_running: bool = True,
    ) -> WorkflowRun:
        """Validate a workflow run before a product action consumes it.

        Rejects a run that does not exist for this organization (tenant
        isolation), was started for a different workflow type (type
        mismatch), or is not in a freshly-created/queued state (already
        consumed, completed, cancelled, expired, or otherwise stale). On
        success, the run is atomically locked and, by default, transitioned
        to `running` so it cannot be consumed a second time by another
        product action.
        """
        run = await session.scalar(
            select(WorkflowRun)
            .where(
                WorkflowRun.organization_id == organization_id, WorkflowRun.id == workflow_run_id
            )
            .with_for_update()
        )
        if not run:
            raise WorkflowRunNotFoundError
        version = await session.get(WorkflowVersion, run.workflow_version_id)
        definition = (
            await session.get(WorkflowDefinition, version.definition_id) if version else None
        )
        if not definition or definition.key != expected_workflow_key:
            raise WorkflowRunTypeMismatchError
        if run.status not in CONSUMABLE_WORKFLOW_RUN_STATUSES:
            raise WorkflowRunNotAvailableError
        if mark_running:
            run.status = "running"
            run.started_at = run.started_at or datetime.now(UTC)
            await session.flush()
        return run

    async def enqueue_consumed_run(
        self,
        session: AsyncSession,
        run: WorkflowRun,
    ) -> Job:
        """Queue a reserved run after its authoritative resource is attached.

        Product mutation endpoints first consume/lock a reservation, persist
        the publication or implementation resource, and attach that resource
        identifier to ``input_document``. Only then may this method make the
        run visible to workers. The unique job idempotency key closes races.
        """
        existing = await session.scalar(
            select(Job).where(
                Job.organization_id == run.organization_id,
                Job.workflow_run_id == run.id,
                Job.job_type == "workflow.execute",
            )
        )
        if existing is not None:
            return existing
        if run.status != "running":
            raise WorkflowRunNotAvailableError
        job = Job(
            organization_id=run.organization_id,
            workflow_run_id=run.id,
            job_type="workflow.execute",
            status="queued",
            idempotency_key=f"run:{run.id}",
            payload={"run_id": str(run.id)},
        )
        session.add(job)
        run.status = "queued"
        await session.flush()
        return job

    async def enqueue_recovery_run(
        self,
        session: AsyncSession,
        organization_id: UUID,
        workflow_run_id: UUID,
        *,
        recovery_reference: str,
        actor_id: UUID | None,
        correlation_id: str,
    ) -> Job:
        """Resume a terminal run through the canonical durable job queue.

        The workflow row lock serializes recovery requests. An already-active
        job is returned idempotently; otherwise a new bounded job is attached
        to the same workflow run instead of creating another orchestration path.
        """
        run = await session.scalar(
            select(WorkflowRun)
            .where(
                WorkflowRun.organization_id == organization_id,
                WorkflowRun.id == workflow_run_id,
            )
            .with_for_update()
        )
        if run is None:
            raise WorkflowRunNotFoundError

        active = await session.scalar(
            select(Job)
            .where(
                Job.organization_id == organization_id,
                Job.workflow_run_id == workflow_run_id,
                Job.status.in_(("queued", "claimed", "running", "retry_scheduled")),
            )
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        if active is not None:
            return active

        prior_jobs = (
            await session.scalar(
                select(func.count())
                .select_from(Job)
                .where(
                    Job.organization_id == organization_id,
                    Job.workflow_run_id == workflow_run_id,
                )
            )
        ) or 0
        job = Job(
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
            job_type="workflow.execute",
            status="queued",
            idempotency_key=f"run:{workflow_run_id}:recovery:{prior_jobs + 1}",
            payload={"run_id": str(workflow_run_id)},
        )
        session.add(job)
        run.status = "queued"
        run.failure_code = None
        run.completed_at = None
        await session.flush()
        await self._audit(
            session,
            event="workflow.run.recovery_enqueued",
            organization_id=organization_id,
            location_id=run.location_id,
            actor_id=actor_id,
            resource_type="workflow_run",
            resource_id=run.id,
            correlation_id=correlation_id,
            summary="Workflow run recovery enqueued.",
            metadata={"recovery_reference": recovery_reference, "job_id": str(job.id)},
        )
        return job

    async def enqueue_automatic_resume(
        self,
        session: AsyncSession,
        run: WorkflowRun,
        *,
        resume_key: str,
        reason_code: str,
        max_attempts: int | None = None,
    ) -> Job | None:
        """Resume a failed run once, on the system's own initiative.

        The job's idempotency key is derived from `resume_key`, so a given reason resumes a
        run at most once: a second call returns `None` and changes nothing. If the resumed
        run fails the same way, it stays failed for a person; it is never resumed again.
        """
        idempotency_key = f"run:{run.id}:auto-resume:{resume_key}"
        existing = await session.scalar(
            select(Job.id).where(
                Job.organization_id == run.organization_id,
                Job.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return None
        active = await session.scalar(
            select(Job.id).where(
                Job.organization_id == run.organization_id,
                Job.workflow_run_id == run.id,
                Job.status.in_(("queued", "claimed", "running", "retry_scheduled")),
            )
        )
        if active is not None:
            return None
        job = Job(
            organization_id=run.organization_id,
            workflow_run_id=run.id,
            job_type="workflow.execute",
            status="queued",
            idempotency_key=idempotency_key,
            payload={"run_id": str(run.id), "automatic_resume": resume_key},
        )
        if max_attempts is not None:
            job.max_attempts = max_attempts
        session.add(job)
        run.status = "queued"
        run.failure_code = None
        run.completed_at = None
        await session.flush()
        await self._audit(
            session,
            event="workflow.run.automatic_resume_enqueued",
            organization_id=run.organization_id,
            location_id=run.location_id,
            actor_id=None,
            resource_type="workflow_run",
            resource_id=run.id,
            correlation_id=f"auto-resume:{run.id}",
            summary="Workflow run resumed automatically after its wait.",
            metadata={"resume_key": resume_key, "reason_code": reason_code, "job_id": str(job.id)},
        )
        return job

    async def claim(
        self, session: AsyncSession, worker_id: str, lease_seconds: int = 60
    ) -> Job | None:
        now = datetime.now(UTC)
        while True:
            job = await session.scalar(
                select(Job)
                .where(
                    or_(
                        Job.status.in_(("queued", "retry_scheduled")),
                        (Job.status == "claimed") & (Job.lease_expires_at < now),
                    ),
                    Job.available_at <= now,
                    Job.cancellation_requested_at.is_(None),
                )
                .order_by(Job.priority, Job.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not job:
                return None

            if job.status == "claimed":
                # Lease expired. A job that already exhausted its attempts must
                # never be reclaimed; close its abandoned attempt and move it to
                # a terminal state instead of cycling forever.
                if job.attempt_count >= job.max_attempts:
                    await self._close_abandoned_attempt(session, job, now)
                    job.status = "dead_lettered"
                    job.lease_owner = None
                    job.lease_expires_at = None
                    await session.flush()
                    continue
                # Reclaim after lease expiry: close the prior attempt before
                # opening a new one so it cannot linger as ``running``.
                await self._close_abandoned_attempt(session, job, now)

            if await self._blocked_by_busy_scoped_session(session, job):
                # A sibling Hermes run already owns this (organization,
                # location, skill) scope. Defer this job to the next poll
                # instead of consuming an attempt on a failure the caller
                # cannot control -- HERMES_SCOPED_SESSION_BUSY is a scheduling
                # collision, not a fault in this job's own work.
                job.available_at = now + timedelta(seconds=15)
                await session.flush()
                continue

            job.status, job.lease_owner, job.lease_expires_at = (
                "claimed",
                worker_id,
                now + timedelta(seconds=lease_seconds),
            )
            job.attempt_count += 1
            session.add(
                JobAttempt(
                    organization_id=job.organization_id,
                    job_id=job.id,
                    attempt_number=job.attempt_count,
                    status="running",
                    worker_id=worker_id,
                )
            )
            await session.flush()
            return job

    async def _blocked_by_busy_scoped_session(self, session: AsyncSession, job: Job) -> bool:
        """True when this job's Hermes scope is already occupied.

        Only `workflow.execute` jobs can name an `agent.*` workflow key; any
        other job type is never blocked. Resolving the key requires the
        WorkflowRun -> WorkflowVersion -> WorkflowDefinition chain, since the
        job itself only carries a generic `job_type`.
        """
        if job.job_type != "workflow.execute":
            return False
        # Deferred import: apps.api.app.agents.service transitively imports
        # apps.api.app.products.seo.service, which imports ExecutionService
        # from this module -- a top-level import here would be circular.
        from apps.api.app.agents.service import has_active_agent_for_scope

        run = await session.get(WorkflowRun, job.workflow_run_id)
        if run is None:
            return False
        version = await session.get(WorkflowVersion, run.workflow_version_id)
        if version is None:
            return False
        definition = await session.get(WorkflowDefinition, version.definition_id)
        if definition is None:
            return False
        return await has_active_agent_for_scope(
            session, run.organization_id, run.location_id, definition.key
        )

    async def _close_abandoned_attempt(
        self, session: AsyncSession, job: Job, now: datetime
    ) -> None:
        """Close any open attempts so none can linger as ``running``."""
        attempts = (
            await session.scalars(
                select(JobAttempt)
                .where(
                    JobAttempt.job_id == job.id,
                    JobAttempt.status == "running",
                )
                .with_for_update()
            )
        ).all()
        for attempt in attempts:
            attempt.status = "timed_out"
            attempt.completed_at = now
            attempt.error_category = "lease_expired"
            attempt.safe_error = "LEASE_EXPIRED"

    async def sweep_abandoned_leases(
        self,
        session: AsyncSession,
        *,
        limit: int = 100,
    ) -> int:
        """Reconcile jobs whose lease expired with no live owner.

        Closes the abandoned attempt and either requeues (within
        ``max_attempts``) or dead-letters (at or beyond it). Returns the
        number of jobs reconciled.
        """
        now = datetime.now(UTC)
        jobs = (
            await session.scalars(
                select(Job)
                .where(
                    Job.status == "claimed",
                    Job.lease_expires_at < now,
                )
                .order_by(Job.created_at)
                .with_for_update(skip_locked=True)
                .limit(limit)
            )
        ).all()
        for job in jobs:
            await self._close_abandoned_attempt(session, job, now)
            if job.attempt_count >= job.max_attempts:
                job.status = "dead_lettered"
            else:
                job.status = "retry_scheduled"
                job.available_at = now + timedelta(seconds=min(3600, 2**job.attempt_count))
            job.lease_owner = None
            job.lease_expires_at = None
        await session.flush()
        return len(jobs)

    async def finish(
        self, session: AsyncSession, organization_id: UUID, job_id: UUID, outcome: JobOutcome
    ) -> Job:
        job = await session.scalar(
            select(Job)
            .where(Job.organization_id == organization_id, Job.id == job_id)
            .with_for_update()
        )
        if not job:
            raise LookupError("job not found")
        attempt = await session.scalar(
            select(JobAttempt)
            .where(JobAttempt.job_id == job.id, JobAttempt.attempt_number == job.attempt_count)
            .with_for_update()
        )
        now = datetime.now(UTC)
        if attempt:
            attempt.status, attempt.completed_at, attempt.safe_error = (
                outcome.result,
                now,
                outcome.safe_error,
            )
        if outcome.result == "succeeded":
            job.status, job.result_reference = "completed", outcome.result_reference
        elif outcome.result == "retryable_failure" and job.attempt_count < job.max_attempts:
            delay = max(min(3600, 2**job.attempt_count), outcome.retry_after_seconds or 0)
            job.status, job.available_at = ("retry_scheduled", now + timedelta(seconds=delay))
        elif outcome.result == "ambiguous":
            job.status = "dead_lettered"
        else:
            job.status = "failed" if job.attempt_count < job.max_attempts else "dead_lettered"
        job.lease_owner = job.lease_expires_at = None
        await session.flush()
        return job

    async def renew_lease(
        self,
        session: AsyncSession,
        organization_id: UUID,
        job_id: UUID,
        worker_id: str,
        lease_seconds: int,
    ) -> bool:
        """Extend a live claim with a conditional UPDATE that does not block.

        Uses a single no-lock ``UPDATE … WHERE …`` that atomically checks
        ownership and extends the lease only while the row is still claimed
        by this worker and not cancelled. Returns ``True`` when exactly one
        row was updated.
        """
        new_expiry = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        result = cast(
            "CursorResult[Any]",
            await session.execute(
                update(Job)
                .where(
                    Job.organization_id == organization_id,
                    Job.id == job_id,
                    Job.status == "claimed",
                    Job.lease_owner == worker_id,
                    Job.cancellation_requested_at.is_(None),
                )
                .values(lease_expires_at=new_expiry)
            ),
        )
        return bool(result.rowcount == 1)

    # ------------------------------------------------------------------
    # Read-model queries for Automation & Agents product surface
    # ------------------------------------------------------------------

    async def list_workflow_types(self, session: AsyncSession) -> list[dict[str, object]]:
        """Return the known workflow catalog with definition/version state.

        This is a read-only view of the fixed ``WORKFLOW_TYPES`` registry
        enriched with any persisted ``WorkflowDefinition`` / ``WorkflowVersion``
        rows for each key, so the Automation UI can show whether a workflow
        type has been activated for execution.
        """
        definitions = (await session.scalars(select(WorkflowDefinition))).all()
        versions = (
            await session.scalars(
                select(WorkflowVersion).where(WorkflowVersion.status == "approved")
            )
        ).all()
        def_by_key: dict[str, WorkflowDefinition] = {d.key: d for d in definitions}
        ver_by_def: dict[UUID, WorkflowVersion | None] = {}
        for v in versions:
            cur = ver_by_def.get(v.definition_id)
            if cur is None or v.version > cur.version:
                ver_by_def[v.definition_id] = v

        result: list[dict[str, object]] = []
        for key, (display_name, product_key) in sorted(WORKFLOW_TYPES.items()):
            if not is_tenant_workflow_key(key):
                continue
            definition = def_by_key.get(key)
            version = ver_by_def.get(definition.id) if definition else None
            result.append(
                {
                    "key": key,
                    "display_name": display_name,
                    "product_key": product_key,
                    "definition_status": definition.status if definition else "not_persisted",
                    "latest_version": version.version if version else None,
                }
            )
        return result

    async def list_runs(
        self,
        session: AsyncSession,
        organization_id: UUID,
        *,
        workflow_key: str | None = None,
        location_id: UUID | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, object]], int]:
        """Return paginated workflow runs for an organization.

        Includes the latest job and its attempts so the UI can show retry
        counts and error information without additional round-trips.
        """
        base = select(WorkflowRun).where(WorkflowRun.organization_id == organization_id)
        if workflow_key is not None:
            # Join through WorkflowVersion → WorkflowDefinition to filter by key
            base = (
                base.join(
                    WorkflowVersion,
                    WorkflowVersion.id == WorkflowRun.workflow_version_id,
                )
                .join(
                    WorkflowDefinition,
                    WorkflowDefinition.id == WorkflowVersion.definition_id,
                )
                .where(WorkflowDefinition.key == workflow_key)
            )
        if location_id is not None:
            base = base.where(WorkflowRun.location_id == location_id)
        if status is not None:
            base = base.where(WorkflowRun.status == status)

        count_q = select(func.count()).select_from(base.subquery())
        total = (await session.scalar(count_q)) or 0

        rows = (
            await session.scalars(
                base.order_by(WorkflowRun.created_at.desc()).limit(limit).offset(offset)
            )
        ).all()

        # Resolve workflow keys for all runs in one batch
        run_ids = [r.id for r in rows]
        version_ids = {r.workflow_version_id for r in rows}
        def_versions: dict[UUID, tuple[str | None, str | None]] = {}
        if version_ids:
            vers = (
                await session.scalars(
                    select(WorkflowVersion).where(WorkflowVersion.id.in_(version_ids))
                )
            ).all()
            def_ids = {v.definition_id for v in vers}
            defs: dict[UUID, WorkflowDefinition] = {}
            if def_ids:
                def_rows = (
                    await session.scalars(
                        select(WorkflowDefinition).where(WorkflowDefinition.id.in_(def_ids))
                    )
                ).all()
                defs = {d.id: d for d in def_rows}
            for v in vers:
                d = defs.get(v.definition_id)
                def_versions[v.id] = (d.key if d else None, d.name if d else None)

        # Resolve latest job for each run
        jobs: dict[UUID, Job] = {}
        if run_ids:
            # Get the most recent job per run
            job_rows = (
                await session.scalars(
                    select(Job)
                    .where(
                        Job.organization_id == organization_id,
                        Job.workflow_run_id.in_(run_ids),
                    )
                    .order_by(Job.created_at.desc())
                )
            ).all()
            seen: set[UUID] = set()
            for j in job_rows:
                if j.workflow_run_id not in seen:
                    seen.add(j.workflow_run_id)
                    jobs[j.workflow_run_id] = j

        results: list[dict[str, object]] = []
        for run in rows:
            wf_key, wf_name = def_versions.get(run.workflow_version_id, (None, None))
            job = jobs.get(run.id)
            results.append(
                {
                    "id": str(run.id),
                    "workflow_key": wf_key,
                    "workflow_name": wf_name,
                    "product_key": run.product_key,
                    "status": run.status,
                    "trigger_type": run.trigger_type,
                    "location_id": str(run.location_id) if run.location_id else None,
                    "input_document": run.input_document,
                    "output_reference": run.output_reference,
                    "failure_code": run.failure_code,
                    "correlation_id": run.correlation_id,
                    "started_at": run.started_at.isoformat() if run.started_at else None,
                    "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                    "created_at": run.created_at.isoformat() if run.created_at else None,
                    "job_status": job.status if job else None,
                    "job_attempt_count": job.attempt_count if job else None,
                    "job_max_attempts": job.max_attempts if job else None,
                    "job_last_error_category": job.last_error_category if job else None,
                }
            )
        return results, total

    async def get_run(
        self,
        session: AsyncSession,
        organization_id: UUID,
        run_id: UUID,
    ) -> dict[str, object] | None:
        """Return a single workflow run with full job/attempt detail."""
        run = await session.scalar(
            select(WorkflowRun).where(
                WorkflowRun.organization_id == organization_id,
                WorkflowRun.id == run_id,
            )
        )
        if not run:
            return None

        # Resolve workflow key
        version = await session.get(WorkflowVersion, run.workflow_version_id)
        wf_key: str | None = None
        wf_name: str | None = None
        if version:
            definition = await session.get(WorkflowDefinition, version.definition_id)
            if definition:
                wf_key = definition.key
                wf_name = definition.name

        # Get all jobs for this run
        job_rows = (
            await session.scalars(
                select(Job)
                .where(
                    Job.organization_id == organization_id,
                    Job.workflow_run_id == run_id,
                )
                .order_by(Job.created_at.desc())
            )
        ).all()

        # Get attempts for the latest job
        attempts: list[dict[str, object]] = []
        if job_rows:
            latest_job = job_rows[0]
            attempt_rows = (
                await session.scalars(
                    select(JobAttempt)
                    .where(
                        JobAttempt.organization_id == organization_id,
                        JobAttempt.job_id == latest_job.id,
                    )
                    .order_by(JobAttempt.attempt_number.desc())
                )
            ).all()
            attempts = [
                {
                    "attempt_number": a.attempt_number,
                    "status": a.status,
                    "worker_id": a.worker_id,
                    "started_at": a.started_at.isoformat() if a.started_at else None,
                    "completed_at": a.completed_at.isoformat() if a.completed_at else None,
                    "error_category": a.error_category,
                    "safe_error": a.safe_error,
                }
                for a in attempt_rows
            ]

        return {
            "id": str(run.id),
            "workflow_key": wf_key,
            "workflow_name": wf_name,
            "product_key": run.product_key,
            "status": run.status,
            "trigger_type": run.trigger_type,
            "location_id": str(run.location_id) if run.location_id else None,
            "input_document": run.input_document,
            "output_reference": run.output_reference,
            "failure_code": run.failure_code,
            "correlation_id": run.correlation_id,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "created_at": run.created_at.isoformat() if run.created_at else None,
            "jobs": [
                {
                    "id": str(j.id),
                    "job_type": j.job_type,
                    "status": j.status,
                    "attempt_count": j.attempt_count,
                    "max_attempts": j.max_attempts,
                    "last_error_category": j.last_error_category,
                    "result_reference": j.result_reference,
                    "priority": j.priority,
                    "lease_owner": j.lease_owner,
                    "available_at": j.available_at.isoformat() if j.available_at else None,
                }
                for j in job_rows
            ],
            "latest_attempts": attempts,
        }

    async def list_schedules(
        self,
        session: AsyncSession,
        organization_id: UUID,
    ) -> list[dict[str, object]]:
        """Return all schedules for an organization with workflow context."""
        schedules = (
            await session.scalars(
                select(Schedule)
                .where(
                    Schedule.organization_id == organization_id,
                )
                .order_by(Schedule.created_at.desc())
            )
        ).all()

        # Resolve workflow keys in batch
        version_ids = {s.workflow_version_id for s in schedules}
        def_lookup: dict[UUID, tuple[str, str]] = {}
        if version_ids:
            vers = (
                await session.scalars(
                    select(WorkflowVersion).where(WorkflowVersion.id.in_(version_ids))
                )
            ).all()
            def_ids = {v.definition_id for v in vers}
            defs: dict[UUID, WorkflowDefinition] = {}
            if def_ids:
                def_rows = (
                    await session.scalars(
                        select(WorkflowDefinition).where(WorkflowDefinition.id.in_(def_ids))
                    )
                ).all()
                defs = {d.id: d for d in def_rows}
            for v in vers:
                d = defs.get(v.definition_id)
                if d:
                    def_lookup[v.id] = (d.key, d.name)

        results: list[dict[str, object]] = []
        for s in schedules:
            wf_key, wf_name = def_lookup.get(s.workflow_version_id, (None, None))
            results.append(
                {
                    "id": str(s.id),
                    "key": s.key,
                    "workflow_key": wf_key,
                    "workflow_name": wf_name,
                    "cron_expression": s.cron_expression,
                    "timezone": s.timezone,
                    "status": s.status,
                    "next_run_at": s.next_run_at.isoformat() if s.next_run_at else None,
                    "last_run_at": s.last_run_at.isoformat() if s.last_run_at else None,
                    "location_id": str(s.location_id) if s.location_id else None,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                }
            )
        return results

    async def create_schedule(
        self,
        session: AsyncSession,
        organization_id: UUID,
        command: ScheduleCreate,
        *,
        correlation_id: str,
        actor_id: UUID | None = None,
    ) -> Schedule:
        """Create a recurring schedule for a known workflow type.

        The ``workflow_version_id`` is resolved from the workflow type
        catalog — callers supply ``workflow_key`` instead of an opaque
        version id.
        """
        version = await self._resolve_workflow_version(session, command.workflow_key)
        command_dict = command.model_dump(exclude={"workflow_key"})
        command_dict["workflow_version_id"] = version.id

        schedule = Schedule(
            organization_id=organization_id,
            location_id=command.location_id,
            workflow_version_id=version.id,
            key=command.key,
            cron_expression=command.cron_expression,
            timezone=command.timezone,
            status="active",
            next_run_at=command.next_run_at,
            last_run_at=None,
            version=1,
        )
        session.add(schedule)
        await session.flush()

        await self._audit(
            session,
            event="workflow.schedule.created",
            organization_id=organization_id,
            location_id=command.location_id,
            actor_id=actor_id,
            resource_type="workflow_schedule",
            resource_id=schedule.id,
            correlation_id=correlation_id,
            summary=f"Schedule created: {command.key} ({command.cron_expression})",
            metadata={
                "workflow_key": command.workflow_key,
                "cron_expression": command.cron_expression,
                "timezone": command.timezone,
            },
        )
        return schedule

    async def update_schedule(
        self,
        session: AsyncSession,
        organization_id: UUID,
        schedule_id: UUID,
        command: ScheduleUpdate,
        *,
        correlation_id: str,
        actor_id: UUID | None = None,
    ) -> Schedule | None:
        """Update schedule status, cron expression, or next run time."""
        schedule = await session.scalar(
            select(Schedule)
            .where(
                Schedule.organization_id == organization_id,
                Schedule.id == schedule_id,
            )
            .with_for_update()
        )
        if not schedule:
            return None

        if command.status is not None:
            schedule.status = command.status
        if command.cron_expression is not None:
            schedule.cron_expression = command.cron_expression
        if command.next_run_at is not None:
            schedule.next_run_at = command.next_run_at
        if command.timezone is not None:
            schedule.timezone = command.timezone

        await session.flush()

        # Resolve workflow key for audit
        version = await session.get(WorkflowVersion, schedule.workflow_version_id)
        wf_key: str | None = None
        if version:
            definition = await session.get(WorkflowDefinition, version.definition_id)
            if definition:
                wf_key = definition.key

        await self._audit(
            session,
            event="workflow.schedule.updated",
            organization_id=organization_id,
            location_id=schedule.location_id,
            actor_id=actor_id,
            resource_type="workflow_schedule",
            resource_id=schedule.id,
            correlation_id=correlation_id,
            summary=f"Schedule updated: {schedule.key} (status={schedule.status})",
            metadata={
                "workflow_key": wf_key,
                "status": schedule.status,
                "cron_expression": schedule.cron_expression,
            },
        )
        return schedule
