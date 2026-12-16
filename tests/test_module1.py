"""Unit tests for Module 1 (Registry, Validator BR-01/BR-02/BR-11, Parser)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from src.models import (
    AggregationType,
    Customer,
    DecisionStatus,
    Metric,
    PlanType,
    PriceBook,
    TierBand,
    TierType,
)
from src.module1.parser import ParseError, run_commands
from src.module1.registry import Registry, RegistryError
from src.module1.validator import EventValidator, RawEvent, attribute_billing_month


def _build_default_registry() -> Registry:
    reg = Registry()
    reg.register_metric(
        Metric(
            id="api_calls",
            unit="count",
            aggregation=AggregationType.SUM,
            rounding_unit=Decimal("1"),
        )
    )
    reg.register_price_book(
        PriceBook(
            id="pb_starter",
            metric_id="api_calls",
            tier_type=TierType.GRADUATED,
            tiers=(
                TierBand(min_qty=Decimal("0"), max_qty=Decimal("1000"), rate=Decimal("0.01")),
                TierBand(min_qty=Decimal("1000"), max_qty=None, rate=Decimal("0.005")),
            ),
            overage_multiplier=Decimal("1.5"),
        )
    )
    reg.register_customer(
        Customer(
            id="cust_1",
            plan=PlanType.STARTER,
            price_book_id="pb_starter",
            commitment=Decimal("50.00"),
            quota=1000,
            rate_limit=100,
            overage_enabled=True,
        )
    )
    return reg


class TestRegistry(unittest.TestCase):
    def test_rejects_duplicate_ids_and_invalid_references(self) -> None:
        reg = _build_default_registry()

        with self.assertRaises(RegistryError):
            reg.register_metric(
                Metric("api_calls", "count", AggregationType.SUM, Decimal("1"))
            )

        with self.assertRaises(RegistryError):
            reg.register_price_book(
                PriceBook(
                    id="pb_bad_metric",
                    metric_id="unknown_metric",
                    tier_type=TierType.VOLUME,
                    tiers=(TierBand(Decimal("0"), None, Decimal("0.01")),),
                    overage_multiplier=Decimal("1.0"),
                )
            )

        with self.assertRaises(RegistryError):
            reg.register_customer(
                Customer(
                    id="cust_bad_pb",
                    plan=PlanType.GROWTH,
                    price_book_id="unknown_pb",
                    commitment=Decimal("0"),
                    quota=10,
                    rate_limit=10,
                    overage_enabled=False,
                )
            )

    def test_rejects_negative_rates_and_quotas(self) -> None:
        reg = _build_default_registry()

        with self.assertRaises(RegistryError):
            reg.register_metric(
                Metric("neg_round", "ms", AggregationType.MAX_AVG, Decimal("-1"))
            )

        with self.assertRaises(RegistryError):
            reg.register_price_book(
                PriceBook(
                    id="pb_neg_rate",
                    metric_id="api_calls",
                    tier_type=TierType.VOLUME,
                    tiers=(TierBand(Decimal("0"), None, Decimal("-0.01")),),
                    overage_multiplier=Decimal("1.0"),
                )
            )

        with self.assertRaises(RegistryError):
            reg.register_customer(
                Customer(
                    id="cust_neg_quota",
                    plan=PlanType.SCALE,
                    price_book_id="pb_starter",
                    commitment=Decimal("0"),
                    quota=-1,
                    rate_limit=10,
                    overage_enabled=True,
                )
            )


class TestValidatorBusinessRules(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = _build_default_registry()
        self.validator = EventValidator(self.registry)

    def test_br01_idempotency_24h_boundary_and_overwrite(self) -> None:
        t0 = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
        ev1 = RawEvent(
            event_id="ev_1",
            idempotency_key="idem_24h",
            customer_id="cust_1",
            metric_id="api_calls",
            value=Decimal("5"),
            user_id="u1",
            event_ts_utc=t0,
            ingestion_ts_utc=t0,
        )
        d1, v1 = self.validator.validate(ev1)
        self.assertEqual(d1.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(v1)

        # Exact 24h 00m 00s -> DUPLICATE
        t_exact_24h = t0 + timedelta(hours=24)
        ev2 = RawEvent(
            event_id="ev_2",
            idempotency_key="idem_24h",
            customer_id="cust_1",
            metric_id="api_calls",
            value=Decimal("5"),
            user_id="u1",
            event_ts_utc=t_exact_24h,
            ingestion_ts_utc=t_exact_24h,
        )
        d2, v2 = self.validator.validate(ev2)
        self.assertEqual(d2.status, DecisionStatus.DUPLICATE)
        self.assertEqual(d2.reason, "DUPLICATE_WITHIN_24H")
        self.assertIsNone(v2)

        # 24h 00m 01s -> ACCEPTED (and overwrites cached timestamp)
        t_after_24h = t0 + timedelta(hours=24, seconds=1)
        ev3 = RawEvent(
            event_id="ev_3",
            idempotency_key="idem_24h",
            customer_id="cust_1",
            metric_id="api_calls",
            value=Decimal("5"),
            user_id="u1",
            event_ts_utc=t_after_24h,
            ingestion_ts_utc=t_after_24h,
        )
        d3, v3 = self.validator.validate(ev3)
        self.assertEqual(d3.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(v3)

        # Subsequent retry 1 hour after ev_3 uses the overwritten timestamp -> DUPLICATE
        t_retry = t_after_24h + timedelta(hours=1)
        ev4 = RawEvent(
            event_id="ev_4",
            idempotency_key="idem_24h",
            customer_id="cust_1",
            metric_id="api_calls",
            value=Decimal("5"),
            user_id="u1",
            event_ts_utc=t_retry,
            ingestion_ts_utc=t_retry,
        )
        d4, v4 = self.validator.validate(ev4)
        self.assertEqual(d4.status, DecisionStatus.DUPLICATE)
        self.assertIsNone(v4)

    def test_br11_month_end_before_cutoff(self) -> None:
        event_ts = datetime(2026, 1, 31, 23, 59, 59, tzinfo=timezone.utc)
        ingestion_ts = datetime(2026, 2, 2, 10, 0, 0, tzinfo=timezone.utc)
        raw = RawEvent(
            event_id="ev_month_end",
            idempotency_key="idem_m1",
            customer_id="cust_1",
            metric_id="api_calls",
            value=Decimal("10"),
            user_id=None,
            event_ts_utc=event_ts,
            ingestion_ts_utc=ingestion_ts,
        )
        decision, validated = self.validator.validate(raw)
        self.assertEqual(decision.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(validated)
        assert validated is not None
        self.assertEqual(validated.usage_month, "2026-01")
        self.assertEqual(validated.billing_month, "2026-01")
        self.assertFalse(validated.is_adjustment)

    def test_br11_late_adjustment_after_cutoff(self) -> None:
        # Sub-second boundary on day 3 of M+1 is within 72h (BR-02) AND strictly past
        # the M+1 day 3 23:59:59 UTC cutoff (BR-11), producing an accepted adjustment.
        event_ts = datetime(2026, 1, 31, 23, 59, 59, 500000, tzinfo=timezone.utc)
        ingestion_ts = datetime(2026, 2, 3, 23, 59, 59, 500000, tzinfo=timezone.utc)
        raw = RawEvent(
            event_id="ev_adj_day3",
            idempotency_key="idem_adj_day3",
            customer_id="cust_1",
            metric_id="api_calls",
            value=Decimal("12"),
            user_id=None,
            event_ts_utc=event_ts,
            ingestion_ts_utc=ingestion_ts,
        )
        decision, validated = self.validator.validate(raw)
        self.assertEqual(decision.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(validated)
        assert validated is not None
        self.assertEqual(validated.usage_month, "2026-01")
        self.assertEqual(validated.billing_month, "2026-02")
        self.assertTrue(validated.is_adjustment)

        # In UTC, any month-M timestamp ingested on the 4th of M+1 is > 72h old,
        # so default BR-02 rejects it as LATE at step (c); verify BR-11 directly
        # for the 4th of M+1 (including Dec -> Jan year rollover).
        usage_m, billing_m, is_adj = attribute_billing_month(
            datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
            datetime(2026, 1, 4, 12, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(usage_m, "2025-12")
        self.assertEqual(billing_m, "2026-01")
        self.assertTrue(is_adj)

    def test_br02_late_rejection_72h_plus_1s(self) -> None:
        event_ts = datetime(2026, 1, 31, 23, 59, 59, tzinfo=timezone.utc)
        # 72h 00m 00s is still accepted
        ok_ingestion = event_ts + timedelta(hours=72)
        d_ok, v_ok = self.validator.validate(
            RawEvent(
                event_id="ev_72h_ok",
                idempotency_key="idem_72h_ok",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("1"),
                user_id=None,
                event_ts_utc=event_ts,
                ingestion_ts_utc=ok_ingestion,
            )
        )
        self.assertEqual(d_ok.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(v_ok)

        # 72h 00m 01s -> LATE (which also corresponds to 2026-02-04 00:00:00Z)
        late_ingestion = event_ts + timedelta(hours=72, seconds=1)
        d_late, v_late = self.validator.validate(
            RawEvent(
                event_id="ev_72h_late",
                idempotency_key="idem_72h_late",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("1"),
                user_id=None,
                event_ts_utc=event_ts,
                ingestion_ts_utc=late_ingestion,
            )
        )
        self.assertEqual(d_late.status, DecisionStatus.LATE)
        self.assertEqual(d_late.reason, "EXCEEDED_72H_WINDOW")
        self.assertIsNone(v_late)

    def test_br02_future_rejection_over_5m(self) -> None:
        ingestion_ts = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)

        # Exactly +5m -> ACCEPTED
        d_ok, v_ok = self.validator.validate(
            RawEvent(
                event_id="ev_5m_ok",
                idempotency_key="idem_5m_ok",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("2"),
                user_id=None,
                event_ts_utc=ingestion_ts + timedelta(minutes=5),
                ingestion_ts_utc=ingestion_ts,
            )
        )
        self.assertEqual(d_ok.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(v_ok)

        # +5m 01s -> REJECTED
        d_rej, v_rej = self.validator.validate(
            RawEvent(
                event_id="ev_5m_bad",
                idempotency_key="idem_5m_bad",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("2"),
                user_id=None,
                event_ts_utc=ingestion_ts + timedelta(minutes=5, seconds=1),
                ingestion_ts_utc=ingestion_ts,
            )
        )
        self.assertEqual(d_rej.status, DecisionStatus.REJECTED)
        self.assertEqual(d_rej.reason, "FUTURE_TIMESTAMP")
        self.assertIsNone(v_rej)

    def test_rejected_and_late_events_do_not_poison_idempotency_cache(self) -> None:
        now = datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc)

        # 1. REJECTED (UNKNOWN_ENTITY) must not cache key
        d_unknown, _ = self.validator.validate(
            RawEvent(
                event_id="ev_bad_entity",
                idempotency_key="shared_key_rejected",
                customer_id="missing_cust",
                metric_id="api_calls",
                value=Decimal("1"),
                user_id=None,
                event_ts_utc=now,
                ingestion_ts_utc=now,
            )
        )
        self.assertEqual(d_unknown.status, DecisionStatus.REJECTED)

        # 2. REJECTED (FUTURE_TIMESTAMP) must not cache key
        d_future, _ = self.validator.validate(
            RawEvent(
                event_id="ev_bad_future",
                idempotency_key="shared_key_rejected",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("1"),
                user_id=None,
                event_ts_utc=now + timedelta(minutes=10),
                ingestion_ts_utc=now,
            )
        )
        self.assertEqual(d_future.status, DecisionStatus.REJECTED)

        # 3. LATE (EXCEEDED_72H_WINDOW) must not cache key
        d_late, _ = self.validator.validate(
            RawEvent(
                event_id="ev_bad_late",
                idempotency_key="shared_key_rejected",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("1"),
                user_id=None,
                event_ts_utc=now - timedelta(hours=73),
                ingestion_ts_utc=now,
            )
        )
        self.assertEqual(d_late.status, DecisionStatus.LATE)

        # 4. Valid retry with the exact same key succeeds as ACCEPTED
        d_valid, v_valid = self.validator.validate(
            RawEvent(
                event_id="ev_retry_valid",
                idempotency_key="shared_key_rejected",
                customer_id="cust_1",
                metric_id="api_calls",
                value=Decimal("1"),
                user_id=None,
                event_ts_utc=now,
                ingestion_ts_utc=now + timedelta(seconds=10),
            )
        )
        self.assertEqual(d_valid.status, DecisionStatus.ACCEPTED)
        self.assertIsNotNone(v_valid)


class TestParser(unittest.TestCase):
    def test_command_file_execution(self) -> None:
        lines = [
            "# Week 1 sample command sequence",
            "REGISTER_METRIC id=tokens unit=token aggregation=SUM rounding_unit=100",
            "REGISTER_PRICE_BOOK id=pb_tokens metric_id=tokens tier_type=GRADUATED tiers=0:1000:0.002,1000:None:0.001 overage_multiplier=1.25",
            "REGISTER_CUSTOMER id=c_100 plan=GROWTH price_book_id=pb_tokens commitment=25.00 quota=1000 rate_limit=50 overage_enabled=true",
            "INGEST_EVENT event_id=e1 idempotency_key=k1 customer_id=c_100 metric_id=tokens value=500 event_ts=2026-05-01T10:00:00Z ingestion_ts=2026-05-01T10:00:05Z",
            "INGEST_EVENT event_id=e2 idempotency_key=k1 customer_id=c_100 metric_id=tokens value=500 event_ts=2026-05-01T10:00:00Z ingestion_ts=2026-05-01T10:01:00Z",
        ]
        results = run_commands(lines)
        self.assertEqual(len(results), 5)
        self.assertEqual(results[3].decision.status, DecisionStatus.ACCEPTED)
        self.assertEqual(results[4].decision.status, DecisionStatus.DUPLICATE)
        self.assertIsNotNone(results[3].event)
        self.assertEqual(results[3].event.billing_month, "2026-05")

        with self.assertRaises(ParseError):
            run_commands(["UNKNOWN_CMD foo=bar"])


if __name__ == "__main__":
    unittest.main()
