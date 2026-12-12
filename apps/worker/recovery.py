"""Self-healing reconciliation for the production durable worker.

The worker queue and Hermes agent projection are deliberately separate durable
state machines. A process loss can therefore leave a workflow/job terminal
while its AgentRun still looks active. This module reconciles those boundaries
without weakening the one-active-Hermes-run safety invariant.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.app.agents.hermes_client import HermesRuntimeError
from apps.api.app.agents.models import AgentRun, AgentSession
from apps.api.app.agents.safety import safe_event_document
from apps.api.app.agents.service import (
    ACTIVE_AGENT_STATUSES,
    build_hermes_runs_client,
    has_active_agent_for_scope,
)
from apps.api.app.ai.models import AIExecution
from apps.api.app.config import Settings
from apps.api.app.execution.contracts import JobOutcome
from apps.api.app.execution.models import (
    Job,
    JobAttempt,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowVersion,
)
from apps.api.app.execution.service import WORKFLOW_JOB_MAX_ATTEMPTS, ExecutionService
from apps.api.app.organizations.enums import OrganizationStatus
from apps.api.app.organizations.models import Organization
from apps.api.app.products.content.models import ContentPublication
from apps.api.app.products.gbp.operations_models import GBPPostPublication
from apps.api.app.products.gbp.operations_service import GBPOperationsService, settlement_code
from apps.api.app.products.reviews.models import ReviewResponseRevision
from apps.api.app.products.reviews.publish_handler import VERIFY_ONLY_SAFE_ERRORS
from apps.api.app.products.reviews.service import ReviewService
from apps.api.app.products.seo.models import SEOCrawlRun, SEOWebsite
from apps.api.app.products.seo.orchestration import SEOOrchestrationService

logger = logging.getLogger(__name__)

ACTIVE_JOB_STATUSES = {
    "queued",
    "claimed",
    "running",
    "retry_scheduled",
    "waiting_approval",
}
TERMINAL_JOB_STATUSES = {"completed", "cancelled", "failed", "dead_lettered"}
REVIEW_VERIFICATION_FAILURES = {
    "VERIFICATION_REREAD_FAILED",
    "VERIFICATION_CONTENT_MISMATCH",
    # Google had not shown the reply yet when the retries ran out. Verification is read-only,
    # so asking again later is safe, and a reply that never appears keeps the run failed.
    "VERIFICATION_CONTENT_PENDING",
}
RECOVERABLE_FAILURES = {
    "HERMES_SCOPED_SESSION_BUSY",
    "SEO_ACTIVE_WEBSITE_MISSING",
    *REVIEW_VERIFICATION_FAILURES,
}


# Vercel refuses to build for 24 hours after its deployment limit is hit; the extra minutes
# keep the one resume from landing just inside the window.
CONTENT_DEPLOY_RATE_LIMIT_WINDOW = timedelta(hours=24, minutes=5)
REVIEW_REPLY_SUPERSEDED = "REVIEW_REPLY_SUPERSEDED"
CONTENT_DEPLOY_RESUME_KEY = "content-deploy-rate-limit"
CONTENT_DEPLOY_RESUME_MAX_ATTEMPTS = 30  # same budget as an operator-initiated resume


def _retired_organization_ids() -> Any:
    """Organizations recovery must never start new work for.

    Archived clients have been retired, and removed ones (or ones being removed, which are
    always archived) have had their data deleted. Recovery is for live clients: re-queuing a
    failed run for a retired one would resume provider activity the removal exists to stop.
    """
    return select(Organization.id).where(
        or_(
            Organization.status == OrganizationStatus.ARCHIVED,
            Organization.removed_at.is_not(None),
        )
    )


def _hermes_run_missing(exc: HermesRuntimeError) -> bool:
    """Recognize a purged Hermes run without weakening other provider failures."""
    return exc.safe_code == "HERMES_HTTP_ERROR" and str(exc).endswith("404")


def _job_is_active(job: Job | None, now: datetime) -> bool:
    if job is None or job.cancellation_requested_at is not None:
        return False
    if job.status not in ACTIVE_JOB_STATUSES:
        return False
    if job.attempt_count >= job.max_attempts and job.status in {"queued", "retry_scheduled"}:
        return False
    if job.status == "claimed" and job.lease_expires_at is not None:
        return job.lease_expires_at >= now
    return True


async def _latest_job(session: AsyncSession, run: WorkflowRun) -> Job | None:
    latest_job: Job | None = await session.scalar(
        select(Job)
        .where(
            Job.organization_id == run.organization_id,
            Job.workflow_run_id == run.id,
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    return latest_job


async def _latest_error(session: AsyncSession, job: Job) -> str | None:
    attempt = await session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.organization_id == job.organization_id,
            JobAttempt.job_id == job.id,
        )
        .order_by(JobAttempt.attempt_number.desc())
        .limit(1)
    )
    return attempt.safe_error if attempt is not None else None


async def reconcile_exhausted_workflows(
    session: AsyncSession,
    *,
    limit: int = 200,
) -> int:
    """Close impossible retries and make workflow state agree with terminal jobs."""
    now = datetime.now(UTC)
    changed = 0

    exhausted_jobs = (
        await session.scalars(
            select(Job)
            .where(
                Job.status == "retry_scheduled",
                Job.attempt_count >= Job.max_attempts,
            )
            .order_by(Job.created_at)
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    ).all()
    for exhausted_job in exhausted_jobs:
        exhausted_job.status = "dead_lettered"
        exhausted_job.lease_owner = None
        exhausted_job.lease_expires_at = None
        changed += 1

    runs = (
        await session.scalars(
            select(WorkflowRun)
            .where(WorkflowRun.status.in_(("queued", "running", "retry_scheduled")))
            .order_by(WorkflowRun.updated_at)
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    ).all()
    for run in runs:
        latest_job = await _latest_job(session, run)
        if (
            latest_job is None
            or _job_is_active(latest_job, now)
            or latest_job.status not in TERMINAL_JOB_STATUSES
        ):
            continue
        if latest_job.status == "completed":
            run.status = "completed"
            run.completed_at = run.completed_at or now
            run.output_reference = run.output_reference or latest_job.result_reference
            run.failure_code = None
        elif latest_job.status == "cancelled":
            run.status = "cancelled"
            run.cancelled_at = run.cancelled_at or now
        else:
            run.status = "failed"
            run.completed_at = run.completed_at or now
            run.failure_code = (await _latest_error(session, latest_job)) or run.failure_code
        changed += 1

    await session.flush()
    return changed


async def settle_confirmed_review_replies(
    session: AsyncSession,
    *,
    limit: int = 200,
) -> int:
    """Complete failed review-reply runs whose reply Google later confirmed.

    A reply can show up after the run's retries ran out: the run ended `failed` with a
    verification code, and a later pass (ingestion, a read-only re-verification, an operator
    action) then confirmed the reply and published the response. The run must end with the
    real outcome, so a failed run whose response is now `published` is completed. A run whose
    reply did not publish is left failed. A run whose reply was superseded by a published
    revision of the same review is completed with `REVIEW_REPLY_SUPERSEDED`.
    """
    runs = (
        await session.scalars(
            select(WorkflowRun)
            .join(WorkflowVersion, WorkflowVersion.id == WorkflowRun.workflow_version_id)
            .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowVersion.definition_id)
            .where(
                WorkflowDefinition.key == "reviews.publish_response",
                WorkflowRun.status == "failed",
                WorkflowRun.failure_code.in_(VERIFY_ONLY_SAFE_ERRORS),
            )
            .order_by(WorkflowRun.updated_at)
            .with_for_update(skip_locked=True, of=WorkflowRun)
            .limit(limit)
        )
    ).all()
    settled = 0
    now = datetime.now(UTC)
    for run in runs:
        raw = run.input_document.get("response_id")
        try:
            response_id = UUID(str(raw))
        except (TypeError, ValueError):
            continue
        response = await session.scalar(
            select(ReviewResponseRevision).where(
                ReviewResponseRevision.organization_id == run.organization_id,
                ReviewResponseRevision.id == response_id,
                ReviewResponseRevision.status.in_(("published", "superseded")),
            )
        )
        if response is None:
            continue
        safe_error: str | None = None
        if response.status == "superseded":
            # Retired because another revision of the same review is published: the review is
            # answered, so this run is settled with its own typed code rather than left failed.
            answered = await session.scalar(
                select(ReviewResponseRevision.id).where(
                    ReviewResponseRevision.organization_id == run.organization_id,
                    ReviewResponseRevision.review_id == response.review_id,
                    ReviewResponseRevision.id != response.id,
                    ReviewResponseRevision.status == "published",
                )
            )
            if answered is None:
                continue
            safe_error = REVIEW_REPLY_SUPERSEDED
        outcome = JobOutcome(
            result="succeeded", result_reference=f"response:{response_id}", safe_error=safe_error
        )
        run.status = "completed"
        run.completed_at = now
        run.output_reference = outcome.result_reference
        run.failure_code = None
        await ExecutionService().record_run_outcome(
            session, run, "reviews.publish_response", outcome
        )
        settled += 1
    await session.flush()
    return settled


async def settle_unpublished_gbp_post_runs(
    session: AsyncSession,
    *,
    limit: int = 200,
) -> int:
    """Settle failed or escalated publish runs whose post was retired.

    A post Google does not show (`not_published`) or that an operator discarded or reposted is
    finished: it will never be published by that run. The run is settled through the canonical
    outcome path with a typed code, so it stops counting as a failure and is not mistaken for a
    publication. Runs whose publication is still live are left alone.
    """
    rows = (
        await session.execute(
            select(WorkflowRun, GBPPostPublication)
            .join(
                GBPPostPublication,
                (GBPPostPublication.organization_id == WorkflowRun.organization_id)
                & (GBPPostPublication.workflow_run_id == WorkflowRun.id),
            )
            .join(WorkflowVersion, WorkflowVersion.id == WorkflowRun.workflow_version_id)
            .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowVersion.definition_id)
            .where(
                WorkflowDefinition.key == "gbp.publish_post",
                WorkflowRun.status.in_(("failed", "escalated")),
                GBPPostPublication.status.in_(("not_published", "discarded")),
            )
            .order_by(WorkflowRun.updated_at)
            .with_for_update(skip_locked=True, of=WorkflowRun)
            .limit(limit)
        )
    ).all()
    settled = 0
    for run, publication in rows:
        code = settlement_code(publication.status, publication.safe_error_code)
        if code is None:
            continue
        if await ExecutionService().settle_cancelled(session, run, "gbp.publish_post", code):
            settled += 1
    await session.flush()
    return settled


async def resume_rate_limited_content_deploys(
    session: AsyncSession,
    *,
    limit: int = 50,
    now: datetime | None = None,
) -> int:
    """Resume each rate-limited content deploy once, after the provider's window.

    A run that ended `CONTENT_DEPLOYMENT_RATE_LIMITED` is waiting on Vercel, not broken.
    Once the window has passed it gets exactly one automatic resume (the job key makes
    that permanent). If Vercel limits it again, the run stays failed for a person: no loop.
    """
    current = now or datetime.now(UTC)
    runs = (
        await session.scalars(
            select(WorkflowRun)
            .join(WorkflowVersion, WorkflowVersion.id == WorkflowRun.workflow_version_id)
            .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowVersion.definition_id)
            .where(
                WorkflowDefinition.key == "content.publish",
                WorkflowRun.status == "failed",
                WorkflowRun.failure_code == "CONTENT_DEPLOYMENT_RATE_LIMITED",
                WorkflowRun.organization_id.not_in(_retired_organization_ids()),
            )
            .order_by(WorkflowRun.updated_at)
            .with_for_update(skip_locked=True, of=WorkflowRun)
            .limit(limit)
        )
    ).all()
    resumed = 0
    for run in runs:
        publication = await session.scalar(
            select(ContentPublication).where(
                ContentPublication.organization_id == run.organization_id,
                ContentPublication.workflow_run_id == run.id,
                ContentPublication.status == "deployment_pending",
                ContentPublication.safe_error_code == "CONTENT_DEPLOYMENT_RATE_LIMITED",
            )
        )
        if publication is None:
            continue
        limited_at = run.completed_at or run.updated_at
        if current - limited_at < CONTENT_DEPLOY_RATE_LIMIT_WINDOW:
            continue
        job = await ExecutionService().enqueue_automatic_resume(
            session,
            run,
            resume_key=CONTENT_DEPLOY_RESUME_KEY,
            reason_code="CONTENT_DEPLOYMENT_RATE_LIMITED",
            max_attempts=CONTENT_DEPLOY_RESUME_MAX_ATTEMPTS,
        )
        if job is not None:
            resumed += 1
    return resumed


async def reconcile_ambiguous_gbp_posts(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    limit: int = 50,
    progress: Callable[[], None] = lambda: None,
) -> int:
    """Re-read Google for posts whose publish result was ambiguous, one transaction each."""
    service = GBPOperationsService()
    async with sessions() as session:
        candidates = await service.ambiguous_post_publication_ids(session, limit=limit)
    settled = 0
    for organization_id, publication_id in candidates:
        progress()
        try:
            async with sessions() as session, session.begin():
                outcome = await service.auto_reconcile_ambiguous_post(
                    session, settings, organization_id, publication_id
                )
        except Exception:
            logger.exception(
                "GBP ambiguous post reconciliation failed",
                extra={
                    "event_name": "gbp.post.auto_reconcile_failed",
                    "publication_id": str(publication_id),
                },
            )
            continue
        if outcome in {"published", "not_published"}:
            settled += 1
    settled += await _reconcile_accepted_gbp_posts(
        sessions, settings, service, limit=limit, progress=progress
    )
    return settled


async def _reconcile_accepted_gbp_posts(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    service: GBPOperationsService,
    *,
    limit: int,
    progress: Callable[[], None],
) -> int:
    """Re-read posts Google accepted but has not confirmed LIVE, one transaction each."""
    async with sessions() as session:
        candidates = await service.accepted_post_publication_ids(session, limit=limit)
    settled = 0
    for organization_id, publication_id in candidates:
        progress()
        try:
            async with sessions() as session, session.begin():
                outcome = await service.auto_reconcile_accepted_post(
                    session, settings, organization_id, publication_id
                )
        except Exception:
            logger.exception(
                "GBP accepted post reconciliation failed",
                extra={
                    "event_name": "gbp.post.auto_reconcile_accepted_failed",
                    "publication_id": str(publication_id),
                },
            )
            continue
        if outcome in {"verifying", "failed", "not_published"}:
            settled += 1
    return settled


async def reconcile_orphaned_crawl_runs(
    session: AsyncSession,
    *,
    limit: int = 200,
) -> int:
    """Close crawl runs stuck `queued`/`running` with no live execution job.

    The one-shot migration `20260815_0001_reconcile_orphaned_jobs` repaired
    the rows poisoned before `ExecutionService.claim` enforced
    `attempt_count < max_attempts`. This is the recurring counterpart: any
    later crawl run left `queued` or `running` because its job was lost
    (worker crash, dead-lettered job, cancelled workflow) gets the same
    truthful `error` terminal state instead of hanging forever.
    """
    now = datetime.now(UTC)
    changed = 0
    stuck_runs = (
        await session.scalars(
            select(SEOCrawlRun)
            .where(SEOCrawlRun.status.in_(("queued", "running")))
            .order_by(SEOCrawlRun.created_at)
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    ).all()
    for crawl_run in stuck_runs:
        active_job = await session.scalar(
            select(Job.id).where(
                Job.organization_id == crawl_run.organization_id,
                Job.workflow_run_id == crawl_run.workflow_run_id,
                Job.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
        if active_job is not None:
            continue
        crawl_run.status = "error"
        crawl_run.stop_reason = "Orphaned crawl reconciled: no live execution job"
        crawl_run.completed_at = crawl_run.completed_at or now
        changed += 1
    await session.flush()
    return changed


async def _orphan_snapshot(
    sessions: async_sessionmaker[AsyncSession],
    agent_run_id: UUID,
) -> tuple[UUID, UUID, str | None] | None:
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        agent_run = await session.scalar(
            select(AgentRun).where(AgentRun.id == agent_run_id).with_for_update()
        )
        if agent_run is None or agent_run.status not in ACTIVE_AGENT_STATUSES:
            return None
        workflow = await session.get(WorkflowRun, agent_run.workflow_run_id)
        if workflow is None:
            return None
        job = await _latest_job(session, workflow)
        if _job_is_active(job, now):
            return None
        return agent_run.organization_id, workflow.id, agent_run.hermes_run_id


async def _apply_agent_terminal(
    sessions: async_sessionmaker[AsyncSession],
    agent_run_id: UUID,
    remote_status: str,
    *,
    safe_error: str | None = None,
    remote: dict[str, Any] | None = None,
) -> bool:
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        agent_run = await session.scalar(
            select(AgentRun).where(AgentRun.id == agent_run_id).with_for_update()
        )
        if agent_run is None or agent_run.status not in ACTIVE_AGENT_STATUSES:
            return False
        workflow = await session.get(WorkflowRun, agent_run.workflow_run_id)
        if workflow is None:
            return False
        job = await _latest_job(session, workflow)
        if _job_is_active(job, now):
            return False

        if remote_status == "completed":
            agent_run.status = "completed"
            agent_run.safe_error_code = None
            workflow.status = "completed"
            workflow.failure_code = None
            workflow.output_reference = f"agent-run:{agent_run.id}"
            workflow.completed_at = now
            if remote is not None:
                document = safe_event_document(
                    {
                        "event": "run.completed",
                        "output": remote.get("output"),
                        "usage": remote.get("usage", {}),
                    }
                )
                if document is not None:
                    output = document.get("output")
                    agent_run.final_output = (
                        {"text": output} if output is not None else {"text": ""}
                    )
                    usage = document.get("usage")
                    if isinstance(usage, dict):
                        input_tokens = usage.get("input_tokens")
                        output_tokens = usage.get("output_tokens")
                        agent_run.input_tokens = (
                            int(input_tokens) if isinstance(input_tokens, int) else None
                        )
                        agent_run.output_tokens = (
                            int(output_tokens) if isinstance(output_tokens, int) else None
                        )
        elif remote_status == "cancelled":
            agent_run.status = "cancelled"
            agent_run.safe_error_code = safe_error
            workflow.status = "cancelled"
            workflow.cancelled_at = now
            workflow.failure_code = safe_error
        else:
            agent_run.status = "failed"
            agent_run.safe_error_code = safe_error or "HERMES_ORPHANED_RUN"
            workflow.status = "failed"
            workflow.failure_code = agent_run.safe_error_code
            workflow.completed_at = now

        agent_run.completed_at = now
        if remote_status != "completed":
            scoped_session = await session.get(AgentSession, agent_run.agent_session_id)
            if scoped_session is not None:
                scoped_session.status = "expired"

        if agent_run.ai_execution_id is not None:
            execution = await session.get(AIExecution, agent_run.ai_execution_id)
            if execution is not None:
                execution.status = (
                    "completed" if remote_status == "completed" else "provider_failed"
                )
                execution.safe_error_code = agent_run.safe_error_code
                execution.output_document = agent_run.final_output
                execution.completed_at = now
        await session.flush()
        return True


async def _mark_agent_recovery_state(
    sessions: async_sessionmaker[AsyncSession],
    agent_run_id: UUID,
    *,
    status: str | None = None,
    safe_error: str,
) -> None:
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        agent_run = await session.scalar(
            select(AgentRun).where(AgentRun.id == agent_run_id).with_for_update()
        )
        if agent_run is None or agent_run.status not in ACTIVE_AGENT_STATUSES:
            return
        workflow = await session.get(WorkflowRun, agent_run.workflow_run_id)
        if workflow is None:
            return
        job = await _latest_job(session, workflow)
        if _job_is_active(job, now):
            return
        if status is not None:
            agent_run.status = status
        agent_run.safe_error_code = safe_error
        await session.flush()


async def reconcile_orphaned_agent_runs(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    limit: int = 50,
    progress: Callable[[], None] = lambda: None,
) -> int:
    """Recover active AgentRuns whose durable worker job no longer exists.

    A known remote run is reconciled or stopped before the local scoped-session
    lock is released. An AgentRun with no remote identity is failed closed and
    its transcript is expired so the next legitimate run gets a clean session.
    """
    async with sessions() as session:
        candidate_ids = list(
            await session.scalars(
                select(AgentRun.id)
                .where(AgentRun.status.in_(ACTIVE_AGENT_STATUSES))
                .order_by(AgentRun.created_at)
                .limit(limit)
            )
        )

    if not candidate_ids:
        return 0

    try:
        client = build_hermes_runs_client(settings)
    except HermesRuntimeError:
        return 0

    changed = 0
    for agent_run_id in candidate_ids:
        progress()
        snapshot = await _orphan_snapshot(sessions, agent_run_id)
        if snapshot is None:
            continue
        _organization_id, _workflow_run_id, hermes_run_id = snapshot
        if not hermes_run_id:
            if await _apply_agent_terminal(
                sessions,
                agent_run_id,
                "failed",
                safe_error="HERMES_ORPHANED_LOCAL_RUN",
            ):
                changed += 1
            continue

        try:
            remote = await client.get_run(hermes_run_id)
        except HermesRuntimeError as exc:
            if _hermes_run_missing(exc):
                if await _apply_agent_terminal(
                    sessions,
                    agent_run_id,
                    "failed",
                    safe_error="HERMES_ORPHANED_REMOTE_RUN_MISSING",
                ):
                    changed += 1
                continue
            await _mark_agent_recovery_state(
                sessions,
                agent_run_id,
                safe_error="HERMES_RECOVERY_UNAVAILABLE",
            )
            continue

        remote_status = str(remote.get("status") or "")
        if remote_status in {"completed", "failed", "cancelled"}:
            if await _apply_agent_terminal(
                sessions,
                agent_run_id,
                remote_status,
                safe_error="HERMES_RUN_FAILED" if remote_status == "failed" else None,
                remote=remote,
            ):
                changed += 1
            continue

        progress()
        try:
            await client.stop(hermes_run_id)
        except HermesRuntimeError as exc:
            if _hermes_run_missing(exc):
                if await _apply_agent_terminal(
                    sessions,
                    agent_run_id,
                    "failed",
                    safe_error="HERMES_ORPHANED_REMOTE_RUN_MISSING",
                ):
                    changed += 1
                continue
            await _mark_agent_recovery_state(
                sessions,
                agent_run_id,
                safe_error="HERMES_RECOVERY_STOP_FAILED",
            )
            continue
        await _mark_agent_recovery_state(
            sessions,
            agent_run_id,
            status="stopping",
            safe_error="HERMES_ORPHANED_REMOTE_RUN_STOPPING",
        )
        changed += 1

    return changed


async def _workflow_definition(
    session: AsyncSession,
    run: WorkflowRun,
) -> tuple[WorkflowVersion, WorkflowDefinition] | None:
    version = await session.get(WorkflowVersion, run.workflow_version_id)
    if version is None:
        return None
    definition = await session.get(WorkflowDefinition, version.definition_id)
    if definition is None:
        return None
    return version, definition


async def _review_verification_recoverable(
    session: AsyncSession,
    run: WorkflowRun,
) -> bool:
    """Prove an old Reviews failure can only perform read-only verification."""
    if run.failure_code not in REVIEW_VERIFICATION_FAILURES:
        return False
    response_id_raw = run.input_document.get("response_id")
    if not response_id_raw:
        return False
    try:
        response_id = UUID(str(response_id_raw))
    except (TypeError, ValueError):
        return False
    response = await session.scalar(
        select(ReviewResponseRevision).where(
            ReviewResponseRevision.organization_id == run.organization_id,
            ReviewResponseRevision.id == response_id,
            ReviewResponseRevision.status == "reconciliation_required",
            ReviewResponseRevision.safe_error_code == run.failure_code,
        )
    )
    return response is not None


async def requeue_recoverable_failures(
    session: AsyncSession,
    *,
    limit: int = 50,
) -> int:
    """Retry the newest safe failure per workflow scope once prerequisites recover.

    Provider writes are never auto-replayed. Historical review publication
    failures are eligible only when their durable response state proves the
    original write already crossed the provider boundary; the replacement
    handler then performs read-only verification.
    """
    runs = (
        await session.scalars(
            select(WorkflowRun)
            .where(
                WorkflowRun.status == "failed",
                WorkflowRun.failure_code.in_(RECOVERABLE_FAILURES),
                WorkflowRun.organization_id.not_in(_retired_organization_ids()),
            )
            .order_by(WorkflowRun.updated_at.desc())
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    ).all()
    created = 0
    seen_scopes: set[tuple[UUID, UUID | None, str]] = set()
    for run in runs:
        resolved = await _workflow_definition(session, run)
        if resolved is None:
            continue
        version, definition = resolved
        scope_suffix = definition.key
        if definition.key == "reviews.publish_response":
            response_id = run.input_document.get("response_id")
            scope_suffix = f"{definition.key}:{response_id}"
        scope = (run.organization_id, run.location_id, scope_suffix)
        if scope in seen_scopes:
            continue
        seen_scopes.add(scope)

        if run.failure_code == "HERMES_SCOPED_SESSION_BUSY":
            if not definition.key.startswith("agent."):
                continue
            if await has_active_agent_for_scope(
                session, run.organization_id, run.location_id, definition.key
            ):
                continue
        elif run.failure_code == "SEO_ACTIVE_WEBSITE_MISSING":
            if definition.key != "seo.crawl_or_analysis":
                continue
            website_scope = (
                SEOWebsite.location_id == run.location_id
                if run.location_id is not None
                else SEOWebsite.location_id.is_(None)
            )
            website = await session.scalar(
                select(SEOWebsite.id).where(
                    SEOWebsite.organization_id == run.organization_id,
                    SEOWebsite.status == "active",
                    website_scope,
                )
            )
            if website is None:
                continue
        elif run.failure_code in REVIEW_VERIFICATION_FAILURES:
            if definition.key != "reviews.publish_response":
                continue
            if not await _review_verification_recoverable(session, run):
                continue

        failure_code = run.failure_code
        if failure_code is None:
            continue
        recovery_key = f"run:{run.id}:auto-recovery:{failure_code.lower()}"
        existing = await session.scalar(
            select(Job.id).where(
                Job.organization_id == run.organization_id,
                Job.idempotency_key == recovery_key,
            )
        )
        if existing is not None:
            continue
        active_job = await _latest_job(session, run)
        if _job_is_active(active_job, datetime.now(UTC)):
            continue

        is_agent = definition.key.startswith("agent.")
        max_attempts = 5 if is_agent else WORKFLOW_JOB_MAX_ATTEMPTS.get(definition.key, 3)
        timeout_seconds = max(version.timeout_seconds, 900) if is_agent else version.timeout_seconds
        session.add(
            Job(
                organization_id=run.organization_id,
                workflow_run_id=run.id,
                job_type="workflow.execute",
                status="queued",
                idempotency_key=recovery_key,
                payload={"run_id": str(run.id), "automatic_recovery": True},
                max_attempts=max_attempts,
                timeout_seconds=timeout_seconds,
            )
        )
        run.status = "queued"
        run.failure_code = None
        run.completed_at = None
        created += 1

    await session.flush()
    return created


async def reconcile_worker_state(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    progress: Callable[[], None] = lambda: None,
) -> dict[str, int]:
    """Run all bounded recovery passes in dependency order."""
    async with sessions() as session, session.begin():
        workflows = await reconcile_exhausted_workflows(session)
        workflows += await settle_confirmed_review_replies(session)
        workflows += await settle_unpublished_gbp_post_runs(session)
        workflows += await ReviewService().supersede_mismatched_responses(session)
        crawl_runs = await reconcile_orphaned_crawl_runs(session)
        workflows += await SEOOrchestrationService().supersede_by_live_change(
            session, correlation_id="worker-recovery"
        )

    progress()
    agents = await reconcile_orphaned_agent_runs(sessions, settings, progress=progress)
    progress()

    # Agent reconciliation may have released a scoped-session blocker. Normalize
    # workflow state once more, then safely requeue only the whitelisted cases.
    async with sessions() as session, session.begin():
        workflows += await reconcile_exhausted_workflows(session)
        workflows += await settle_confirmed_review_replies(session)
        requeued = await requeue_recoverable_failures(session)
        requeued += await resume_rate_limited_content_deploys(session)

    progress()
    gbp_posts = await reconcile_ambiguous_gbp_posts(sessions, settings, progress=progress)

    return {
        "workflows": workflows,
        "agents": agents,
        "requeued": requeued,
        "crawl_runs": crawl_runs,
        "gbp_posts": gbp_posts,
    }
