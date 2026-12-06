from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from django.conf import settings

from .base import (
    BillingError,
    BillingEvent,
    BillingProvider,
    CheckoutResult,
    InvalidSignature,
    InvoiceData,
    VerifiedWebhook,
)

EVENT_KINDS = {
    "subscription.activated": "activated",
    "subscription.charged": "renewed",
    "subscription.updated": "updated",
    "subscription.pending": "payment_failed",
    "subscription.halted": "payment_failed",
    "subscription.cancelled": "canceled",
    "subscription.completed": "canceled",
    "payment.failed": "payment_failed",
    "refund.processed": "refunded",
    "refund.created": "ignored",
}


def _ts(value) -> datetime | None:
    return datetime.fromtimestamp(int(value), tz=UTC) if value else None


def verify_hmac(secret: str, message: bytes, signature: str) -> bool:
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return bool(signature) and hmac.compare_digest(expected, signature)


class RazorpayBilling(BillingProvider):
    name = "razorpay"
    currency = "INR"

    @property
    def client(self):
        import razorpay

        if not settings.RAZORPAY_KEY_ID:
            raise BillingError("Razorpay is not configured")
        return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))

    def create_checkout(self, user, plan, interval, request) -> CheckoutResult:
        plan_id = plan.provider_price_id(self.name, interval)
        if not plan_id:
            raise BillingError(f"{plan.name} ({interval}) is not available for INR billing yet.")
        sub = self.client.subscription.create(
            {
                "plan_id": plan_id,
                "total_count": 10 if interval == "year" else 120,
                "quantity": 1,
                "customer_notify": 1,
                "notes": {"user_id": str(user.pk), "plan_slug": plan.slug, "interval": interval},
            }
        )
        return CheckoutResult(
            template="billing/razorpay_checkout.html",
            context={
                "key_id": settings.RAZORPAY_KEY_ID,
                "subscription_id": sub["id"],
                "plan": plan,
                "interval": interval,
                "amount": plan.price_for("INR", interval),
            },
        )

    def verify_payment_signature(self, payment_id: str, subscription_id: str, signature: str) -> bool:
        message = f"{payment_id}|{subscription_id}".encode()
        return verify_hmac(settings.RAZORPAY_KEY_SECRET, message, signature)

    def cancel(self, subscription, at_period_end=True) -> None:
        self.client.subscription.cancel(
            subscription.provider_subscription_id, {"cancel_at_cycle_end": 1 if at_period_end else 0}
        )

    def change_plan(self, subscription, plan, interval) -> None:
        plan_id = plan.provider_price_id(self.name, interval)
        if not plan_id:
            raise BillingError("That plan is not available for INR billing.")
        self.client.subscription.update(
            subscription.provider_subscription_id,
            {"plan_id": plan_id, "schedule_change_at": "now", "customer_notify": 1, "quantity": 1},
        )

    def verify_webhook(self, body, headers) -> VerifiedWebhook:
        signature = headers.get("X-Razorpay-Signature", "")
        if not settings.RAZORPAY_WEBHOOK_SECRET or not verify_hmac(settings.RAZORPAY_WEBHOOK_SECRET, body, signature):
            raise InvalidSignature("Invalid Razorpay signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise InvalidSignature("Malformed payload") from exc
        event_id = headers.get("X-Razorpay-Event-Id") or "rzp_" + hashlib.sha256(body).hexdigest()
        return VerifiedWebhook(event_id=event_id, type=payload.get("event", ""), payload=payload)

    def parse_event(self, event_type: str, payload: dict[str, Any]) -> list[BillingEvent]:
        kind = EVENT_KINDS.get(event_type, "ignored")
        body = payload.get("payload", {})
        sub = (body.get("subscription") or {}).get("entity") or {}
        payment = (body.get("payment") or {}).get("entity") or {}
        refund = (body.get("refund") or {}).get("entity") or {}
        notes = sub.get("notes") or {}
        if isinstance(notes, list):  # Razorpay sends [] for empty notes
            notes = {}
        if kind == "payment_failed" and event_type == "payment.failed" and not payment.get("subscription_id"):
            return [BillingEvent(kind="ignored", provider=self.name, raw_type=event_type)]
        event = BillingEvent(
            kind=kind,  # type: ignore[arg-type]
            provider=self.name,
            raw_type=event_type,
            subscription_id=sub.get("id") or payment.get("subscription_id") or "",
            customer_id=sub.get("customer_id") or payment.get("customer_id") or "",
            user_id=int(notes["user_id"]) if str(notes.get("user_id", "")).isdigit() else None,
            plan_slug=notes.get("plan_slug"),
            provider_price_id=sub.get("plan_id"),
            interval=notes.get("interval"),
            status=sub.get("status"),
            period_start=_ts(sub.get("current_start")),
            period_end=_ts(sub.get("current_end")),
            refunded_payment_id=refund.get("payment_id", "") or (payment.get("id", "") if kind == "refunded" else ""),
        )
        if kind == "renewed" and payment.get("id") and payment.get("amount"):
            event.invoice = InvoiceData(
                provider_invoice_id=payment["id"],
                amount_total=(Decimal(payment["amount"]) / 100).quantize(Decimal("0.01")),
                currency=(payment.get("currency") or "INR").upper(),
            )
        if kind == "canceled" and sub.get("ended_at"):
            event.period_end = _ts(sub.get("ended_at")) or event.period_end
        return [event]
