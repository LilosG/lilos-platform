"""Reviews ingestion from a connected Google Business Profile location.

Resolves the GBP provider mapping for a platform location, pulls the current
review list via the legacy My Business v4 API, and ingests each review through
the existing ``ReviewService.ingest`` idempotent path.  This is the production
read-side counterpart to the response publication write path — it does NOT
publish any reply and preserves the approval workflow before publication.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.app.audit.contracts import AuditEventCreate
from apps.api.app.audit.enums import AuditActorType, AuditResult
from apps.api.app.audit.metadata import JsonValue
from apps.api.app.audit.models import AuditEvent
from apps.api.app.audit.service import AuditEventService
from apps.api.app.config import Settings
from apps.api.app.integrations.adapter_factory import gbp_adapter
from apps.api.app.integrations.connection_service import GBPConnectionService
from apps.api.app.integrations.models import ProviderResourceMapping
from apps.api.app.products.gbp.adapter import GBPAdapter
from apps.api.app.products.gbp.models import GBPAccount, GBPLocation
from apps.api.app.products.gbp.resource_names import v4_location_parent
from apps.api.app.products.reviews.models import Review, ReviewResponseRevision, ReviewRevision
from apps.api.app.products.reviews.service import (
    PROVIDER_OBSERVED_TYPE,
    PROVIDER_REPLY_STATE_UNSPECIFIED,
    REVIEW_ARCHIVED,
    REVIEW_REMOVED,
    ProviderReplyObservation,
    ReviewerObservation,
    ReviewService,
    lilos_publication_confirmation_lifecycle,
    provider_reply_hash,
)

PROVIDER_KEY = "google_business_profile"
# A sync that would remove more than this share of a location's active reviews, and more than
# the minimum count, is far more likely a bad or partial provider answer than a real purge.
MASS_MISSING_SHARE = 0.25
MASS_MISSING_MINIMUM = 10


class ReviewSyncCode(StrEnum):
    """Typed outcomes of comparing a complete provider list with what LILOs holds."""

    MASS_MISSING = "REVIEW_SYNC_MASS_MISSING"
    REMOVED_FROM_PROVIDER = "REVIEW_REMOVED_FROM_PROVIDER"


_STAR_RATING = {
    "STAR_RATING_UNSPECIFIED": None,
    "ONE": 1,
    "TWO": 2,
    "THREE": 3,
    "FOUR": 4,
    "FIVE": 5,
}


def _parse_rating(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        mapped = _STAR_RATING.get(raw.upper())
        return float(mapped) if mapped is not None else None
    return None


def _parse_time(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
    if isinstance(raw, str):
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return datetime.now(UTC)


def _provider_enum(raw: Any, *, default: str | None) -> str | None:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        raise ValueError("invalid Google review reply enum")
    value = raw.strip().upper()
    if not value or len(value) > 96 or not value.replace("_", "").isalnum():
        raise ValueError("invalid Google review reply enum")
    return value


def _normalize_reviewer(raw_review: dict[str, Any]) -> ReviewerObservation:
    """Map Google's ``reviewer`` object to a typed identity; a missing object is ``unknown``."""
    raw = raw_review.get("reviewer")
    if not isinstance(raw, dict):
        return ReviewerObservation(identity="unknown")
    if raw.get("isAnonymous") is True:
        return ReviewerObservation(identity="anonymous")
    name = raw.get("displayName")
    name = name.strip()[:255] if isinstance(name, str) else ""
    if not name:
        return ReviewerObservation(identity="unknown")
    photo = raw.get("profilePhotoUrl")
    photo = photo.strip() if isinstance(photo, str) else ""
    # Only an https photo that fits the column is kept; anything else is simply absent.
    return ReviewerObservation(
        identity="named",
        display_name=name,
        photo_url=photo if photo.startswith("https://") and len(photo) <= 1000 else None,
    )


