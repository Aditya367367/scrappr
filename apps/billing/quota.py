"""Quota service. All post-quota decisions go through here.

Invariants
* ``reserve`` and ``release`` lock the user's row (SELECT ... FOR UPDATE), so concurrent job
  creations for the same user are serialised and can never over-allocate.
* Usage is the sum of ``UsageLedger.count``: free-tier rows over the account's lifetime, paid
  rows within the current billing window.
* Quota is charged per post actually scraped: a job reserves up front and ``settle`` shrinks
  the reservation to ``posts_scraped`` when it finishes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import Plan, Subscription, UsageLedger

FREE_PLAN_SLUG = "free"


class QuotaExceeded(Exception):
    def __init__(self, message: str = "You have used all posts included in your plan. Upgrade to continue."):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class QuotaStatus:
    plan: Plan
    limit: int
    used: int
    is_free: bool
    period_start: datetime | None
    period_end: datetime | None

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def percent_used(self) -> int:
        if self.limit <= 0:
            return 100
        return min(100, round(self.used * 100 / self.limit))

    @property
    def exhausted(self) -> bool:
        return self.remaining <= 0


def get_free_plan() -> Plan:
    plan = Plan.objects.filter(slug=FREE_PLAN_SLUG).first()
    if plan is None:  # before seed_plans has run
        plan = Plan(
            name="Free",
            slug=FREE_PLAN_SLUG,
            monthly_post_limit=None,
            max_concurrent_jobs=1,
            retention_days=30,
            export_formats=["csv", "json", "xlsx"],
        )
    return plan


def effective_subscription(user, now: datetime | None = None) -> Subscription | None:
    sub = Subscription.objects.select_related("plan").filter(user=user).first()
    if sub and sub.is_effective(now):
        return sub
    return None


def effective_plan(user) -> Plan:
    sub = effective_subscription(user)
    return sub.plan if sub else get_free_plan()


def _add_months(dt: datetime, months: int) -> datetime:
    month_index = dt.month - 1 + months
    year, month = dt.year + month_index // 12, month_index % 12 + 1
    # clamp the day (e.g. Jan 31 + 1 month -> Feb 28/29)
    for day in (dt.day, 30, 29, 28):
        try:
            return dt.replace(year=year, month=month, day=day)
        except ValueError:
            continue
    raise ValueError("unreachable")


def quota_window(sub: Subscription, now: datetime | None = None) -> tuple[datetime, datetime]:
    """The window the monthly limit applies to.

    Monthly subscriptions use the provider's billing period as confirmed by the webhook. Yearly
    subscriptions still get a *monthly* allowance: the month-long slice of the year containing now.
    """
    now = now or timezone.now()
    start = sub.current_period_start or sub.created_at
    end = sub.current_period_end or _add_months(start, 1)
    if sub.interval != Subscription.Interval.YEAR:
        return start, end
    months = 0
    slice_start = start
    while True:
        slice_end = _add_months(start, months + 1)
        if slice_end > now or slice_end >= end:
            return slice_start, min(slice_end, end)
        months += 1
        slice_start = slice_end


def _used(user, *, free: bool, window: tuple[datetime, datetime] | None) -> int:
    qs = UsageLedger.objects.filter(user=user, free_tier=free)
    if window is not None:
        qs = qs.filter(created_at__gte=window[0], created_at__lt=window[1])
    return qs.aggregate(total=Sum("count"))["total"] or 0


def get_quota(user, now: datetime | None = None) -> QuotaStatus:
    sub = effective_subscription(user, now)
    if sub is None:
        limit = settings.FREE_POST_LIMIT if user.free_tier_eligible else 0
        return QuotaStatus(get_free_plan(), limit, _used(user, free=True, window=None), True, None, None)
    window = quota_window(sub, now)
    return QuotaStatus(
        sub.plan, sub.plan.monthly_post_limit or 0, _used(user, free=False, window=window), False, *window
    )


def _lock_user(user):
    from apps.accounts.models import User

    return User.objects.select_for_update().get(pk=user.pk)


def reserve(user, requested: int, *, job=None) -> int:
    """Reserve up to ``requested`` posts. Returns the number granted (may be capped).

    Raises ``QuotaExceeded`` when nothing is left. Must be called inside the transaction that
    creates the job so the reservation and the job commit (or roll back) together.
    """
    if requested <= 0:
        raise ValueError("requested must be positive")
    with transaction.atomic():
        locked = _lock_user(user)
        status = get_quota(locked)
        if status.remaining <= 0:
            raise QuotaExceeded()
        granted = min(requested, status.remaining)
        UsageLedger.objects.create(user=locked, job=job, count=granted, reserved=granted, free_tier=status.is_free)
        return granted


def release(user, job, unused: int) -> None:
    """Give back ``unused`` posts of the job's reservation and mark it settled."""
    with transaction.atomic():
        _lock_user(user)
        entry = UsageLedger.objects.select_for_update().filter(job=job).first()
        if entry is None or entry.settled_at is not None:
            return
        entry.count = max(0, entry.count - max(0, unused))
        entry.settled_at = timezone.now()
        entry.save(update_fields=["count", "settled_at"])


def settle(job) -> None:
    """Adjust a finished job's reservation to the posts actually scraped."""
    entry = UsageLedger.objects.filter(job=job).only("reserved").first()
    if entry is None:
        return
    release(job.user, job, unused=entry.reserved - job.posts_scraped)


def grace_deadline(now: datetime | None = None) -> datetime:
    return (now or timezone.now()) + timedelta(days=settings.PAYMENT_GRACE_DAYS)
