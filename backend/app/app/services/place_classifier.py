"""Automatic Online vs Physical place classifier and brand domain/favicon resolver.

Three-stage hybrid pipeline:
1. Explicit URL / domain parsing (instant, deterministic).
2. Curated global + US/LATAM merchant knowledge base & bilingual (EN/ES) heuristics
   with word-boundary matching (instant, deterministic, zero network calls).
3. Batched OpenRouter structured-output AI classification for unrecognized names
   (optional, privacy-preserving: sends only place names with `data_collection: deny`,
   gracefully falls back to `unknown` when AI is unavailable or confidence < threshold).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import unicodedata
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal
from urllib.parse import quote, urlparse

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.core.config import settings
from app.core.tiers import FEATURE_PLACE_CLASSIFICATION, has_feature
from app.db.session import async_session
from app.models.place import Place, PlaceClassificationUsage
from app.schemas.place import (
    PlaceBulkClassificationItem,
    PlaceBulkUpdateItem,
    PlaceBulkUpdateResponse,
    PlaceClassificationAccess,
    PlaceClassificationResult,
    PlaceClassifyAllResponse,
)
from app.services.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ServiceError,
)
from app.services.place_brands import (
    _ALL_BRANDS,
    _COMMON_TLDS,
    _ONLINE_KEYWORDS,
    _PHYSICAL_DOMAIN_MAP,
    _PHYSICAL_KEYWORDS,
    _BrandRule,
)
from app.utilities.redis import invalidate_user_cache

logger = logging.getLogger(__name__)

AI_CONFIDENCE_THRESHOLD = 0.70
AI_BATCH_SIZE = 35
AI_MAX_CONCURRENT_BATCHES = 3
AI_MAX_BULK_BATCHES = 5
AI_SINGLE_TIMEOUT_SECONDS = 5.0
AI_BULK_TIMEOUT_SECONDS = 18.0

# Free users get one bulk scan every 2 months (60 days); paid tiers are unlimited.
FREE_SCAN_COOLDOWN = timedelta(days=60)
STALE_CLAIM = timedelta(minutes=5)
CANCEL_COOLDOWN = timedelta(seconds=30)
RELEASE_TIMEOUT_S = 10


class PlaceScanStatus(str, Enum):
    """`place_classification_usage.status`; stored as these strings."""

    running = "running"
    done = "done"
    cancelled = "cancelled"


class PlaceScanLimitError(ServiceError):
    """A free user has already run a bulk place scan within the cooldown window."""

    status_code = 402
    event_outcome = "free_place_scan_cooldown"

    def __init__(
        self,
        last_scan_at: datetime | None,
        next_available_at: datetime | None,
    ):
        super().__init__(
            "Bulk place classification is limited to one scan every 2 months on the free plan"
        )
        self.last_scan_at = last_scan_at
        self.next_available_at = next_available_at

    def detail(self) -> dict[str, Any]:
        return {
            "reason": "place_classification_limit",
            "message": self.message,
            "tier": "free",
            "last_scan_at": self.last_scan_at.isoformat()
            if self.last_scan_at
            else None,
            "next_available_at": self.next_available_at.isoformat()
            if self.next_available_at
            else None,
            "upgrade_url": "/account",
        }


class PlaceScanCooldownError(ServiceError):
    """The last bulk scan was cancelled moments ago."""

    status_code = 429
    event_outcome = "cancel_cooldown"

    def __init__(self, retry_after: int):
        super().__init__("A scan was just cancelled; try again shortly")
        self.retry_after = retry_after

    def detail(self) -> dict[str, Any]:
        return {"reason": "cancel_cooldown", "retry_after": self.retry_after}

    def headers(self) -> dict[str, str]:
        return {"Retry-After": str(self.retry_after)}

_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
_URL_TOKEN_RE = re.compile(
    r"(?:https?://)?(?:www\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(?:[/:?#][^\s]*)?",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _fold_text(value: str) -> str:
    """Lowercase, strip accents, and collapse punctuation into single spaces."""
    nfd = unicodedata.normalize("NFD", value)
    ascii_only = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return _NON_ALNUM_RE.sub(" ", ascii_only.lower()).strip()


def normalize_domain(raw: str | None) -> str | None:
    """Normalize a raw domain or URL string to a clean lowercase hostname, or None."""
    if not raw:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        host = parsed.hostname or ""
    else:
        host = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ":" in host:
            host = host.split(":", 1)[0]
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or len(host) > 255 or _IPV4_RE.match(host):
        return None
    if not _DOMAIN_RE.match(host):
        return None
    tld = host.rsplit(".", 1)[-1]
    if tld in {"local", "localhost", "internal", "invalid", "example"}:
        return None
    return host


def build_favicon_url(domain: str | None) -> str | None:
    """Build a reliable high-res favicon URL for a normalized domain."""
    normalized = normalize_domain(domain)
    if not normalized:
        return None
    return (
        f"https://www.google.com/s2/favicons?domain={quote(normalized, safe='')}&sz=128"
    )


def normalize_logo_url(raw: str | None) -> str | None:
    """Validate and normalize a logo URL (https:// only, max 512 chars)."""
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 512:
        return None
    if not cleaned.lower().startswith("https://"):
        return None
    return cleaned


def _extract_explicit_domain(name: str) -> str | None:
    """Extract a valid domain if the place name looks like a URL or domain."""
    for match in _URL_TOKEN_RE.finditer(name.strip()):
        candidate = normalize_domain(match.group(1))
        if not candidate:
            continue
        tld = candidate.rsplit(".", 1)[-1]
        if tld in _COMMON_TLDS or "://" in name.lower() or "www." in name.lower():
            return candidate
    return None


def _build_brand_index() -> list[tuple[str, _BrandRule]]:
    """Build folded-alias list sorted longest-first for deterministic matching."""
    pairs: list[tuple[str, _BrandRule]] = []
    for rule in _ALL_BRANDS:
        for alias in rule.aliases:
            folded = _fold_text(alias)
            if folded:
                pairs.append((folded, rule))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


_BRAND_INDEX: list[tuple[str, _BrandRule]] = _build_brand_index()


def _has_phrase(folded_text: str, phrase: str) -> bool:
    """Word-boundary phrase check on already-folded space-separated text."""
    return f" {phrase} " in f" {folded_text} "


def _classify_deterministic(name: str) -> PlaceClassificationResult | None:
    """Fast local classification via URL parsing, curated brands, and keywords."""
    cleaned_name = name.strip()
    if not cleaned_name:
        return PlaceClassificationResult(
            name=cleaned_name,
            status="unknown",
            is_online=None,
            confidence=0.0,
            domain=None,
            logo_url=None,
            source="unknown",
            reason=None,
        )

    folded = _fold_text(cleaned_name)

    # 1. Explicit URL or domain in name (e.g. "amazon.com", "https://notion.so")
    explicit_domain = _extract_explicit_domain(cleaned_name)
    if explicit_domain:
        if explicit_domain in _PHYSICAL_DOMAIN_MAP:
            rule = _PHYSICAL_DOMAIN_MAP[explicit_domain]
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=rule.is_online,
                confidence=0.95,
                domain=explicit_domain,
                logo_url=build_favicon_url(explicit_domain),
                source="known_brand",
                reason=rule.reason,
            )
        return PlaceClassificationResult(
            name=cleaned_name,
            status="detected",
            is_online=True,
            confidence=0.95,
            domain=explicit_domain,
            logo_url=build_favicon_url(explicit_domain),
            source="url",
            reason="Website URL or domain",
        )

    # 2. Curated merchant knowledge base (exact or word-boundary match)
    has_online_override = _has_phrase(folded, "online") or _has_phrase(
        folded, "en linea"
    )
    for alias, rule in _BRAND_INDEX:
        # Very short aliases (<= 2 chars like "nu", "bp") require exact full match
        if len(alias) <= 2:
            matched = folded == alias
        else:
            matched = _has_phrase(folded, alias)
        if matched:
            is_online = True if has_online_override else rule.is_online
            reason = (
                "Explicitly marked as online"
                if has_online_override and not rule.is_online
                else rule.reason
            )
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=is_online,
                confidence=0.96,
                domain=rule.domain,
                logo_url=build_favicon_url(rule.domain),
                source="known_brand",
                reason=reason,
            )

    # 3. Bilingual keyword heuristics
    for keyword in _ONLINE_KEYWORDS:
        if _has_phrase(folded, keyword):
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=True,
                confidence=0.82,
                domain=None,
                logo_url=None,
                source="heuristic",
                reason="Online service keyword",
            )

    for keyword in _PHYSICAL_KEYWORDS:
        if _has_phrase(folded, keyword):
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=False,
                confidence=0.84,
                domain=None,
                logo_url=None,
                source="heuristic",
                reason="Physical venue keyword",
            )

    return None


