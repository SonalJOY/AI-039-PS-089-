# Week 1 Design: Module 1 (Ingestion & Validation) — PS-089

**Project:** PS-089 — API Usage Metering, Tiered Pricing and Overage Engine  
**Module Scope:** Module 1 (Ingestion, Validation, Entity Registry) & Shared Data Contracts (`src/models.py`)  
**Runtime Constraints:** Python 3.10+ standard library only (`Decimal` for all numeric rates/amounts, timezone-aware `datetime` in `timezone.utc`).

---

## 1. Module 1 Scope & Architecture

Module 1 acts as the single authoritative gatekeeper for incoming usage telemetry and catalog registration before any event reaches Module 2 (Metering & Rating) or Module 3 (Quota & Rate Limiting).

### Responsibilities
1. **Catalog Registration (`src/module1/registry.py`)**:
   - Maintains in-memory registries for `Metric`, `PriceBook`, and `Customer`.
   - Enforces referential integrity (`PriceBook.metric_id` -> `Metric.id`; `Customer.price_book_id` -> `PriceBook.id`), unique IDs, and non-negative `Decimal` / `int` bounds (positive `rounding_unit`, ordered non-overlapping `TierBand` definitions).
2. **Event Validation Pipeline (`src/module1/validator.py`)**:
   - Normalizes and verifies timezone-aware UTC timestamps (`ensure_utc`) and `Decimal` usage values.
   - Executes business rules in a strict deterministic order so rejected or late events never pollute the idempotency cache.
   - Emits an audit `IngestionDecision` for every attempt and an immutable `ValidatedEvent` only when `status == ACCEPTED`.
3. **Command Driver & Parser (`src/module1/parser.py`)**:
   - Parses `REGISTER_METRIC`, `REGISTER_PRICE_BOOK`, `REGISTER_CUSTOMER`, and `INGEST_EVENT` lines into Module 1 calls.

### Strict Validation Order (`EventValidator.validate`)

```text
RawEvent
  │
  ▼
[a] Entity Exists? (customer_id & metric_id in Registry)
  ├── NO  ──► IngestionDecision(REJECTED, "UNKNOWN_ENTITY"), None
  ▼ YES
[b] Future Timestamp Check [BR-02]: event_ts > ingestion_ts + 5m ?
  ├── YES ──► IngestionDecision(REJECTED, "FUTURE_TIMESTAMP"), None
  ▼ NO
[c] Late Event Check [BR-02]: ingestion_ts - event_ts > 72h ?
  ├── YES ──► IngestionDecision(LATE, "EXCEEDED_72H_WINDOW"), None
  ▼ NO
[d] Idempotency Check [BR-01]: key seen with (ingestion_ts - prev_ts) <= 24h ?
  ├── YES ──► IngestionDecision(DUPLICATE, "DUPLICATE_WITHIN_24H"), None
  │   NO  ──► Store/overwrite cache[idempotency_key] = ingestion_ts
  ▼
[e] UTC Month Attribution [BR-11]: usage_month & M+1 day 3 23:59:59 UTC cutoff
  │
  ▼
[f] Emit (IngestionDecision(ACCEPTED, "ACCEPTED"), ValidatedEvent)
```

> **Why order matters:** Steps `(a)`, `(b)`, and `(c)` run **before** step `(d)`. Therefore, an `UNKNOWN_ENTITY`, `FUTURE_TIMESTAMP`, or `EXCEEDED_72H_WINDOW` attempt never inserts or updates `idempotency_key` in the cache, allowing a valid retry with the same key to succeed.

---

## 2. Business Rules Owned by Module 1

| Rule ID | Name | Specification | Outcome / Side Effect |
| :--- | :--- | :--- | :--- |
| **BR-01** | **Idempotency (24h Sliding Window)** | Track `idempotency_key -> accepted_ingestion_ts_utc`. If an incoming key was accepted within `<= timedelta(hours=24)` (`ingestion_ts - prev_ts <= 24h`), reject as duplicate without updating the cached timestamp. If `> 24h` has elapsed, overwrite the cached timestamp with the new `ingestion_ts` and accept. Rejected (`REJECTED`) and late (`LATE`) events are **never** cached. | `DUPLICATE` (`DUPLICATE_WITHIN_24H`) or cache update + `ACCEPTED` |
| **BR-02** | **Future & Late Window Enforcement** | **Future skew:** Reject if `event_ts_utc > ingestion_ts_utc + timedelta(minutes=5)`.<br>**Late arrival:** Reject as late if `ingestion_ts_utc - event_ts_utc > timedelta(hours=72)`. | `REJECTED` (`FUTURE_TIMESTAMP`) or `LATE` (`EXCEEDED_72H_WINDOW`) |
| **BR-11** | **UTC Month Attribution & 3rd-of-M+1 Cutoff** | `usage_month` is the UTC `YYYY-MM` of `event_ts_utc` (month `M`). The close cutoff is day `3` of month `M+1` at `23:59:59 UTC`. If `ingestion_ts_utc <= cutoff`, `billing_month = usage_month` (`M`) and `is_adjustment = False`. If `ingestion_ts_utc > cutoff`, `billing_month = M+1` and `is_adjustment = True`. | Populates `usage_month`, `billing_month`, `is_adjustment` on `ValidatedEvent` |

---

