from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.urls import reverse

from .base import (
    BillingError,
    BillingEvent,
    BillingProvider,
    CheckoutResult,
    EventKind,
    InvalidSignature,
    InvoiceData,
    VerifiedWebhook,
)

STATUS_MAP = {
    "active": "active",
    "trialing": "active",
    "past_due": "past_due",
    "unpaid": "past_due",
    "canceled": "canceled",
    "incomplete_expired": "canceled",
}


def _ts(value) -> datetime | None:
    return datetime.fromtimestamp(int(value), tz=UTC) if value else None


def _get(data: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


class StripeBilling(BillingProvider):
    name = "stripe"
    currency = "USD"

    @property
    def stripe(self):
        import stripe

        if not settings.STRIPE_SECRET_KEY:
            raise BillingError("Stripe is not configured")
        stripe.api_key = settings.STRIPE_SECRET_KEY
        return stripe

    def create_checkout(self, user, plan, interval, request) -> CheckoutResult:
        price = plan.provider_price_id(self.name, interval)
        if not price:
            raise BillingError(f"{plan.name} ({interval}) is not available for USD billing yet.")
        meta = {"user_id": str(user.pk), "plan_slug": plan.slug, "interval": interval}
        params: dict[str, Any] = {
            "mode": "subscription",
            "line_items": [{"price": price, "quantity": 1}],
            "client_reference_id": str(user.pk),
            "metadata": meta,
            "subscription_data": {"metadata": meta},
            "allow_promotion_codes": True,
            "automatic_tax": {"enabled": False},
            "success_url": request.build_absolute_uri(reverse("billing:home")) + "?checkout=success",
            "cancel_url": request.build_absolute_uri(reverse("billing:pricing")) + "?checkout=cancel",
        }
        existing = getattr(user, "subscription", None) if hasattr(user, "subscription") else None
        if existing and existing.provider == self.name and existing.provider_customer_id:
            params["customer"] = existing.provider_customer_id
        else:
            params["customer_email"] = user.email
        session = self.stripe.checkout.Session.create(**params)
        return CheckoutResult(redirect_url=session.url)

    def cancel(self, subscription, at_period_end=True) -> None:
        if at_period_end:
            self.stripe.Subscription.modify(subscription.provider_subscription_id, cancel_at_period_end=True)
        else:
            self.stripe.Subscription.cancel(subscription.provider_subscription_id)

    def change_plan(self, subscription, plan, interval) -> None:
        price = plan.provider_price_id(self.name, interval)
        if not price:
            raise BillingError("That plan is not available for USD billing.")
        current = self.stripe.Subscription.retrieve(subscription.provider_subscription_id)
        item_id = current["items"]["data"][0]["id"]
        self.stripe.Subscription.modify(
            subscription.provider_subscription_id,
            items=[{"id": item_id, "price": price}],
            proration_behavior="create_prorations",
            cancel_at_period_end=False,
            metadata={"user_id": str(subscription.user_id), "plan_slug": plan.slug, "interval": interval},
        )

    def portal_url(self, subscription, return_url) -> str | None:
        if not subscription.provider_customer_id:
            return None
        session = self.stripe.billing_portal.Session.create(
            customer=subscription.provider_customer_id, return_url=return_url
        )
        return session.url

    def verify_webhook(self, body, headers) -> VerifiedWebhook:
        import stripe

        signature = headers.get("Stripe-Signature", "")
        try:
            stripe.Webhook.construct_event(body, signature, settings.STRIPE_WEBHOOK_SECRET)
        except (ValueError, stripe.SignatureVerificationError) as exc:
            raise InvalidSignature(str(exc)) from exc
        payload = json.loads(body)
        return VerifiedWebhook(event_id=payload["id"], type=payload.get("type", ""), payload=payload)

    # ------------------------------------------------------------------ parsing
    def parse_event(self, event_type: str, payload: dict[str, Any]) -> list[BillingEvent]:
        obj = _get(payload, "data", "object") or {}
        handler = {
            "checkout.session.completed": self._checkout_completed,
            "invoice.paid": self._invoice_paid,
            "invoice.payment_failed": self._invoice_failed,
            "customer.subscription.updated": self._subscription_updated,
            "customer.subscription.deleted": self._subscription_deleted,
            "charge.refunded": self._charge_refunded,
        }.get(event_type)
        if handler is None:
            return [BillingEvent(kind="ignored", provider=self.name, raw_type=event_type)]
        event = handler(obj)
        event.raw_type = event_type
        return [event]

    @staticmethod
    def _meta_user(meta: dict | None) -> tuple[int | None, str | None, str | None]:
        meta = meta or {}
        uid = meta.get("user_id")
        return (int(str(uid)) if str(uid or "").isdigit() else None, meta.get("plan_slug"), meta.get("interval"))

    def _checkout_completed(self, obj) -> BillingEvent:
        if obj.get("mode") != "subscription":
            return BillingEvent(kind="ignored", provider=self.name)
        user_id, plan_slug, interval = self._meta_user(obj.get("metadata"))
        if user_id is None and str(obj.get("client_reference_id") or "").isdigit():
            user_id = int(obj["client_reference_id"])
        return BillingEvent(
            kind="activated",
            provider=self.name,
            subscription_id=obj.get("subscription") or "",
            customer_id=obj.get("customer") or "",
            user_id=user_id,
            plan_slug=plan_slug,
            interval=interval,
            status="active",
        )

    def _invoice_subscription(self, obj) -> tuple[str, dict]:
        sub_id = obj.get("subscription") or _get(obj, "parent", "subscription_details", "subscription") or ""
        meta = (
            _get(obj, "subscription_details", "metadata")
            or _get(obj, "parent", "subscription_details", "metadata")
            or {}
        )
        if not meta:
            lines = _get(obj, "lines", "data") or []
            meta = (lines[0].get("metadata") if lines else None) or {}
        return sub_id, meta

    def _invoice_paid(self, obj) -> BillingEvent:
        sub_id, meta = self._invoice_subscription(obj)
        if not sub_id:
            return BillingEvent(kind="ignored", provider=self.name)
        user_id, plan_slug, interval = self._meta_user(meta)
        lines = _get(obj, "lines", "data") or []
        period = lines[0].get("period", {}) if lines else {}
        price_id = (
            _get(lines[0], "price", "id") or _get(lines[0], "pricing", "price_details", "price") if lines else None
        )
        return BillingEvent(
            kind="renewed",
            provider=self.name,
            subscription_id=sub_id,
            customer_id=obj.get("customer") or "",
            user_id=user_id,
            plan_slug=plan_slug,
            interval=interval,
            provider_price_id=price_id,
            status="active",
            period_start=_ts(period.get("start")),
            period_end=_ts(period.get("end")),
            invoice=(
                InvoiceData(
                    provider_invoice_id=obj.get("id", ""),
                    amount_total=(Decimal(obj.get("amount_paid") or 0) / 100).quantize(Decimal("0.01")),
                    currency=(obj.get("currency") or "usd").upper(),
                    hosted_url=obj.get("hosted_invoice_url") or "",
                )
                if obj.get("amount_paid")
                else None
            ),
        )

    def _invoice_failed(self, obj) -> BillingEvent:
        sub_id, meta = self._invoice_subscription(obj)
        user_id, _, _ = self._meta_user(meta)
        kind: EventKind = "payment_failed" if sub_id else "ignored"
        return BillingEvent(
            kind=kind,
            provider=self.name,
            subscription_id=sub_id,
            customer_id=obj.get("customer") or "",
            user_id=user_id,
        )

    def _subscription_updated(self, obj) -> BillingEvent:
        user_id, plan_slug, interval = self._meta_user(obj.get("metadata"))
        items = _get(obj, "items", "data") or []
        item = items[0] if items else {}
        price = item.get("price") or {}
        start = obj.get("current_period_start") or item.get("current_period_start")
        end = obj.get("current_period_end") or item.get("current_period_end")
        recurring = price.get("recurring") or {}
        return BillingEvent(
            kind="updated",
            provider=self.name,
            subscription_id=obj.get("id", ""),
            customer_id=obj.get("customer") or "",
            user_id=user_id,
            plan_slug=plan_slug,
            interval=recurring.get("interval") or interval,
            provider_price_id=price.get("id"),
            status=STATUS_MAP.get(obj.get("status", ""), None),
            cancel_at_period_end=bool(obj.get("cancel_at_period_end")),
            period_start=_ts(start),
            period_end=_ts(end),
        )

    def _subscription_deleted(self, obj) -> BillingEvent:
        user_id, _, _ = self._meta_user(obj.get("metadata"))
        return BillingEvent(
            kind="canceled",
            provider=self.name,
            subscription_id=obj.get("id", ""),
            customer_id=obj.get("customer") or "",
            user_id=user_id,
            status="canceled",
            period_end=_ts(obj.get("ended_at") or obj.get("canceled_at")),
        )

    def _charge_refunded(self, obj) -> BillingEvent:
        if not obj.get("refunded"):  # partial refunds keep the subscription
            return BillingEvent(kind="ignored", provider=self.name)
        return BillingEvent(
            kind="refunded",
            provider=self.name,
            customer_id=obj.get("customer") or "",
            refunded_payment_id=obj.get("invoice") or "",
        )