# --- Stage 3: Batched AI classifier via OpenRouter ---


class _AiPlaceItem(BaseModel):
    i: int
    classification: Literal["online", "physical", "unknown"]
    confidence: float = Field(ge=0.0, le=1.0)
    domain: str | None = Field(
        default=None,
        description=(
            'Official root website domain without scheme or path, e.g. "spotify.com" '
            'or "starbucks.com". Null if not a recognizable brand with an official domain.'
        ),
    )
    reason: str | None = Field(
        default=None,
        description="Very short 3-8 word explanation.",
    )


class _AiPlaceBatch(BaseModel):
    items: list[_AiPlaceItem]


_PLACE_CLASSIFY_INSTRUCTIONS = """You classify merchant/place names from a personal finance app as either:
- "online": primarily digital services, apps, subscriptions, SaaS, cloud hosting,
  e-commerce websites, delivery/ride-hailing apps, or online marketplaces.
- "physical": brick-and-mortar stores, supermarkets, restaurants, cafes, bars,
  pharmacies, gas stations, gyms, cinemas, clinics, hotels, or local venues.
- "unknown": ambiguous personal names, cryptic abbreviations, generic labels
  (e.g. "Misc", "Other", "Juan", "Cash"), or places you cannot reliably classify.

For each input item `{i, name}` return one item with:
- `i`: matching index
- `classification`: "online", "physical", or "unknown"
- `confidence`: 0.0 to 1.0 (use < 0.7 if unsure)
- `domain`: the official root website domain (like "spotify.com", "oxxo.com") ONLY
  if it is a real, well-known brand/company; otherwise null. Never guess or invent
  a domain for small local shops or generic names.
- `reason`: brief 3-8 word reason.
"""

