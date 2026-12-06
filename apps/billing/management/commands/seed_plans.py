import os
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.core.management.base import BaseCommand

from apps.billing.models import Plan

ALL_FORMATS = ["csv", "json", "xlsx"]

PLANS = [
    {
        "slug": "free",
        "name": "Free",
        "sort_order": 0,
        "description": "Try Rachayitha with 10 posts, no card required.",
        "monthly_post_limit": None,
        "price_inr": 0,
        "price_usd": 0,
        "price_inr_yearly": 0,
        "price_usd_yearly": 0,
        "allows_api": False,
        "allows_scheduling": False,
        "max_concurrent_jobs": 1,
        "export_formats": ["csv", "json"],
        "retention_days": 30,
        "queue": "scrape_free",
    },
    {
        "slug": "starter",
        "name": "Starter",
        "sort_order": 1,
        "description": "For individuals tracking a handful of accounts.",
        "monthly_post_limit": 1000,
        "price_inr": 799,
        "price_usd": 12,
        "price_inr_yearly": 7990,
        "price_usd_yearly": 120,
        "allows_api": False,
        "allows_scheduling": False,
        "max_concurrent_jobs": 2,
        "export_formats": ALL_FORMATS,
        "retention_days": 90,
        "queue": "scrape_paid",
    },
    {
        "slug": "pro",
        "name": "Pro",
        "sort_order": 2,
        "description": "API access and scheduled scrapes for growing teams.",
        "monthly_post_limit": 10000,
        "price_inr": 2499,
        "price_usd": 39,
        "price_inr_yearly": 24990,
        "price_usd_yearly": 390,
        "allows_api": True,
        "allows_scheduling": True,
        "max_concurrent_jobs": 5,
        "export_formats": ALL_FORMATS,
        "retention_days": 90,
        "queue": "scrape_paid",
    },
    {
        "slug": "business",
        "name": "Business",
        "sort_order": 3,
        "description": "High volume with priority workers.",
        "monthly_post_limit": 50000,
        "price_inr": 7999,
        "price_usd": 129,
        "price_inr_yearly": 79990,
        "price_usd_yearly": 1290,
        "allows_api": True,
        "allows_scheduling": True,
        "max_concurrent_jobs": 10,
        "export_formats": ALL_FORMATS,
        "retention_days": 90,
        "queue": "scrape_priority",
    },
]


class Command(BaseCommand):
    help = "Create or update the four plans and an admin user (ADMIN_EMAIL / ADMIN_PASSWORD env vars)."

    def handle(self, *args, **options):
        for spec in PLANS:
            slug = spec["slug"]
            defaults = {k: (Decimal(str(v)) if k.startswith("price") else v) for k, v in spec.items() if k != "slug"}
            # Provider IDs come from env so they can differ between test and live mode.
            for field, env_name in (
                ("razorpay_plan_id", f"RAZORPAY_PLAN_{slug.upper()}_MONTHLY"),
                ("razorpay_plan_id_yearly", f"RAZORPAY_PLAN_{slug.upper()}_YEARLY"),
                ("stripe_price_id", f"STRIPE_PRICE_{slug.upper()}_MONTHLY"),
                ("stripe_price_id_yearly", f"STRIPE_PRICE_{slug.upper()}_YEARLY"),
            ):
                if os.environ.get(env_name):
                    defaults[field] = os.environ[env_name]
            plan, created = Plan.objects.update_or_create(slug=slug, defaults=defaults)
            self.stdout.write(f"{'Created' if created else 'Updated'} plan {plan.name}")

        site_domain = os.environ.get("SITE_DOMAIN")
        if site_domain:
            Site.objects.update_or_create(pk=1, defaults={"domain": site_domain, "name": "Rachayitha"})

        email = os.environ.get("ADMIN_EMAIL")
        password = os.environ.get("ADMIN_PASSWORD")
        if email and password:
            User = get_user_model()
            user, created = User.objects.get_or_create(
                email=email.lower(),
                defaults={"is_staff": True, "is_superuser": True, "is_email_verified": True},
            )
            if created:
                user.set_password(password)
                user.save()
                from allauth.account.models import EmailAddress

                EmailAddress.objects.get_or_create(
                    user=user, email=user.email, defaults={"verified": True, "primary": True}
                )
                self.stdout.write(f"Created admin user {email}")
            else:
                self.stdout.write(f"Admin user {email} already exists")
        else:
            self.stdout.write("Set ADMIN_EMAIL and ADMIN_PASSWORD to create an admin user.")
