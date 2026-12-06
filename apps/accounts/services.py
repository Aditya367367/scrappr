import structlog
from django.db import transaction

from .audit import audit
from .models import AuditLog, User

log = structlog.get_logger(__name__)


def delete_account(user: User) -> None:
    """Hard-delete a user and everything they own.

    Provider subscriptions are cancelled first (best effort), the free-tier claim is kept as an
    anonymous hash so the free tier cannot be farmed by deleting and re-registering, then the user
    row is deleted; jobs, posts, ledger rows, API keys and schedules cascade.
    """
    from apps.billing.models import FreeTierClaim, Subscription
    from apps.billing.services import provider_for_subscription
    from apps.scraping.models import ScheduledScrape

    sub = Subscription.objects.filter(user=user).first()
    if sub and sub.is_live and sub.provider_subscription_id:
        try:
            provider_for_subscription(sub).cancel(sub, at_period_end=False)
        except Exception:  # noqa: BLE001 - never block deletion on a provider outage
            log.exception("subscription_cancel_failed_on_delete", user_id=user.pk)

    user_id = user.pk
    with transaction.atomic():
        FreeTierClaim.record(user)
        for schedule in ScheduledScrape.objects.filter(user=user):
            schedule.delete()  # also removes the django-celery-beat PeriodicTask
        user.delete()
        audit(None, AuditLog.Action.ACCOUNT_DELETED, target=f"user:{user_id}", user_id=user_id)
    log.info("account_deleted", user_id=user_id)