_place_agent: Agent[None, _AiPlaceBatch] = Agent(
    output_type=_AiPlaceBatch,
    instructions=_PLACE_CLASSIFY_INSTRUCTIONS,
    retries=1,
)


def _ai_is_configured() -> bool:
    key = (settings.OPENROUTER_API_KEY or "").strip()
    if not key:
        return False
    lowered = key.lower()
    if lowered.startswith("test-") or lowered in {"test", "dummy", "changeme"}:
        return False
    return True


def _build_ai_model() -> OpenRouterModel:
    model_id = settings.PLACE_CLASSIFIER_MODEL or settings.OPENROUTER_MODEL
    return OpenRouterModel(
        model_id,
        provider=OpenRouterProvider(
            api_key=settings.OPENROUTER_API_KEY,
            app_url=settings.OPENROUTER_SITE_URL,
            app_title=settings.OPENROUTER_APP_NAME,
        ),
        settings={
            "openrouter_usage": {"include": True},
            "openrouter_provider": {"data_collection": "deny"},
            "max_tokens": 2048,
            "temperature": 0,
        },
    )


async def _classify_batch_with_ai(
    names: Sequence[str], *, timeout_seconds: float
) -> dict[int, _AiPlaceItem]:
    """Run a single batched AI call for unresolved names. Returns {} on any failure."""
    if not names or not _ai_is_configured():
        return {}

    payload = [{"i": idx, "name": name} for idx, name in enumerate(names)]
    prompt = json.dumps(payload, ensure_ascii=False)
    try:
        result = await asyncio.wait_for(
            _place_agent.run(prompt, model=_build_ai_model()),
            timeout=timeout_seconds,
        )
    except Exception as exc:
        logger.warning("place classifier AI call failed: %s", exc)
        return {}

    output: _AiPlaceBatch = result.output
    return {item.i: item for item in output.items if 0 <= item.i < len(names)}


