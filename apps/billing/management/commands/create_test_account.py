import os
from datetime import timedelta
from decimal import Decimal

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.billing.models import Plan, Subscription

UNLIMITED_LIMIT = 100_000_000


class Command(BaseCommand):
    help = "Create or update a test account with virtually unlimited credits and all paid features enabled."

    def add_arguments(self, parser):
        parser.add_argument("--email", default=os.environ.get("TEST_USER_EMAIL", "test@rachayitha.local"))
        parser.add_argument("--password", default=os.environ.get("TEST_USER_PASSWORD", "Test@123456"))

    def handle(self, *args, **options):
        email = options["email"].strip().lower()
        password = options["password"]

        plan, _ = Plan.objects.update_or_create(
            slug="unlimited-test",
            defaults={
                "name": "Unlimited Test",
                "description": "Internal unlimited plan for testing all features.",
                "monthly_post_limit": UNLIMITED_LIMIT,
                "price_inr": Decimal("0"),
                "price_usd": Decimal("0"),
                "price_inr_yearly": Decimal("0"),
                "price_usd_yearly": Decimal("0"),
                "allows_api": True,
                "allows_scheduling": True,
                "max_concurrent_jobs": 20,
                "export_formats": ["csv", "json", "xlsx"],
                "retention_days": 365,
                "queue": Plan.Queue.PRIORITY,
                "is_public": False,
                "sort_order": 99,
            },
        )

        User = get_user_model()
        now = timezone.now()
        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                "first_name": "Test",
                "last_name": "Account",
                "is_staff": True,
                "is_superuser": True,
                "is_email_verified": True,
                "accepted_aup_at": now,
                "country": "IN",
            },
        )
        user.is_staff = True
        user.is_superuser = True
        user.is_email_verified = True
        if not user.accepted_aup_at:
            user.accepted_aup_at = now
        user.set_password(password)
        user.save()

        EmailAddress.objects.update_or_create(
            user=user,
            email=email,
            defaults={"verified": True, "primary": True},
        )

        Subscription.objects.update_or_create(
            user=user,
            defaults={
                "plan": plan,
                "provider": Subscription.Provider.STRIPE,
                "provider_subscription_id": "sub_test_unlimited",
                "provider_customer_id": "cus_test_unlimited",
                "interval": Subscription.Interval.YEAR,
                "status": Subscription.Status.ACTIVE,
                "cancel_at_period_end": False,
                "current_period_start": now - timedelta(days=1),
                "current_period_end": now + timedelta(days=3650),
                "grace_until": None,
            },
        )

        action = "Created" if created else "Updated"
        self.stdout.write(
            self.style.SUCCESS(
                f"{action} unlimited test user {email} "
                f"(plan={plan.name}, limit={UNLIMITED_LIMIT:,}, API+Schedules+Admin enabled)"
            )
        )