def _normalize_provider_reply(
    raw_review: dict[str, Any], *, external_response_id: str
) -> ProviderReplyObservation | None:
    raw_reply = raw_review.get("reviewReply")
    if raw_reply is None:
        return None
    if not isinstance(raw_reply, dict):
        raise ValueError("invalid Google review reply")

    raw_comment = raw_reply.get("comment")
    if raw_comment is not None and not isinstance(raw_comment, str):
        raise ValueError("invalid Google review reply comment")
    comment = raw_comment or ""
    state = _provider_enum(
        raw_reply.get("reviewReplyState"), default=PROVIDER_REPLY_STATE_UNSPECIFIED
    )
    assert state is not None
    policy_violation = _provider_enum(raw_reply.get("policyViolation"), default=None)
    updated_at_raw = raw_reply.get("updateTime")
    updated_at = _parse_time(updated_at_raw) if updated_at_raw else None

    # Treat a wholly empty compatibility object as absence. A moderation state,
    # timestamp, policy code, or comment is otherwise provider-owned evidence.
    if (
        not comment.strip()
        and state == PROVIDER_REPLY_STATE_UNSPECIFIED
        and updated_at is None
        and policy_violation is None
    ):
        return None
    return ProviderReplyObservation(
        comment=comment,
        updated_at=updated_at,
        state=state,
        policy_violation=policy_violation,
        external_response_id=external_response_id,
    )


class IngestionReviewService(ReviewService):
    """Make read-side ingestion aware of LILOs replies awaiting verification."""

    async def _reconcile_provider_reply(
        self,
        session: AsyncSession,
        *,
        review: Review,
        review_revision: ReviewRevision,
        provider_reply: ProviderReplyObservation | None,
        correlation_id: str,
    ) -> None:
        if provider_reply is None:
            await super()._reconcile_provider_reply(
                session,
                review=review,
                review_revision=review_revision,
                provider_reply=None,
                correlation_id=correlation_id,
            )
            return

        # A publication handler durably records the deterministic Google review
        # resource before crossing the provider write boundary. If ingestion sees
        # that exact resource and exact text before the publication worker's own
        # verification pass, it is confirmation of the existing LILOs response,
        # not a new provider-authored response that should create another row.
        inflight = await session.scalar(
            select(ReviewResponseRevision)
            .where(
                ReviewResponseRevision.organization_id == review.organization_id,
                ReviewResponseRevision.location_id == review.location_id,
                ReviewResponseRevision.review_id == review.id,
                ReviewResponseRevision.generated_by_type != PROVIDER_OBSERVED_TYPE,
                ReviewResponseRevision.external_response_id == provider_reply.external_response_id,
                ReviewResponseRevision.published_at.is_(None),
                ReviewResponseRevision.status.in_(("publishing", "reconciliation_required")),
            )
            .order_by(ReviewResponseRevision.revision_number.desc())
            .with_for_update()
            .limit(1)
        )
        if inflight is None or inflight.response_text.strip() != provider_reply.comment.strip():
            await super()._reconcile_provider_reply(
                session,
                review=review,
                review_revision=review_revision,
                provider_reply=provider_reply,
                correlation_id=correlation_id,
            )
            return

        response_status, review_status, safe_error_code = lilos_publication_confirmation_lifecycle(
            provider_reply
        )
        inflight.status = response_status
        inflight.safe_error_code = safe_error_code
        if response_status == "published":
            inflight.published_at = provider_reply.updated_at or datetime.now(UTC)

        imported_responses = list(
            await session.scalars(
                select(ReviewResponseRevision).where(
                    ReviewResponseRevision.organization_id == review.organization_id,
                    ReviewResponseRevision.location_id == review.location_id,
                    ReviewResponseRevision.review_id == review.id,
                    ReviewResponseRevision.generated_by_type == PROVIDER_OBSERVED_TYPE,
                    ReviewResponseRevision.status != "superseded",
                )
            )
        )
        for imported in imported_responses:
            imported.status = "superseded"

        review.status = review_status
        await self._audit_provider_confirmation_once(
            session,
            response=inflight,
            review=review,
            provider_reply=provider_reply,
            provider_observation_hash=provider_reply_hash(provider_reply),
            correlation_id=correlation_id,
        )