async def classify_place_names(
    names: Sequence[str],
    *,
    use_ai: bool = True,
    ai_timeout_seconds: float | None = None,
) -> list[PlaceClassificationResult]:
    """Classify a list of place names using deterministic rules + optional batched AI."""
    results: list[PlaceClassificationResult | None] = [None] * len(names)
    unresolved_indices: list[int] = []

    for idx, raw_name in enumerate(names):
        det = _classify_deterministic(raw_name)
        if det is not None:
            results[idx] = det
        else:
            unresolved_indices.append(idx)

    if use_ai and unresolved_indices:
        timeout = ai_timeout_seconds or (
            AI_SINGLE_TIMEOUT_SECONDS
            if len(unresolved_indices) == 1
            else AI_BULK_TIMEOUT_SECONDS
        )
        chunks = [
            unresolved_indices[start : start + AI_BATCH_SIZE]
            for start in range(0, len(unresolved_indices), AI_BATCH_SIZE)
        ][:AI_MAX_BULK_BATCHES]
        semaphore = asyncio.Semaphore(AI_MAX_CONCURRENT_BATCHES)

        async def _run_chunk(chunk_indices: list[int]) -> tuple[list[int], dict[int, _AiPlaceItem]]:
            async with semaphore:
                chunk_names = [names[i].strip() for i in chunk_indices]
                ai_items = await _classify_batch_with_ai(
                    chunk_names, timeout_seconds=timeout
                )
                return chunk_indices, ai_items

        chunk_results = await asyncio.gather(*(_run_chunk(c) for c in chunks))
        for chunk_indices, ai_items in chunk_results:
            for local_i, global_i in enumerate(chunk_indices):
                ai_item = ai_items.get(local_i)
                cleaned_name = names[global_i].strip()
                if ai_item is None:
                    continue
                domain = normalize_domain(ai_item.domain)
                logo_url = build_favicon_url(domain)
                if (
                    ai_item.classification in ("online", "physical")
                    and ai_item.confidence >= AI_CONFIDENCE_THRESHOLD
                ):
                    results[global_i] = PlaceClassificationResult(
                        name=cleaned_name,
                        status="detected",
                        is_online=ai_item.classification == "online",
                        confidence=round(ai_item.confidence, 2),
                        domain=domain,
                        logo_url=logo_url,
                        source="ai",
                        reason=ai_item.reason,
                    )
                else:
                    results[global_i] = PlaceClassificationResult(
                        name=cleaned_name,
                        status="unknown",
                        is_online=None,
                        confidence=round(ai_item.confidence, 2),
                        domain=domain,
                        logo_url=logo_url,
                        source="unknown",
                        reason=ai_item.reason,
                    )

    final_results: list[PlaceClassificationResult] = []
    for idx, raw_name in enumerate(names):
        existing = results[idx]
        if existing is not None:
            final_results.append(existing)
        else:
            final_results.append(
                PlaceClassificationResult(
                    name=raw_name.strip(),
                    status="unknown",
                    is_online=None,
                    confidence=0.0,
                    domain=None,
                    logo_url=None,
                    source="unknown",
                    reason=None,
                )
            )
    return final_results


async def classify_place_name(
    name: str,
    *,
    use_ai: bool = True,
) -> PlaceClassificationResult:
    """Classify a single place name."""
    results = await classify_place_names(
        [name], use_ai=use_ai, ai_timeout_seconds=AI_SINGLE_TIMEOUT_SECONDS
    )
    return results[0]


# --- Bulk scan access & atomic slot gating ---

_cleanup_tasks: set[asyncio.Task] = set()


async def has_unlimited_scans(db: AsyncSession, user: models.User) -> bool:
    if crud.user.is_superuser(user):
        return True
    from app.services.entitlements import get_user_tier

    tier, _ = await get_user_tier(db, user.id)
    return has_feature(tier, FEATURE_PLACE_CLASSIFICATION)


async def _get_usage(
    db: AsyncSession, user: models.User
) -> PlaceClassificationUsage | None:
    result = await db.execute(
        select(PlaceClassificationUsage).where(
            PlaceClassificationUsage.owner_id == user.id
        )
    )
    return result.scalar_one_or_none()


def _next_available_at(
    unlimited: bool,
    last_scan_at: datetime | None,
    now: datetime,
) -> datetime | None:
    if unlimited or last_scan_at is None:
        return None
    if last_scan_at.tzinfo is None:
        last_scan_at = last_scan_at.replace(tzinfo=timezone.utc)
    candidate = last_scan_at + FREE_SCAN_COOLDOWN
    return candidate if candidate > now else None


def _build_access(
    unlimited: bool,
    last_scan_at: datetime | None,
    now: datetime,
) -> PlaceClassificationAccess:
    if unlimited:
        return PlaceClassificationAccess(
            can_scan=True,
            unlimited=True,
            scans_remaining=None,
            last_scan_at=last_scan_at,
            next_available_at=None,
        )
    next_at = _next_available_at(False, last_scan_at, now)
    can_scan = next_at is None
    return PlaceClassificationAccess(
        can_scan=can_scan,
        unlimited=False,
        scans_remaining=1 if can_scan else 0,
        last_scan_at=last_scan_at,
        next_available_at=next_at,
    )


