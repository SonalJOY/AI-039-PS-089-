"""Command-file parser and CLI driver stub for Module 1.

Expected command syntax (blank lines and `#` comments are ignored):
  REGISTER_METRIC id=... unit=... aggregation=SUM|MAX_AVG|UNIQUE rounding_unit=...
  REGISTER_PRICE_BOOK id=... metric_id=... tier_type=VOLUME|GRADUATED tiers=0:1000:0.01,1000:None:0.005 overage_multiplier=1.5
  REGISTER_CUSTOMER id=... plan=STARTER|GROWTH|SCALE price_book_id=... commitment=... quota=... rate_limit=... overage_enabled=true|false
  INGEST_EVENT event_id=... idempotency_key=... customer_id=... metric_id=... value=... [user_id=...] event_ts=... ingestion_ts=...
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import shlex
import sys
from typing import Iterable

from src.models import (
    AggregationType,
    Customer,
    IngestionDecision,
    Metric,
    PlanType,
    PriceBook,
    TierBand,
    TierType,
    ValidatedEvent,
)
from src.module1.registry import Registry
from src.module1.validator import EventValidator, RawEvent


class ParseError(ValueError):
    """Raised when a command line is malformed."""


@dataclass(frozen=True)
class CommandResult:
    """Result returned by executing a single parsed command."""

    command: str
    decision: IngestionDecision | None = None
    event: ValidatedEvent | None = None


def _parse_kv_args(tokens: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            raise ParseError(f"Expected key=value token, got: {token!r}")
        key, val = token.split("=", 1)
        if not key:
            raise ParseError(f"Empty key in token: {token!r}")
        params[key] = val
    return params


def _require_fields(params: dict[str, str], required: tuple[str, ...], command: str) -> None:
    missing = [field for field in required if field not in params]
    if missing:
        raise ParseError(f"{command} missing required fields: {', '.join(missing)}")


def _parse_bool(raw: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ParseError(f"Invalid boolean value: {raw!r}")


def _parse_utc_timestamp(raw: str) -> datetime:
    # Support trailing 'Z' across Python 3.10+ as well as explicit '+00:00' offsets.
    iso = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ParseError(f"Timestamp must include timezone offset (e.g. Z or +00:00): {raw!r}")
    return dt.astimezone(timezone.utc)


def _parse_tiers(raw: str) -> tuple[TierBand, ...]:
    bands: list[TierBand] = []
    for part in raw.split(","):
        segments = part.split(":")
        if len(segments) != 3:
            raise ParseError(f"Invalid tier specification {part!r}; expected min:max:rate")
        min_raw, max_raw, rate_raw = segments
        max_qty = None if max_raw.lower() in {"none", "null", "inf", "*"} else Decimal(max_raw)
        bands.append(
            TierBand(
                min_qty=Decimal(min_raw),
                max_qty=max_qty,
                rate=Decimal(rate_raw),
            )
        )
    return tuple(bands)


def parse_and_execute_line(
    line: str,
    registry: Registry,
    validator: EventValidator,
) -> CommandResult | None:
    """Parse and execute a single command line; return None for blank/comment lines."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None

    tokens = shlex.split(stripped)
    command = tokens[0].upper()
    params = _parse_kv_args(tokens[1:])

    if command == "REGISTER_METRIC":
        _require_fields(params, ("id", "unit", "aggregation", "rounding_unit"), command)
        metric = Metric(
            id=params["id"],
            unit=params["unit"],
            aggregation=AggregationType(params["aggregation"].upper()),
            rounding_unit=Decimal(params["rounding_unit"]),
        )
        registry.register_metric(metric)
        return CommandResult(command=command)

    if command == "REGISTER_PRICE_BOOK":
        _require_fields(
            params,
            ("id", "metric_id", "tier_type", "tiers", "overage_multiplier"),
            command,
        )
        price_book = PriceBook(
            id=params["id"],
            metric_id=params["metric_id"],
            tier_type=TierType(params["tier_type"].upper()),
            tiers=_parse_tiers(params["tiers"]),
            overage_multiplier=Decimal(params["overage_multiplier"]),
        )
        registry.register_price_book(price_book)
        return CommandResult(command=command)

    if command == "REGISTER_CUSTOMER":
        _require_fields(
            params,
            ("id", "plan", "price_book_id", "commitment", "quota", "rate_limit", "overage_enabled"),
            command,
        )
        customer = Customer(
            id=params["id"],
            plan=PlanType(params["plan"].upper()),
            price_book_id=params["price_book_id"],
            commitment=Decimal(params["commitment"]),
            quota=int(params["quota"]),
            rate_limit=int(params["rate_limit"]),
            overage_enabled=_parse_bool(params["overage_enabled"]),
        )
        registry.register_customer(customer)
        return CommandResult(command=command)

    if command == "INGEST_EVENT":
        _require_fields(
            params,
            ("event_id", "idempotency_key", "customer_id", "metric_id", "value", "event_ts", "ingestion_ts"),
            command,
        )
        raw_user_id = params.get("user_id")
        user_id = None if raw_user_id in (None, "", "None", "null") else raw_user_id
        raw_event = RawEvent(
            event_id=params["event_id"],
            idempotency_key=params["idempotency_key"],
            customer_id=params["customer_id"],
            metric_id=params["metric_id"],
            value=Decimal(params["value"]),
            user_id=user_id,
            event_ts_utc=_parse_utc_timestamp(params["event_ts"]),
            ingestion_ts_utc=_parse_utc_timestamp(params["ingestion_ts"]),
        )
        decision, validated = validator.validate(raw_event)
        return CommandResult(command=command, decision=decision, event=validated)

    raise ParseError(f"Unsupported command: {command}")


def run_commands(
    lines: Iterable[str],
    registry: Registry | None = None,
    validator: EventValidator | None = None,
) -> list[CommandResult]:
    """Execute a stream of command lines and return non-comment CommandResults."""
    active_registry = registry if registry is not None else Registry()
    active_validator = validator if validator is not None else EventValidator(active_registry)
    results: list[CommandResult] = []
    for line in lines:
        result = parse_and_execute_line(line, active_registry, active_validator)
        if result is not None:
            results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    """CLI stub for executing a Module 1 command file."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("Usage: python -m src.module1.parser <command_file>", file=sys.stderr)
        return 2

    with open(args[0], "r", encoding="utf-8") as handle:
        results = run_commands(handle)

    for res in results:
        if res.decision is not None:
            print(
                f"{res.decision.event_id} {res.decision.status.value} "
                f"reason={res.decision.reason}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