@dataclass(slots=True)
class ReviewIngestionService:
    """Pull reviews from GBP and ingest them through the governed review path."""

    adapter: GBPAdapter = field(default_factory=gbp_adapter)
    connection: GBPConnectionService = field(default_factory=GBPConnectionService)
    reviews: ReviewService = field(default_factory=IngestionReviewService)
    audit: AuditEventService = field(default_factory=AuditEventService)

    async def ingest_for_location(
        self,
        session: AsyncSession,
        settings: Settings,
        organization_id: UUID,
        location_id: UUID,
        *,
        actor_id: UUID | None,
        correlation_id: str,
    ) -> dict[str, object]:
        """Ingest reviews for the platform location's mapped GBP resource.

        Returns a summary dict: ``ingested``, ``updated``, ``total``.  No
        review response is published; the approval workflow is preserved.
        """
        # Resolve the active GBP location resource mapping for this location.
        mapping = await session.scalar(
            select(ProviderResourceMapping).where(
                ProviderResourceMapping.organization_id == organization_id,
                ProviderResourceMapping.platform_resource_id == location_id,
                ProviderResourceMapping.resource_type == "location",
                ProviderResourceMapping.status == "active",
            )
        )
        if mapping is None:
            raise LookupError("No active GBP location mapping for this location")

        gbp_location = await session.scalar(
            select(GBPLocation).where(
                GBPLocation.organization_id == organization_id,
                GBPLocation.integration_resource_id == mapping.id,
            )
        )
        if gbp_location is None:
            raise LookupError("GBP location not found for mapping")

        gbp_account = await session.get(GBPAccount, gbp_location.account_id)
        if gbp_account is None:
            raise LookupError("GBP account not found")

        token = await self.connection.ensure_fresh_token(
            session,
            settings,
            await self.connection.get_connection(session, organization_id),
        )

        # Legacy My Business v4 reviews require the account-qualified parent.
        location_name = v4_location_parent(
            gbp_account.external_account_id, gbp_location.external_location_id
        )
        raw_reviews = await self.adapter.list_reviews(token, location_name)

        # Pre-load existing reviews, current revision hashes, and latest responses in 3 set-based
        # queries so unchanged reviews do not trigger N*5 sequential SQL round-trips.
        from apps.api.app.products.reviews.service import review_hash

        existing_reviews = {
            r.external_review_id: r
            for r in (
                await session.scalars(
                    select(Review).where(
                        Review.organization_id == organization_id,
                        Review.integration_resource_id == mapping.id,
                    )
                )
            ).all()
        }
        current_hashes: dict[UUID, str] = {}
        latest_responses: dict[UUID, ReviewResponseRevision] = {}
        if existing_reviews:
            rev_pairs = [(r.id, r.current_revision_number) for r in existing_reviews.values()]
            for rev_id, content_hash in (
                await session.execute(
                    select(ReviewRevision.review_id, ReviewRevision.content_hash).where(
                        ReviewRevision.organization_id == organization_id,
                        tuple_(ReviewRevision.review_id, ReviewRevision.revision_number).in_(
                            rev_pairs
                        ),
                    )
                )
            ).all():
                current_hashes[rev_id] = content_hash

            for resp in (
                await session.scalars(
                    select(ReviewResponseRevision)
                    .where(
                        ReviewResponseRevision.organization_id == organization_id,
                        ReviewResponseRevision.location_id == location_id,
                        ReviewResponseRevision.review_id.in_(
                            [r.id for r in existing_reviews.values()]
                        ),
                    )
                    .order_by(
                        ReviewResponseRevision.review_id,
                        ReviewResponseRevision.revision_number.desc(),
                    )
                )
            ).all():
                if resp.review_id not in latest_responses:
                    latest_responses[resp.review_id] = resp

        confirmed_lilos_response_ids: set[UUID] = set()
        candidate_lilos_ids = [
            resp.id
            for resp in latest_responses.values()
            if resp.generated_by_type != PROVIDER_OBSERVED_TYPE and resp.status == "published"
        ]
        if candidate_lilos_ids:
            confirmed_lilos_response_ids = {
                rid
                for rid in (
                    await session.scalars(
                        select(AuditEvent.resource_id).where(
                            AuditEvent.organization_id == organization_id,
                            AuditEvent.location_id == location_id,
                            AuditEvent.event_type == "reviews.response.provider_confirmed",
                            AuditEvent.resource_id.in_(candidate_lilos_ids),
                        )
                    )
                ).all()
                if rid is not None
            }

        observed_at = datetime.now(UTC)
        unchanged_review_ids: list[UUID] = []
        ingested = 0
        updated = 0
        seen_review_ids: set[str] = set()
        for raw in raw_reviews:
            external_review_id = str(raw.get("reviewId") or "")
            if not external_review_id:
                continue
            rating = _parse_rating(raw.get("starRating"))
            comment = raw.get("comment") or ""
            body = comment if isinstance(comment, str) else None
            created_at = _parse_time(raw.get("createTime"))
            updated_at_raw = raw.get("updateTime")
            updated_at = _parse_time(updated_at_raw) if updated_at_raw else None
            raw_name = raw.get("name")
            external_response_id = (
                raw_name.strip()
                if isinstance(raw_name, str) and raw_name.strip()
                else f"{location_name}/reviews/{external_review_id}"
            )
            provider_reply = _normalize_provider_reply(
                raw, external_response_id=external_response_id
            )
            reviewer = _normalize_reviewer(raw)

            existing = existing_reviews.get(external_review_id)
            if existing is not None and existing.status != REVIEW_REMOVED:
                digest = review_hash(rating, None, body)
                reviewer_same = (
                    existing.reviewer_identity == reviewer.identity
                    and existing.reviewer_display_name == reviewer.display_name
                    and existing.reviewer_photo_url == reviewer.photo_url
                )
                latest_resp = latest_responses.get(existing.id)
                if provider_reply is None:
                    reply_same = latest_resp is None or (
                        latest_resp.generated_by_type != PROVIDER_OBSERVED_TYPE
                        and latest_resp.status
                        not in ("published", "publishing", "reconciliation_required")
                    )
                else:
                    if (
                        latest_resp is None
                        or latest_resp.status != "published"
                        or latest_resp.response_text.strip() != provider_reply.comment.strip()
                        or latest_resp.external_response_id != provider_reply.external_response_id
                        or lilos_publication_confirmation_lifecycle(provider_reply)
                        != ("published", "responded", None)
                    ):
                        reply_same = False
                    elif latest_resp.generated_by_type == PROVIDER_OBSERVED_TYPE:
                        reply_same = latest_resp.content_hash == provider_reply_hash(provider_reply)
                    else:
                        reply_same = latest_resp.id in confirmed_lilos_response_ids
                if current_hashes.get(existing.id) == digest and reviewer_same and reply_same:
                    unchanged_review_ids.append(existing.id)
                    updated += 1
                    seen_review_ids.add(external_review_id)
                    continue

            _review, _revision, created = await self.reviews.ingest(
                session,
                organization_id=organization_id,
                location_id=location_id,
                integration_resource_id=mapping.id,
                external_review_id=external_review_id,
                provider=PROVIDER_KEY,
                rating=rating,
                title=None,
                body=body,
                created_at=created_at,
                updated_at=updated_at,
                correlation_id=correlation_id,
                provider_reply=provider_reply,
                reviewer=reviewer,
            )
            if created:
                ingested += 1
            else:
                updated += 1
            seen_review_ids.add(external_review_id)

        if unchanged_review_ids:
            # Batch-update last_synced_at in chunks of 1000 to stay well under bind limits.
            for idx in range(0, len(unchanged_review_ids), 1000):
                chunk = unchanged_review_ids[idx : idx + 1000]
                await session.execute(
                    update(Review).where(Review.id.in_(chunk)).values(last_synced_at=observed_at)
                )

        # Reached only when every review above ingested: a raised ingest skips this entirely.
        removed = await self._mark_missing_removed(
            session,
            organization_id=organization_id,
            location_id=location_id,
            integration_resource_id=mapping.id,
            seen_review_ids=seen_review_ids,
            actor_id=actor_id,
            correlation_id=correlation_id,
        )

        await self.audit.record(
            session,
            AuditEventCreate(
                event_type="reviews.ingest.completed",
                action="reviews.ingest",
                result=AuditResult.SUCCEEDED,
                actor_type=AuditActorType.USER if actor_id else AuditActorType.SYSTEM,
                actor_id=actor_id,
                organization_id=organization_id,
                location_id=location_id,
                product_key="reviews",
                resource_type="location",
                resource_id=location_id,
                correlation_id=correlation_id,
                summary="Review ingestion completed.",
                metadata=cast(
                    dict[str, JsonValue],
                    {
                        "total": len(raw_reviews),
                        "ingested": ingested,
                        "updated": updated,
                        "removed": removed,
                    },
                ),
            ),
        )
        return {
            "total": len(raw_reviews),
            "ingested": ingested,
            "updated": updated,
            "removed": removed,
        }

    async def _mark_missing_removed(
        self,
        session: AsyncSession,
        *,
        organization_id: UUID,
        location_id: UUID,
        integration_resource_id: UUID,
        seen_review_ids: set[str],
        actor_id: UUID | None,
        correlation_id: str,
    ) -> int:
        """Mark reviews Google did not return as removed; returns how many.

        The adapter fails closed on a repeated page token or the page cap, so a list that
        arrived is complete. Only reviews of this location and mapping are considered, and
        an operator-archived review is left alone. An empty answer, or one that would remove
        a large share of what is held, marks nothing and is recorded for a person instead.
        """
        active = list(
            await session.scalars(
                select(Review)
                .where(
                    Review.organization_id == organization_id,
                    Review.location_id == location_id,
                    Review.integration_resource_id == integration_resource_id,
                    Review.provider == PROVIDER_KEY,
                    Review.status.not_in((REVIEW_REMOVED, REVIEW_ARCHIVED)),
                )
                .order_by(Review.review_created_at, Review.id)
                .with_for_update()
            )
        )
        missing = [review for review in active if review.external_review_id not in seen_review_ids]
        if not missing:
            return 0
        if not seen_review_ids or (
            len(missing) > MASS_MISSING_MINIMUM and len(missing) > MASS_MISSING_SHARE * len(active)
        ):
            await self.audit.record(
                session,
                AuditEventCreate(
                    event_type="reviews.sync.mass_missing",
                    action="reviews.sync.mass_missing",
                    result=AuditResult.PARTIALLY_SUCCEEDED,
                    actor_type=AuditActorType.USER if actor_id else AuditActorType.SYSTEM,
                    actor_id=actor_id,
                    organization_id=organization_id,
                    location_id=location_id,
                    product_key="reviews",
                    resource_type="location",
                    resource_id=location_id,
                    correlation_id=correlation_id,
                    summary="Review sync did not mark reviews as removed.",
                    metadata=cast(
                        dict[str, JsonValue],
                        {
                            "code": ReviewSyncCode.MASS_MISSING.value,
                            "missing": len(missing),
                            "active": len(active),
                            "returned": len(seen_review_ids),
                        },
                    ),
                ),
            )
            return 0
        for review in missing:
            previous_status = review.status
            review.status = REVIEW_REMOVED
            await self.reviews._audit(
                session,
                event="reviews.review.removed_from_provider",
                organization_id=organization_id,
                location_id=location_id,
                actor_id=actor_id,
                resource_type="review",
                resource_id=review.id,
                correlation_id=correlation_id,
                summary="Google no longer lists this review.",
                metadata={
                    "code": ReviewSyncCode.REMOVED_FROM_PROVIDER.value,
                    "previous_status": previous_status,
                },
            )
        await session.flush()
        return len(missing)
