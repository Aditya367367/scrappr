from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

EventKind = Literal["activated", "renewed", "updated", "payment_failed", "canceled", "refunded", "ignored"]


class BillingError(Exception):
    pass


class InvalidSignature(BillingError):
    pass


@dataclass
class InvoiceData:
    provider_invoice_id: str
    amount_total: Decimal
    currency: str
    hosted_url: str = ""


@dataclass
class BillingEvent:
    """Provider-agnostic billing event produced from a verified webhook payload."""

    kind: EventKind
    provider: str
    subscription_id: str = ""
    customer_id: str = ""
    user_id: int | None = None
    plan_slug: str | None = None
    provider_price_id: str | None = None
    interval: str | None = None
    status: str | None = None
    cancel_at_period_end: bool | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    invoice: InvoiceData | None = None
    refunded_payment_id: str = ""
    raw_type: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class CheckoutResult:
    redirect_url: str = ""
    # For providers with an embedded checkout (Razorpay): data the template needs.
    template: str = ""
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerifiedWebhook:
    event_id: str
    type: str
    payload: dict[str, Any]


class BillingProvider(ABC):
    name: str
    currency: str

    @abstractmethod
    def create_checkout(self, user, plan, interval: str, request) -> CheckoutResult: ...

    @abstractmethod
    def cancel(self, subscription, at_period_end: bool = True) -> None: ...

    @abstractmethod
    def change_plan(self, subscription, plan, interval: str) -> None: ...

    @abstractmethod
    def verify_webhook(self, body: bytes, headers) -> VerifiedWebhook: ...

    @abstractmethod
    def parse_event(self, event_type: str, payload: dict[str, Any]) -> list[BillingEvent]: ...

    def portal_url(self, subscription, return_url: str) -> str | None:
        return None
