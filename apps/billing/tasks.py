from __future__ import annotations

import structlog
from celery import shared_task
from django.db import transaction
from django.utils import timezone

from .models import Invoice, Subscription, WebhookEvent
from .services import get_billing_provider

log = structlog.get_logger(__name__)


@shared_task(bind=True, max_retries=5, default_retry_delay=30, acks_late=True)
def process_webhook_event(self, event_pk: int) -> str:
    from .events import apply_event

    try:
        with transaction.atomic():
            event = WebhookEvent.objects.select_for_update().get(pk=event_pk)
            if event.processed_at:
                return "already_processed"
            provider = get_billing_provider(event.provider)
            for billing_event in provider.parse_event(event.type, event.payload):
                apply_event(billing_event)
            event.processed_at = timezone.now()
            event.error = ""
            event.save(update_fields=["processed_at", "error"])
    except Exception as exc:
        WebhookEvent.objects.filter(pk=event_pk).update(error=str(exc)[:2000])
        log.exception("webhook_processing_failed", event_pk=event_pk)
        raise self.retry(exc=exc) from exc
    return "processed"


@shared_task
def expire_grace_periods() -> int:
    """Downgrade past-due subscriptions to Free once the grace period is over."""
    now = timezone.now()
    expired = Subscription.objects.filter(status=Subscription.Status.PAST_DUE, grace_until__lt=now)
    count = 0
    for sub in expired:
        sub.status = Subscription.Status.CANCELED
        if sub.current_period_end is None or sub.current_period_end > now:
            sub.current_period_end = now
        sub.save(update_fields=["status", "current_period_end", "updated_at"])
        try:
            from .services import provider_for_subscription

            provider_for_subscription(sub).cancel(sub, at_period_end=False)
        except Exception:  # noqa: BLE001 - local downgrade stands even if the provider call fails
            log.exception("grace_cancel_provider_failed", subscription_id=sub.pk)
        count += 1
    if count:
        log.info("grace_periods_expired", count=count)
    return count


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def generate_invoice_pdf(invoice_pk: int) -> None:
    from .invoices import attach_pdf

    invoice = Invoice.objects.get(pk=invoice_pk)
    if not invoice.pdf:
        attach_pdf(invoice)