async def get_scan_access(
    db: AsyncSession,
    user: models.User,
    *,
    now: datetime | None = None,
) -> PlaceClassificationAccess:
    """Return bulk place-classification access status for the current user."""
    current = now or datetime.now(timezone.utc)
    unlimited = await has_unlimited_scans(db, user)
    usage = await _get_usage(db, user)
    return _build_access(
        unlimited,
        usage.last_scan_at if usage is not None else None,
        current,
    )


def _check_cooldown(
    unlimited: bool,
    usage: PlaceClassificationUsage | None,
    now: datetime,
) -> None:
    if unlimited or usage is None:
        return
    next_at = _next_available_at(False, usage.last_scan_at, now)
    if next_at is not None:
        raise PlaceScanLimitError(usage.last_scan_at, next_at)


async def check_scan_access(
    db: AsyncSession,
    user: models.User,
    *,
    now: datetime | None = None,
) -> bool:
    """Fail fast with PlaceScanLimitError; returns whether scans are unlimited."""
    current = now or datetime.now(timezone.utc)
    unlimited = await has_unlimited_scans(db, user)
    if not unlimited:
        _check_cooldown(False, await _get_usage(db, user), current)
    return unlimited


def _cleanup_session() -> AbstractAsyncContextManager[AsyncSession]:
    return async_session()


