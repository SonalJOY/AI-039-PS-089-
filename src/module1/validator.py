"""Event validation pipeline for Module 1 (BR-01, BR-02, BR-11)."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.models import DecisionStatus, IngestionDecision, ValidatedEvent
from src.module1.registry import Registry

# BR-01: 24-hour idempotency deduplication window measured from accepted ingestion_ts.
IDEMPOTENCY_WINDOW = timedelta(hours=24)

# BR-02: Future skew tolerance (+5 minutes) and maximum late ingestion window (72 hours).
MAX_FUTURE_SKEW = timedelta(minutes=5)
MAX_LATE_WINDOW = timedelta(hours=72)

# BR-11: Billing month close cutoff is day 3 of M+1 at 23:59:59 UTC.
CUTOFF_DAY_IN_NEXT_MONTH = 3


@dataclass(frozen=True)
class RawEvent:
    """Unvalidated incoming usage event prior to Module 1 checks."""

    event_id: str
    idempotency_key: str
    customer_id: str
    metric_id: str
    value: Decimal
    user_id: str | None
    event_ts_utc: datetime
    ingestion_ts_utc: datetime


def ensure_utc(ts: datetime, field_name: str) -> datetime:
    """Validate timezone awareness and normalize a datetime to UTC."""
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime in UTC")
    return ts.astimezone(timezone.utc)


def attribute_billing_month(
    event_ts_utc: datetime,
    ingestion_ts_utc: datetime,
) -> tuple[str, str, bool]:
    """Compute (usage_month, billing_month, is_adjustment) under BR-11.

    BR-11:
    - usage_month is the UTC YYYY-MM of event_ts_utc (month M).
    - Cutoff is M+1 day 3 at 23:59:59 UTC.
    - If ingestion_ts_utc <= cutoff: billing_month = M, is_adjustment = False.
    - If ingestion_ts_utc > cutoff:  billing_month = M+1, is_adjustment = True.
    """
    event_utc = ensure_utc(event_ts_utc, "event_ts_utc")
    ingestion_utc = ensure_utc(ingestion_ts_utc, "ingestion_ts_utc")

    usage_month = f"{event_utc.year:04d}-{event_utc.month:02d}"
    if event_utc.month == 12:
        next_year, next_month = event_utc.year + 1, 1
    else:
        next_year, next_month = event_utc.year, event_utc.month + 1

    next_month_str = f"{next_year:04d}-{next_month:02d}"
    cutoff_utc = datetime(
        next_year,
        next_month,
        CUTOFF_DAY_IN_NEXT_MONTH,
        23,
        59,
        59,
        tzinfo=timezone.utc,
    )

    if ingestion_utc <= cutoff_utc:
        return usage_month, usage_month, False
    return usage_month, next_month_str, True


class EventValidator:
    """Stateful Module 1 ingestion validator enforcing BR-01, BR-02, and BR-11."""

    def __init__(
        self,
        registry: Registry,
        *,
        idempotency_window: timedelta = IDEMPOTENCY_WINDOW,
        future_skew_limit: timedelta = MAX_FUTURE_SKEW,
        late_window: timedelta = MAX_LATE_WINDOW,
    ) -> None:
        self._registry = registry
        self._idempotency_window = idempotency_window
        self._future_skew_limit = future_skew_limit
        self._late_window = late_window
        # BR-01: Maps accepted idempotency_key -> accepted ingestion_ts_utc.
        # Rejected and late events are never stored here.
        self._idempotency_cache: dict[str, datetime] = {}

    def validate(self, raw: RawEvent) -> tuple[IngestionDecision, ValidatedEvent | None]:
        """Run the strict Module 1 validation pipeline on a RawEvent.

        Order:
          a) Unknown customer_id / metric_id -> REJECTED (UNKNOWN_ENTITY)
          b) BR-02 future check: event_ts > ingestion_ts + 5m -> REJECTED (FUTURE_TIMESTAMP)
          c) BR-02 late check: ingestion_ts - event_ts > 72h -> LATE (EXCEEDED_72H_WINDOW)
          d) BR-01 idempotency: seen within <= 24h -> DUPLICATE (DUPLICATE_WITHIN_24H);
             otherwise > 24h (or unseen) overwrites cache and proceeds
          e) BR-11 UTC month attribution & M+1 day 3 23:59:59 UTC cutoff
          f) Emit (IngestionDecision(ACCEPTED), ValidatedEvent)
        """
        if isinstance(raw.value, bool) or not isinstance(raw.value, Decimal):
            raise ValueError("RawEvent.value must be a Decimal (never float)")
        if not raw.value.is_finite():
            raise ValueError("RawEvent.value must be finite")

        event_ts = ensure_utc(raw.event_ts_utc, "event_ts_utc")
        ingestion_ts = ensure_utc(raw.ingestion_ts_utc, "ingestion_ts_utc")

        # Step (a): Verify customer_id and metric_id exist in Registry.
        if not (
            self._registry.has_customer(raw.customer_id)
            and self._registry.has_metric(raw.metric_id)
        ):
            return (
                IngestionDecision(
                    event_id=raw.event_id,
                    idempotency_key=raw.idempotency_key,
                    status=DecisionStatus.REJECTED,
                    reason="UNKNOWN_ENTITY",
                ),
                None,
            )

        # Step (b) [BR-02]: Reject events more than 5 minutes in the future.
        if event_ts > ingestion_ts + self._future_skew_limit:
            return (
                IngestionDecision(
                    event_id=raw.event_id,
                    idempotency_key=raw.idempotency_key,
                    status=DecisionStatus.REJECTED,
                    reason="FUTURE_TIMESTAMP",
                ),
                None,
            )

        # Step (c) [BR-02]: Reject events arriving more than 72 hours after event_ts.
        if ingestion_ts - event_ts > self._late_window:
            return (
                IngestionDecision(
                    event_id=raw.event_id,
                    idempotency_key=raw.idempotency_key,
                    status=DecisionStatus.LATE,
                    reason="EXCEEDED_72H_WINDOW",
                ),
                None,
            )

        # Step (d) [BR-01]: Deduplicate idempotency_key within <= 24 hours of accepted ingestion_ts.
        # Note: Steps (a)-(c) returned early, so rejected/late events never enter this cache.
        previous_ingestion_ts = self._idempotency_cache.get(raw.idempotency_key)
        if previous_ingestion_ts is not None:
            if ingestion_ts - previous_ingestion_ts <= self._idempotency_window:
                return (
                    IngestionDecision(
                        event_id=raw.event_id,
                        idempotency_key=raw.idempotency_key,
                        status=DecisionStatus.DUPLICATE,
                        reason="DUPLICATE_WITHIN_24H",
                    ),
                    None,
                )

        # Unseen key or > 24h elapsed since last accepted ingestion: record/overwrite timestamp.
        self._idempotency_cache[raw.idempotency_key] = ingestion_ts

        # Step (e) [BR-11]: Attribute usage_month and billing_month with M+1 day 3 cutoff.
        usage_month, billing_month, is_adjustment = attribute_billing_month(
            event_ts,
            ingestion_ts,
        )

        # Step (f): Emit accepted decision and immutable ValidatedEvent for Module 2/3.
        validated = ValidatedEvent(
            event_id=raw.event_id,
            idempotency_key=raw.idempotency_key,
            customer_id=raw.customer_id,
            metric_id=raw.metric_id,
            value=raw.value,
            user_id=raw.user_id,
            event_ts_utc=event_ts,
            ingestion_ts_utc=ingestion_ts,
            usage_month=usage_month,
            billing_month=billing_month,
            is_adjustment=is_adjustment,
        )
        decision = IngestionDecision(
            event_id=raw.event_id,
            idempotency_key=raw.idempotency_key,
            status=DecisionStatus.ACCEPTED,
            reason="ACCEPTED",
        )
        return decision, validated
