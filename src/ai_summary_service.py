"""First #59 slice: revision-aware orchestration, independent of HTTP/stores.

All ports are async. Production wiring MUST supply reviewed evidence preparation
and semantic validation; there is deliberately no permissive default for either.
This module alone is not a live AI pipeline or a PII sanitizer.
"""

import asyncio
import json
import logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from src.ai_openai import ProviderUnavailable

TTL_SECONDS = 6 * 60 * 60
INSUFFICIENT = "Not enough reviews to generate a summary (minimum 3)."
UNAVAILABLE = "Summary temporarily unavailable."
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReviewSnapshot:
    """Store-owned, consistent view; never substitute Redis as revision authority.

    reviews: visible eligible candidates in newest-first, stable ID order.
    Stats include rating-only reviews; evidence preparation may exclude text.
    consistent=False marks an unfinished cross-store mutation.
    """

    revision: str
    reviews: tuple
    review_count: int
    average_cleanliness: float | None
    consistent: bool = True


class ReviewRepository(Protocol):
    async def snapshot(self, toilet_id: str) -> ReviewSnapshot: ...


@dataclass(frozen=True)
class PublicationDecision:
    accepted: bool
    snapshot: ReviewSnapshot
    value: dict | None = None


class SummaryCache(Protocol):
    async def get(self, key: str) -> dict | None: ...
    async def put(self, key: str, value: dict, ttl: int) -> None: ...


class RedisSummaryCache:
    """Accept a redis.asyncio-compatible client with bounded socket timeouts.

    Import/connection ownership stays in the composition root; no new package or
    environment variable is silently added to the shared dependency files.
    """

    def __init__(self, client):
        self.client = client

    async def get(self, key):
        value = await self.client.get(key)
        return None if value is None else json.loads(value)

    async def put(self, key, value, ttl):
        await self.client.set(key, json.dumps(value, ensure_ascii=False), ex=ttl)


class SummaryService:
    def __init__(self, repository, cache, provider, *, prepare_evidence,
                 validate_output, policy_version, publish_current, timeout_seconds=10,
                 unavailable_summary=None):
        if not policy_version or not 0 < timeout_seconds <= 10:
            raise ValueError("A policy version and a budget of at most 10s are required")
        if not callable(publish_current):
            raise ValueError("guarded_publication_is_required")
        self.repository = repository
        self.cache = cache
        self.provider = provider
        self.prepare_evidence = prepare_evidence
        self.validate_output = validate_output
        self.policy_version = policy_version
        self.timeout_seconds = timeout_seconds
        self.publish_current = publish_current
        self.unavailable_summary = unavailable_summary

    def cache_key(self, toilet_id, revision):
        # JSON encodes components unambiguously; policy covers prompt/model,
        # sanitizer, schema and eligibility rules. Invalidation is logical.
        return "smartloo:summary:" + json.dumps(
            [toilet_id, revision, "tr", self.policy_version], separators=(",", ":")
        )

    async def summarize(self, toilet_id, *, initial_snapshot=None):
        latest = None
        phase = "review_snapshot"
        correlation_id = str(uuid4())

        def fallback(message=UNAVAILABLE):
            return {"summary": None, "message": message,
                    "review_count": latest.review_count,
                    "average_cleanliness": latest.average_cleanliness}

        async def current():
            nonlocal latest
            latest = initial_snapshot
            if latest is None:
                latest = await self.repository.snapshot(toilet_id)
            if not latest.consistent:
                raise ValueError("snapshot_not_consistent")
            return latest

        async def pipeline():
            nonlocal phase
            first = await current()
            revision = first.revision
            # Preparation handles PII and ordering BEFORE limiting to 50.
            phase = "prepare_evidence"
            evidence = (await self.prepare_evidence(first))[:50]
            if len(evidence) < 3:
                return fallback(INSUFFICIENT)

            async def finish(value, *, cache_key=None):
                nonlocal latest, phase
                phase = "publish_summary"
                calls = 0

                async def publish():
                    nonlocal calls
                    calls += 1
                    if calls != 1:
                        raise ValueError("publication_callback_repeated")
                    # The coordinator holds the common writer guard here.
                    # Only bounded cache I/O and response assembly are allowed.
                    if cache_key is not None:
                        try:
                            await self.cache.put(cache_key, deepcopy(value), TTL_SECONDS)
                        except Exception:
                            LOG.warning("ai_cache_write_failed correlation_id=%s", correlation_id)
                    return deepcopy(value)

                decision = await self.publish_current(toilet_id, revision, publish)
                if not isinstance(decision, PublicationDecision) or not isinstance(decision.snapshot, ReviewSnapshot):
                    raise ValueError("invalid_publication_decision")
                latest = decision.snapshot
                if decision.accepted is not True:
                    if decision.value is not None:
                        raise ValueError("rejected_publication_exposed_value")
                    return fallback()
                if (calls != 1 or not latest.consistent or latest.revision != revision
                        or not isinstance(decision.value, dict) or decision.value != value):
                    raise ValueError("invalid_guarded_publication")
                return decision.value

            key = self.cache_key(toilet_id, revision)
            phase = "read_cache"
            cached = None
            try:
                cached = await self.cache.get(key)
            except Exception:
                LOG.warning("ai_cache_read_failed correlation_id=%s", correlation_id)
            if cached is not None:
                try:
                    candidate = deepcopy(cached)
                    generated_at = candidate.pop("generated_at")
                    count = candidate.pop("based_on_reviews")
                    if count != len(evidence):
                        raise ValueError("cache_evidence_mismatch")
                    validated = await self.validate_output(candidate, evidence)
                except Exception:
                    LOG.warning("ai_cache_rejected correlation_id=%s", correlation_id)
                else:
                    return await finish({**validated, "based_on_reviews": count,
                                         "generated_at": generated_at})

            phase = "call_provider"
            try:
                candidate = await self.provider(deepcopy(evidence))
            except ProviderUnavailable:
                if self.unavailable_summary is None:
                    raise
                phase = "build_rule_based_summary"
                candidate = self.unavailable_summary(deepcopy(evidence))
                validated = await self.validate_output(candidate, evidence)
                # Recheck the revision, but leave the model cache free to
                # recover on a subsequent request.
                return await finish({**validated, "based_on_reviews": len(evidence),
                                     "summary_source": "rules"})
            phase = "validate_output"
            validated = await self.validate_output(candidate, evidence)
            result = {**validated, "based_on_reviews": len(evidence),
                      "generated_at": datetime.now(timezone.utc).isoformat()}
            return await finish(result, cache_key=key)

        try:
            # Covers repository, cache, evidence preparation, provider and checks.
            return await asyncio.wait_for(pipeline(), timeout=self.timeout_seconds)
        except Exception as exc:
            LOG.warning("ai_summary_failed correlation_id=%s error_type=%s phase=%s",
                        correlation_id, type(exc).__name__, phase)
            if latest is None:
                # Route owner must distinguish missing facility (404) from store
                # failure (503); no invented statistics or success response.
                raise
            return fallback()