## 3. Shared Data Contracts Exported to Module 2 & Module 3 (`src/models.py`)

All contracts are immutable (`@dataclass(frozen=True)`) and strictly typed:

- **Enums**:
  - `AggregationType`: `SUM`, `MAX_AVG`, `UNIQUE`
  - `TierType`: `VOLUME`, `GRADUATED`
  - `PlanType`: `STARTER`, `GROWTH`, `SCALE`
  - `DecisionStatus`: `ACCEPTED`, `DUPLICATE`, `LATE`, `REJECTED`
- **Catalog Entities**:
  - `Metric(id, unit, aggregation, rounding_unit: Decimal)`
  - `TierBand(min_qty: Decimal, max_qty: Decimal | None, rate: Decimal)`
  - `PriceBook(id, metric_id, tier_type, tiers: tuple[TierBand, ...], overage_multiplier: Decimal)`
  - `Customer(id, plan, price_book_id, commitment: Decimal, quota: int, rate_limit: int, overage_enabled: bool)`
- **Ingestion Outputs**:
  - `ValidatedEvent(event_id, idempotency_key, customer_id, metric_id, value: Decimal, user_id: str | None, event_ts_utc: datetime, ingestion_ts_utc: datetime, usage_month: str, billing_month: str, is_adjustment: bool)`
  - `IngestionDecision(event_id, idempotency_key, status: DecisionStatus, reason: str)`

Module 2 consumes `ValidatedEvent`, `Metric`, `PriceBook`, and `Customer` to aggregate usage by `(customer_id, metric_id, billing_month)` and compute tiered/overage charges. Module 3 consumes `Customer.quota`, `Customer.rate_limit`, and `ValidatedEvent` timestamps/values.

---

## 4. Walkthrough of the Two Module 1 Edge Cases

### Edge Case 1: Idempotency Window Boundary & Cache Non-Poisoning (`BR-01`)
1. **Exact `24h 00m 00s` vs `24h 00m 01s`:**
   - Event `E1` with `idempotency_key="k1"` is accepted at `ingestion_ts = 2026-01-10T12:00:00Z`. Cache stores `{"k1": 2026-01-10T12:00:00Z}`.
   - Retry `E2` with `"k1"` arrives at `2026-01-11T12:00:00Z`. Elapsed time is `timedelta(hours=24)` (`<= 24h`), so `E2` returns `DUPLICATE` (`DUPLICATE_WITHIN_24H`), and the cached timestamp remains `2026-01-10T12:00:00Z`.
   - Retry `E3` with `"k1"` arrives at `2026-01-11T12:00:01Z`. Elapsed time is `24h 00m 01s` (`> 24h`), so `E3` is `ACCEPTED`, and the cache overwrites `"k1"` with `2026-01-11T12:00:01Z`.
2. **Non-poisoning on failed attempts:**
   - Suppose an event with `"k2"` fails step `(a)` (`UNKNOWN_ENTITY`), step `(b)` (`FUTURE_TIMESTAMP`), or step `(c)` (`EXCEEDED_72H_WINDOW`).
   - Because step `(d)` has not been reached, `"k2"` is **not** written to `_idempotency_cache`. When the producer immediately retries `"k2"` with corrected metadata/timestamps, it is evaluated fresh and `ACCEPTED`.

### Edge Case 2: Month-Boundary UTC Attribution & Late Adjustment (`BR-11` vs `BR-02`)
1. **Last second of month `M` ingested before cutoff:**
   - An event occurs at `2026-01-31T23:59:59Z` (`usage_month = "2026-01"`) and is ingested on `2026-02-02T10:00:00Z`.
   - Delay is `34h 00m 01s <= 72h` (passes BR-02).
   - Cutoff for `M = 2026-01` is `2026-02-03T23:59:59Z`. Since `2026-02-02T10:00:00Z <= cutoff`, `billing_month = "2026-01"` and `is_adjustment = False`.
2. **Interaction between BR-02 (`72h`) and BR-11 (`M+1` day 3 `23:59:59 UTC` cutoff):**
   - Calendar note: in UTC, adding `72 hours` to the last instant of any month `M` (`last_day_of_M 23:59:59.999999 UTC`) lands on day `3` of `M+1` at `23:59:59.999999 UTC` (because `Jan 31 + 3d = Feb 3`, `Apr 30 + 3d = May 3`, `Feb 28 + 3d = Mar 3`, `Feb 29 + 3d = Mar 3`).
   - Consequently, under the default `72h` late window:
     - An event ingested on day `4` of `M+1` (`>= M+1-04 00:00:00Z`) for any UTC timestamp in month `M` has `ingestion_ts - event_ts > 72h`, so **BR-02 rejects it as `LATE` at step `(c)`** before step `(e)` runs.
     - Under the default `72h` window, `is_adjustment = True` occurs only in the sub-second boundary on day `3` (`event_ts` in `M` with nonzero microseconds, ingested on day `3` at `23:59:59.<micros>Z > 23:59:59Z`).
   - If `late_window` is configured wider than `72h` (e.g., `96h`), an event from month `M` ingested on day `4` of `M+1` passes step `(c)`, hits `ingestion_ts > cutoff` in step `(e)`, and emits `ACCEPTED` with `usage_month = M`, `billing_month = M+1`, and `is_adjustment = True`.
