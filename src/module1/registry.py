"""In-memory registries for Metrics, PriceBooks, and Customers (Module 1)."""

from decimal import Decimal

from src.models import Customer, Metric, PriceBook, TierBand


class RegistryError(ValueError):
    """Raised when registering an invalid, duplicate, or dangling entity."""


def _require_non_empty(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(f"{field_name} must be a non-empty string")


def _require_decimal(value: Decimal, field_name: str, *, allow_zero: bool = True) -> None:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise RegistryError(f"{field_name} must be a Decimal (never float)")
    if not value.is_finite():
        raise RegistryError(f"{field_name} must be finite")
    if allow_zero and value < Decimal("0"):
        raise RegistryError(f"{field_name} cannot be negative")
    if not allow_zero and value <= Decimal("0"):
        raise RegistryError(f"{field_name} must be greater than zero")


def _require_non_negative_int(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RegistryError(f"{field_name} must be an int")
    if value < 0:
        raise RegistryError(f"{field_name} cannot be negative")


class Registry:
    """In-memory catalog enforcing referential and numeric invariants."""

    def __init__(self) -> None:
        self._metrics: dict[str, Metric] = {}
        self._price_books: dict[str, PriceBook] = {}
        self._customers: dict[str, Customer] = {}

    def register_metric(self, metric: Metric) -> Metric:
        """Register a Metric after validating uniqueness and positive rounding_unit."""
        _require_non_empty(metric.id, "metric.id")
        _require_non_empty(metric.unit, "metric.unit")
        if metric.id in self._metrics:
            raise RegistryError(f"Duplicate metric ID: {metric.id}")
        _require_decimal(metric.rounding_unit, "metric.rounding_unit", allow_zero=False)

        self._metrics[metric.id] = metric
        return metric

    def register_price_book(self, price_book: PriceBook) -> PriceBook:
        """Register a PriceBook after validating metric reference, tiers, and rates."""
        _require_non_empty(price_book.id, "price_book.id")
        _require_non_empty(price_book.metric_id, "price_book.metric_id")
        if price_book.id in self._price_books:
            raise RegistryError(f"Duplicate price_book ID: {price_book.id}")
        if price_book.metric_id not in self._metrics:
            raise RegistryError(f"Unknown metric_id referenced by price_book: {price_book.metric_id}")
        _require_decimal(price_book.overage_multiplier, "price_book.overage_multiplier")

        if not price_book.tiers:
            raise RegistryError("price_book.tiers must contain at least one TierBand")

        self._validate_tiers(price_book.tiers)
        self._price_books[price_book.id] = price_book
        return price_book

    def register_customer(self, customer: Customer) -> Customer:
        """Register a Customer after validating price_book reference, commitment, and quotas."""
        _require_non_empty(customer.id, "customer.id")
        _require_non_empty(customer.price_book_id, "customer.price_book_id")
        if customer.id in self._customers:
            raise RegistryError(f"Duplicate customer ID: {customer.id}")
        if customer.price_book_id not in self._price_books:
            raise RegistryError(
                f"Unknown price_book_id referenced by customer: {customer.price_book_id}"
            )
        _require_decimal(customer.commitment, "customer.commitment")
        _require_non_negative_int(customer.quota, "customer.quota")
        _require_non_negative_int(customer.rate_limit, "customer.rate_limit")

        self._customers[customer.id] = customer
        return customer

    @staticmethod
    def _validate_tiers(tiers: tuple[TierBand, ...]) -> None:
        prev_band: TierBand | None = None
        for idx, band in enumerate(tiers):
            _require_decimal(band.min_qty, f"tiers[{idx}].min_qty")
            _require_decimal(band.rate, f"tiers[{idx}].rate")
            if band.max_qty is not None:
                _require_decimal(band.max_qty, f"tiers[{idx}].max_qty")
                if band.max_qty < band.min_qty:
                    raise RegistryError(f"tiers[{idx}].max_qty cannot be less than min_qty")
            elif idx != len(tiers) - 1:
                raise RegistryError("Only the final TierBand may have max_qty=None")

            if prev_band is not None:
                if prev_band.max_qty is None:
                    raise RegistryError("Unbounded TierBand must be last")
                if band.min_qty < prev_band.max_qty:
                    raise RegistryError(
                        f"tiers[{idx}].min_qty ({band.min_qty}) overlaps previous max_qty ({prev_band.max_qty})"
                    )
            prev_band = band

    def has_metric(self, metric_id: str) -> bool:
        return metric_id in self._metrics

    def has_price_book(self, price_book_id: str) -> bool:
        return price_book_id in self._price_books

    def has_customer(self, customer_id: str) -> bool:
        return customer_id in self._customers

    def get_metric(self, metric_id: str) -> Metric | None:
        return self._metrics.get(metric_id)

    def get_price_book(self, price_book_id: str) -> PriceBook | None:
        return self._price_books.get(price_book_id)

    def get_customer(self, customer_id: str) -> Customer | None:
        return self._customers.get(customer_id)
