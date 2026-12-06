from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone


def default_export_formats() -> list[str]:
    return ["csv", "json", "xlsx"]


class Plan(models.Model):
    class Queue(models.TextChoices):
        FREE = "scrape_free", "Free queue"
        PAID = "scrape_paid", "Paid queue"
        PRIORITY = "scrape_priority", "Priority queue"

    name = models.CharField(max_length=50)
    slug = models.SlugField(unique=True)
    description = models.CharField(max_length=255, blank=True)
    # null = the free plan, whose limit is lifetime and comes from settings.FREE_POST_LIMIT
    monthly_post_limit = models.PositiveIntegerField(null=True, blank=True)
    price_inr = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    price_usd = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    price_inr_yearly = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    price_usd_yearly = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    razorpay_plan_id = models.CharField(max_length=100, blank=True)
    razorpay_plan_id_yearly = models.CharField(max_length=100, blank=True)
    stripe_price_id = models.CharField(max_length=100, blank=True)
    stripe_price_id_yearly = models.CharField(max_length=100, blank=True)
    allows_api = models.BooleanField(default=False)
    allows_scheduling = models.BooleanField(default=False)
    max_concurrent_jobs = models.PositiveSmallIntegerField(default=1)
    export_formats = models.JSONField(default=default_export_formats)
    retention_days = models.PositiveIntegerField(default=30)
    queue = models.CharField(max_length=20, choices=Queue.choices, default=Queue.FREE)
    is_public = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "price_usd"]

    def __str__(self) -> str:
        return self.name

    @property
    def is_free(self) -> bool:
        return self.monthly_post_limit is None

    def price_for(self, currency: str, interval: str = "month") -> Decimal:
        if currency.upper() == "INR":
            return self.price_inr_yearly if interval == "year" else self.price_inr
        return self.price_usd_yearly if interval == "year" else self.price_usd

    def provider_price_id(self, provider: str, interval: str = "month") -> str:
        if provider == Subscription.Provider.RAZORPAY:
            return self.razorpay_plan_id_yearly if interval == "year" else self.razorpay_plan_id
        return self.stripe_price_id_yearly if interval == "year" else self.stripe_price_id


class Subscription(models.Model):
    class Provider(models.TextChoices):
        RAZORPAY = "razorpay", "Razorpay"
        STRIPE = "stripe", "Stripe"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        CANCELED = "canceled", "Canceled"

    class Interval(models.TextChoices):
        MONTH = "month", "Monthly"
        YEAR = "year", "Yearly"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="subscription")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    provider = models.CharField(max_length=20, choices=Provider.choices)
    provider_subscription_id = models.CharField(max_length=120, blank=True, db_index=True)
    provider_customer_id = models.CharField(max_length=120, blank=True)
    interval = models.CharField(max_length=10, choices=Interval.choices, default=Interval.MONTH)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    cancel_at_period_end = models.BooleanField(default=False)
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    grace_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.user} · {self.plan} ({self.status})"

    def is_effective(self, now: datetime | None = None) -> bool:
        """Whether the paid plan currently applies to the user."""
        now = now or timezone.now()
        if self.status == self.Status.ACTIVE:
            return self.current_period_end is None or self.current_period_end > now
        if self.status == self.Status.PAST_DUE:
            return self.grace_until is not None and self.grace_until > now
        # Canceled: paid-up access continues until the end of the period already paid for.
        return self.current_period_end is not None and self.current_period_end > now

    @property
    def is_live(self) -> bool:
        """The provider-side subscription still bills (so it must be cancelled there)."""
        return self.status in (self.Status.ACTIVE, self.Status.PAST_DUE)


class UsageLedger(models.Model):
    """Every quota deduction is a row. Usage = sum(count) in the current period.

    A row is written when a job reserves quota and adjusted to the number of posts actually
    scraped when the job finishes (``settled_at`` set).
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="usage_entries")
    job = models.OneToOneField(
        "scraping.ScrapeJob", null=True, blank=True, on_delete=models.SET_NULL, related_name="ledger_entry"
    )
    count = models.PositiveIntegerField()
    reserved = models.PositiveIntegerField(default=0)
    free_tier = models.BooleanField(default=False)
    settled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "free_tier", "created_at"])]

    def __str__(self) -> str:
        return f"{self.user} -{self.count}"


class WebhookEvent(models.Model):
    provider = models.CharField(max_length=20, choices=Subscription.Provider.choices)
    event_id = models.CharField(max_length=200, unique=True)
    type = models.CharField(max_length=100, db_index=True)
    payload = models.JSONField()
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-received_at"]

    def __str__(self) -> str:
        return f"{self.provider}:{self.type}:{self.event_id}"


class Invoice(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="invoices")
    number = models.CharField(max_length=40, unique=True)
    provider = models.CharField(max_length=20, choices=Subscription.Provider.choices)
    provider_invoice_id = models.CharField(max_length=120, blank=True, db_index=True)
    plan_name = models.CharField(max_length=50)
    currency = models.CharField(max_length=3)
    amount_total = models.DecimalField(max_digits=12, decimal_places=2)
    amount_taxable = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    cgst = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    sgst = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    igst = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    billing_name = models.CharField(max_length=200, blank=True)
    billing_address = models.TextField(blank=True)
    customer_gstin = models.CharField(max_length=15, blank=True)
    hosted_url = models.URLField(blank=True)
    pdf = models.FileField(upload_to="invoices/%Y/%m/", blank=True)
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    issued_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-issued_at"]

    def __str__(self) -> str:
        return self.number


class FreeTierClaim(models.Model):
    """One-way hash of a normalised email whose free tier was used by a now-deleted account."""

    email_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"claim {self.email_hash[:12]}…"

    @classmethod
    def record(cls, user) -> None:
        from apps.accounts.emails import email_fingerprint

        if UsageLedger.objects.filter(user=user, free_tier=True, count__gt=0).exists():
            cls.objects.get_or_create(email_hash=email_fingerprint(user.email))

    @classmethod
    def is_available_for(cls, user) -> bool:
        from apps.accounts.emails import email_fingerprint
        from apps.accounts.models import User

        fingerprint = email_fingerprint(user.email)
        if cls.objects.filter(email_hash=fingerprint).exists():
            return False
        # Another live account behind the same inbox (plus-tags, gmail dots) already has the free tier.
        return not (
            User.objects.exclude(pk=user.pk).filter(email_fingerprint=fingerprint, free_tier_eligible=True).exists()
        )
