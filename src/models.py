"""Shared data contracts for PS-089 (Module 1 -> Module 2 & Module 3).

All numeric rates and quantities use Decimal (never float) to avoid binary
floating-point rounding drift. All timestamps are timezone-aware UTC datetimes.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum


class AggregationType(str, Enum):
    """How raw usage events for a metric are aggregated over a billing period."""

    SUM = "SUM"
    MAX_AVG = "MAX_AVG"
    UNIQUE = "UNIQUE"


class TierType(str, Enum):
    """Pricing tier evaluation model used by Module 2 rating."""

    VOLUME = "VOLUME"
    GRADUATED = "GRADUATED"


class PlanType(str, Enum):
    """Customer subscription plan tier."""

    STARTER = "STARTER"
    GROWTH = "GROWTH"
    SCALE = "SCALE"


class DecisionStatus(str, Enum):
    """Outcome emitted by Module 1 ingestion validation."""

    ACCEPTED = "ACCEPTED"
    DUPLICATE = "DUPLICATE"
    LATE = "LATE"
    REJECTED = "REJECTED"


@dataclass(frozen=True)
class Metric:
    """Billable usage metric definition."""

    id: str
    unit: str
    aggregation: AggregationType
    rounding_unit: Decimal


@dataclass(frozen=True)
class TierBand:
    """Single quantity band inside a PriceBook."""

    min_qty: Decimal
    max_qty: Decimal | None
    rate: Decimal


@dataclass(frozen=True)
class PriceBook:
    """Pricing schedule bound to a Metric."""

    id: str
    metric_id: str
    tier_type: TierType
    tiers: tuple[TierBand, ...]
    overage_multiplier: Decimal


@dataclass(frozen=True)
class Customer:
    """Tenant account configuration shared across Ingestion, Rating, and Rate Limiting."""

    id: str
    plan: PlanType
    price_book_id: str
    commitment: Decimal
    quota: int
    rate_limit: int
    overage_enabled: bool


@dataclass(frozen=True)
class ValidatedEvent:
    """Immutable usage event emitted by Module 1 after passing BR-01, BR-02, and BR-11."""

    event_id: str
    idempotency_key: str
    customer_id: str
    metric_id: str
    value: Decimal
    user_id: str | None
    event_ts_utc: datetime
    ingestion_ts_utc: datetime
    usage_month: str
    billing_month: str
    is_adjustment: bool


@dataclass(frozen=True)
class IngestionDecision:
    """Audit decision produced for every ingested event attempt."""

    event_id: str
    idempotency_key: str
    status: DecisionStatus
    reason: str
