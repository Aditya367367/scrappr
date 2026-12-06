"""Apply provider-agnostic BillingEvents to local Subscription state.

Paid quotas reset here, when the provider confirms a renewal (new current_period_*), never by a
cron guess.
"""

from __future__ import annotations

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.audit import audit
from apps.accounts.models import AuditLog, User

from .models import Invoice, Plan, Subscription
from .quota import grace_deadline
from .services.base import BillingEvent

log = structlog.get_logger(__name__)


def _resolve_plan(ev: BillingEvent) -> Plan | None:
    if ev.provider_price_id:
        plan = Plan.objects.filter(
            Q(razorpay_plan_id=ev.provider_price_id)
            | Q(razorpay_plan_id_yearly=ev.provider_price_id)
            | Q(stripe_price_id=ev.provider_price_id)
            | Q(stripe_price_id_yearly=ev.provider_price_id)
        ).first()
        if plan:
            return plan
    if ev.plan_slug:
        return Plan.objects.filter(slug=ev.plan_slug).first()
    return None


def _resolve_interval(ev: BillingEvent, plan: Plan | None) -> str | None:
    if plan and ev.provider_price_id:
        if ev.provider_price_id in (plan.razorpay_plan_id_yearly, plan.stripe_price_id_yearly):
            return "year"
        if ev.provider_price_id in (plan.razorpay_plan_id, plan.stripe_price_id):
            return "month"
    return ev.interval if ev.interval in ("month", "year") else None


def _find_subscription(ev: BillingEvent) -> Subscription | None:
    qs = Subscription.objects.select_for_update()
    if ev.subscription_id:
        sub = qs.filter(provider=ev.provider, provider_subscription_id=ev.subscription_id).first()
        if sub:
            return sub
    if ev.refunded_payment_id:
        invoice = Invoice.objects.filter(provider=ev.provider, provider_invoice_id=ev.refunded_payment_id).first()
        if invoice:
            return qs.filter(user_id=invoice.user_id).first()
    if ev.customer_id:
        sub = qs.filter(provider=ev.provider, provider_customer_id=ev.customer_id).first()
        if sub:
            return sub
    if ev.user_id:
        return qs.filter(user_id=ev.user_id).first()
    return None


@transaction.atomic
def apply_event(ev: BillingEvent) -> Subscription | None:
    if ev.kind == "ignored":
        return None
    sub = _find_subscription(ev)
    now = timezone.now()

    if ev.kind in ("activated", "renewed", "updated"):
        plan = _resolve_plan(ev)
        if sub is None:
            user = User.objects.filter(pk=ev.user_id).first() if ev.user_id else None
            if user is None or plan is None:
                log.warning("billing_event_unmatched", kind=ev.kind, subscription_id=ev.subscription_id)
                return None
            sub = Subscription(user=user, plan=plan, provider=ev.provider)
        elif ev.subscription_id and sub.provider_subscription_id != ev.subscription_id and ev.kind == "updated":
            # An update for a superseded provider subscription must not clobber the new one.
            return sub
        if plan is not None:
            sub.plan = plan
        sub.provider = ev.provider
        if ev.subscription_id:
            sub.provider_subscription_id = ev.subscription_id
        if ev.customer_id:
            sub.provider_customer_id = ev.customer_id
        interval = _resolve_interval(ev, plan)
        if interval:
            sub.interval = interval
        if ev.cancel_at_period_end is not None:
            sub.cancel_at_period_end = ev.cancel_at_period_end
        if ev.kind in ("activated", "renewed"):
            sub.status = Subscription.Status.ACTIVE
            sub.grace_until = None
        elif ev.status in Subscription.Status.values:
            sub.status = ev.status
            if ev.status == Subscription.Status.ACTIVE:
                sub.grace_until = None
            elif ev.status == Subscription.Status.PAST_DUE and sub.grace_until is None:
                sub.grace_until = grace_deadline(now)
        # Only move the billing period forward (events can arrive out of order).
        if ev.period_end and (sub.current_period_end is None or ev.period_end >= sub.current_period_end):
            sub.current_period_start = ev.period_start or sub.current_period_start
            sub.current_period_end = ev.period_end
        sub.save()
        if ev.invoice:
            _record_invoice(sub, ev)

    elif sub is None:
        log.warning("billing_event_no_subscription", kind=ev.kind, subscription_id=ev.subscription_id)
        return None

    elif ev.kind == "payment_failed":
        if sub.status != Subscription.Status.CANCELED:
            sub.status = Subscription.Status.PAST_DUE
            sub.grace_until = sub.grace_until or grace_deadline(now)
            sub.save(update_fields=["status", "grace_until", "updated_at"])

    elif ev.kind == "canceled":
        sub.status = Subscription.Status.CANCELED
        sub.cancel_at_period_end = False
        sub.grace_until = None
        # If the provider says the subscription already ended (immediate cancel), access ends then;
        # otherwise paid-up access continues until current_period_end.
        if ev.period_end and (sub.current_period_end is None or ev.period_end < sub.current_period_end):
            sub.current_period_end = ev.period_end
        sub.save(update_fields=["status", "cancel_at_period_end", "grace_until", "current_period_end", "updated_at"])

    elif ev.kind == "refunded":
        sub.status = Subscription.Status.CANCELED
        sub.current_period_end = now  # refunded period: paid access ends immediately
        sub.grace_until = None
        sub.save(update_fields=["status", "current_period_end", "grace_until", "updated_at"])

    audit(
        sub.user,
        AuditLog.Action.SUBSCRIPTION_CHANGED,
        target=f"subscription:{sub.pk}",
        kind=ev.kind,
        provider=ev.provider,
        plan=sub.plan.slug,
        status=str(sub.status),
    )
    log.info("billing_event_applied", kind=ev.kind, user_id=sub.user_id, plan=sub.plan.slug, status=str(sub.status))
    return sub


def _record_invoice(sub: Subscription, ev: BillingEvent) -> None:
    from .invoices import compute_gst
    from .tasks import generate_invoice_pdf

    data = ev.invoice
    assert data is not None
    if Invoice.objects.filter(provider=ev.provider, provider_invoice_id=data.provider_invoice_id).exists():
        return
    user = sub.user
    tax = compute_gst(data.amount_total, user.gstin) if data.currency == "INR" else {}
    invoice = Invoice.objects.create(
        user=user,
        number=f"TMP-{ev.provider}-{data.provider_invoice_id}"[:40],
        provider=ev.provider,
        provider_invoice_id=data.provider_invoice_id,
        plan_name=sub.plan.name,
        currency=data.currency,
        amount_total=data.amount_total,
        hosted_url=data.hosted_url,
        billing_name=user.billing_name or user.get_full_name() or user.email,
        billing_address=user.billing_address,
        customer_gstin=user.gstin,
        period_start=ev.period_start,
        period_end=ev.period_end,
        **tax,
    )
    invoice.number = f"RCH-{invoice.issued_at:%Y%m}-{invoice.pk:06d}"
    invoice.save(update_fields=["number"])
    if data.currency == "INR":
        transaction.on_commit(lambda: generate_invoice_pdf.delay(invoice.pk))