async def _finish_scan(
    db: AsyncSession,
    user_id: int,
    *,
    claimed_at: datetime,
    counted: bool = False,
    finished_at: datetime | None = None,
    status: PlaceScanStatus = PlaceScanStatus.done,
) -> bool:
    now = finished_at or datetime.now(timezone.utc)
    values: dict[str, Any] = {"status": status.value}
    if counted:
        values["last_scan_at"] = now
        values["scan_count"] = PlaceClassificationUsage.scan_count + 1
    if status == PlaceScanStatus.cancelled:
        values["claimed_at"] = now

    updated = await db.execute(
        update(PlaceClassificationUsage)
        .where(
            PlaceClassificationUsage.owner_id == user_id,
            PlaceClassificationUsage.status == PlaceScanStatus.running.value,
            PlaceClassificationUsage.claimed_at == claimed_at,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount == 0:
        await db.rollback()
        logger.warning("Place classification scan of user %s lost its claim", user_id)
        return False
    await db.commit()
    return True


async def _release_after_cancel(user_id: int, claimed_at: datetime) -> None:
    async def release() -> None:
        async with _cleanup_session() as db:
            await _finish_scan(
                db,
                user_id,
                claimed_at=claimed_at,
                status=PlaceScanStatus.cancelled,
            )

    try:
        await asyncio.wait_for(release(), RELEASE_TIMEOUT_S)
    except Exception:
        logger.exception(
            "Could not release place classification scan of user %s", user_id
        )


def _release_in_background(user_id: int, claimed_at: datetime) -> None:
    task = asyncio.create_task(_release_after_cancel(user_id, claimed_at))
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)


async def wait_for_cleanup() -> None:
    """Await pending cancel-release tasks (e.g. on app shutdown)."""
    if _cleanup_tasks:
        await asyncio.gather(*_cleanup_tasks, return_exceptions=True)


async def release_scan(db: AsyncSession, user_id: int, claimed_at: datetime) -> None:
    """Release the scan slot after a failure without consuming the free cooldown."""
    try:
        await _finish_scan(db, user_id, claimed_at=claimed_at)
    except Exception:
        await db.rollback()
        await _finish_scan(db, user_id, claimed_at=claimed_at)


async def claim_scan(
    db: AsyncSession,
    user: models.User,
    *,
    unlimited: bool,
    now: datetime | None = None,
) -> datetime:
    """Atomically claim the user's bulk place-classification scan slot."""
    current = now or datetime.now(timezone.utc)
    Usage = PlaceClassificationUsage
    not_running = and_(
        or_(
            Usage.status != PlaceScanStatus.running.value,
            Usage.claimed_at < current - STALE_CLAIM,
        ),
        or_(
            Usage.status != PlaceScanStatus.cancelled.value,
            Usage.claimed_at < current - CANCEL_COOLDOWN,
        ),
    )
    cooldown_elapsed = or_(
        Usage.last_scan_at.is_(None),
        Usage.last_scan_at <= current - FREE_SCAN_COOLDOWN,
    )
    allowed = not_running if unlimited else and_(cooldown_elapsed, not_running)

    stmt = (
        insert(Usage)
        .values(
            owner_id=user.id,
            status=PlaceScanStatus.running.value,
            scan_count=0,
            claimed_at=current,
        )
        .on_conflict_do_update(
            index_elements=[Usage.owner_id],
            set_={"status": PlaceScanStatus.running.value, "claimed_at": current},
            where=allowed,
        )
        .returning(Usage.owner_id)
    )
    claimed = (await db.execute(stmt)).scalar_one_or_none()
    try:
        await db.commit()
    except asyncio.CancelledError:
        if claimed is not None:
            _release_in_background(user.id, current)
        raise

    if claimed is not None:
        return current

    usage = await _get_usage(db, user)
    if usage is not None:
        await db.refresh(usage)
    _check_cooldown(unlimited, usage, current)
    if (
        usage is not None
        and usage.status == PlaceScanStatus.cancelled.value
        and usage.claimed_at is not None
    ):
        claimed_at_val = (
            usage.claimed_at.replace(tzinfo=timezone.utc)
            if usage.claimed_at.tzinfo is None
            else usage.claimed_at
        )
        wait = claimed_at_val + CANCEL_COOLDOWN - current
        raise PlaceScanCooldownError(max(1, math.ceil(wait.total_seconds())))
    raise ConflictError("A place classification scan is already running")


async def classify_all_user_places(
    db: AsyncSession,
    user: models.User,
    *,
    apply_confident: bool = False,
    use_ai: bool = True,
    unlimited: bool | None = None,
) -> PlaceClassifyAllResponse:
    """Inspect all places owned by the user, suggesting online/physical + brand logos.

    Paid tiers scan without limit. Free users get one scan every 60 days
    (empty accounts with 0 places do not consume the cooldown).
    """
    if unlimited is None:
        unlimited = await has_unlimited_scans(db, user)

    user_id = user.id
    claimed_at = await claim_scan(db, user, unlimited=unlimited)

    try:
        stmt = (
            select(Place)
            .filter(Place.owner_id == user_id)
            .order_by(Place.name, Place.id)
        )
        result = await db.execute(stmt)
        places: list[Place] = list(result.scalars().all())

        if not places:
            usage = await _get_usage(db, user)
            finished_at = datetime.now(timezone.utc)
            await _finish_scan(
                db, user_id, claimed_at=claimed_at, counted=False, finished_at=finished_at
            )
            access = _build_access(
                unlimited,
                usage.last_scan_at if usage is not None else None,
                finished_at,
            )
            return PlaceClassifyAllResponse(
                total=0,
                detected_count=0,
                unknown_count=0,
                changes_count=0,
                logos_found_count=0,
                applied_count=0,
                scans_remaining=access.scans_remaining,
                last_scan_at=access.last_scan_at,
                next_available_at=access.next_available_at,
                items=[],
            )

        classifications = await classify_place_names(
            [p.name or "" for p in places],
            use_ai=use_ai,
            ai_timeout_seconds=AI_BULK_TIMEOUT_SECONDS,
        )

        items: list[PlaceBulkClassificationItem] = []
        detected_count = 0
        unknown_count = 0
        changes_count = 0
        logos_found_count = 0
        applied_count = 0
        now = datetime.now(timezone.utc)

        for place, cls_result in zip(places, classifications, strict=True):
            current_is_online = bool(place.is_online)
            current_domain = place.domain
            current_logo_url = place.logo_url
            suggested_domain = cls_result.domain or current_domain
            suggested_logo_url = cls_result.logo_url or (
                build_favicon_url(suggested_domain)
                if suggested_domain
                else current_logo_url
            )

            is_online_changed = (
                cls_result.status == "detected"
                and cls_result.is_online is not None
                and cls_result.is_online != current_is_online
            )
            logo_changed = bool(
                (suggested_domain and suggested_domain != current_domain)
                or (suggested_logo_url and suggested_logo_url != current_logo_url)
            )

            if cls_result.status == "detected":
                detected_count += 1
            else:
                unknown_count += 1

            if is_online_changed:
                changes_count += 1
            if logo_changed and suggested_logo_url:
                logos_found_count += 1

            applied = False
            if apply_confident and (is_online_changed or logo_changed):
                if is_online_changed and cls_result.is_online is not None:
                    place.is_online = cls_result.is_online
                if suggested_domain and suggested_domain != current_domain:
                    place.domain = suggested_domain
                if suggested_logo_url and suggested_logo_url != current_logo_url:
                    place.logo_url = suggested_logo_url
                place.updated_at = now
                applied = True
                applied_count += 1

            items.append(
                PlaceBulkClassificationItem(
                    place_id=place.id,
                    name=place.name or "",
                    current_is_online=current_is_online,
                    current_domain=current_domain,
                    current_logo_url=current_logo_url,
                    status=cls_result.status,
                    suggested_is_online=cls_result.is_online,
                    suggested_domain=suggested_domain,
                    suggested_logo_url=suggested_logo_url,
                    confidence=cls_result.confidence,
                    source=cls_result.source,
                    reason=cls_result.reason,
                    is_online_changed=is_online_changed,
                    logo_changed=logo_changed,
                    applied=applied,
                )
            )

        finished_at = datetime.now(timezone.utc)
        saved = await _finish_scan(
            db,
            user_id,
            claimed_at=claimed_at,
            counted=True,
            finished_at=finished_at,
        )
        if not saved:
            raise ConflictError("Another scan took over; this result was not saved")

        if applied_count > 0:
            await invalidate_user_cache(user_id)

        access = _build_access(unlimited, finished_at, finished_at)
        return PlaceClassifyAllResponse(
            total=len(places),
            detected_count=detected_count,
            unknown_count=unknown_count,
            changes_count=changes_count,
            logos_found_count=logos_found_count,
            applied_count=applied_count,
            scans_remaining=access.scans_remaining,
            last_scan_at=access.last_scan_at,
            next_available_at=access.next_available_at,
            items=items,
        )
    except asyncio.CancelledError:
        _release_in_background(user_id, claimed_at)
        raise
    except ConflictError:
        raise
    except BaseException:
        await release_scan(db, user_id, claimed_at)
        raise


async def bulk_update_places(
    db: AsyncSession,
    user: models.User,
    updates: Sequence[PlaceBulkUpdateItem],
) -> PlaceBulkUpdateResponse:
    """Apply user-approved online/physical and domain/logo updates in one transaction."""
    if not updates:
        return PlaceBulkUpdateResponse(updated_count=0, places=[])

    ids = [item.id for item in updates]
    result = await db.execute(select(Place).filter(Place.id.in_(ids)))
    places_by_id = {p.id: p for p in result.scalars().all()}

    is_super = crud.user.is_superuser(user)
    now = datetime.now(timezone.utc)
    updated_places: list[Place] = []
    updated_ids: set[int] = set()

    for item in updates:
        place = places_by_id.get(item.id)
        if not place:
            raise NotFoundError(f"Place {item.id} not found")
        if not is_super and place.owner_id != user.id:
            raise PermissionDeniedError("Not enough permissions")

        fields_set = item.model_fields_set
        changed = False

        if "is_online" in fields_set and item.is_online is not None:
            if place.is_online != item.is_online:
                place.is_online = item.is_online
                changed = True

        if "domain" in fields_set:
            normalized = normalize_domain(item.domain)
            if place.domain != normalized:
                place.domain = normalized
                changed = True
            if "logo_url" not in fields_set:
                derived_logo = build_favicon_url(normalized)
                if place.logo_url != derived_logo:
                    place.logo_url = derived_logo
                    changed = True

        if "logo_url" in fields_set:
            cleaned_logo = normalize_logo_url(item.logo_url)
            if place.logo_url != cleaned_logo:
                place.logo_url = cleaned_logo
                changed = True

        if changed:
            place.updated_at = now
            if place.id not in updated_ids:
                updated_ids.add(place.id)
                updated_places.append(place)

    if updated_places:
        await db.commit()
        for place in updated_places:
            await db.refresh(place)
        owner_ids = {p.owner_id for p in updated_places if p.owner_id is not None}
        for owner_id in owner_ids:
            await invalidate_user_cache(owner_id)

    return PlaceBulkUpdateResponse(
        updated_count=len(updated_places),
        places=updated_places,
    )
