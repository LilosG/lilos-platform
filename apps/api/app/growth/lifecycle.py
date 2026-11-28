"""Durable scheduler-owned advancement for approved Growth initiatives.

This service does not create a second execution plane. It projects durable child
workflow and product-artifact state back into Growth, delegates newly dependency-
ready product agent actions, and measures matured completed actions from persisted
provider evidence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.app.growth.artifacts import GrowthArtifactLifecycleService
from apps.api.app.growth.measurement import GrowthMeasurementService
from apps.api.app.growth.models import GrowthInitiative
from apps.api.app.growth.service import GrowthService


@dataclass(frozen=True, slots=True)
class GrowthLifecycleSweepResult:
    scanned: int = 0
    reconciled: int = 0
    artifact_transitions: int = 0
    dispatched: int = 0
    measurement_scanned: int = 0
    measured: int = 0
    measurement_pending: int = 0
    measurement_manual: int = 0
    measurement_inconclusive: int = 0


class GrowthLifecycleService:
    """Advance execution and outcome measurement without operator lifecycle clicks."""

    def __init__(
        self,
        growth: GrowthService | None = None,
        artifacts: GrowthArtifactLifecycleService | None = None,
        measurement: GrowthMeasurementService | None = None,
    ) -> None:
        self.growth = growth or GrowthService()
        self.artifacts = artifacts or GrowthArtifactLifecycleService()
        self.measurement = measurement or GrowthMeasurementService()

    async def advance_batch(
        self,
        session: AsyncSession,
        *,
        limit: int = 100,
        progress: Callable[[], None] = lambda: None,
    ) -> GrowthLifecycleSweepResult:
        bounded_limit = min(max(limit, 1), 500)
        initiatives = list(
            await session.scalars(
                select(GrowthInitiative)
                .where(GrowthInitiative.status.in_(("approved", "executing")))
                .order_by(GrowthInitiative.updated_at, GrowthInitiative.id)
                .limit(bounded_limit)
            )
        )

        reconciled = 0
        artifact_transitions = 0
        dispatched = 0
        for candidate in initiatives:
            progress()
            initiative = await self.growth.reconcile(
                session,
                candidate.organization_id,
                candidate.id,
            )
            reconciled += 1

            transitioned = await self.artifacts.reconcile_waiting_actions(
                session,
                candidate.organization_id,
                candidate.id,
            )
            artifact_transitions += transitioned
            if transitioned:
                initiative = await self.growth.reconcile(
                    session,
                    candidate.organization_id,
                    candidate.id,
                )
                reconciled += 1

            if initiative.status not in {"approved", "executing"}:
                continue
            if initiative.approved_by_user_id is None:
                continue
            newly_dispatched = await self.growth.dispatch_ready(
                session,
                initiative.organization_id,
                initiative.id,
                actor_id=initiative.approved_by_user_id,
                correlation_id=f"growth-lifecycle-{initiative.id}"[:64],
            )
            dispatched += len(newly_dispatched)

        progress()
        measurement = await self.measurement.measure_ready_batch(
            session,
            limit=bounded_limit,
        )
        return GrowthLifecycleSweepResult(
            scanned=len(initiatives),
            reconciled=reconciled,
            artifact_transitions=artifact_transitions,
            dispatched=dispatched,
            measurement_scanned=measurement.scanned,
            measured=measurement.measured,
            measurement_pending=measurement.pending,
            measurement_manual=measurement.manual,
            measurement_inconclusive=measurement.inconclusive,
        )
