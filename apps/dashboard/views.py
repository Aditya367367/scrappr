from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.models import Plan, Subscription
from apps.scraping.models import Platform, ScrapeJob


def landing(request):
    if request.user.is_authenticated and not request.GET.get("home"):
        return redirect("dashboard:home")
    return render(request, "landing.html", {"plans": Plan.objects.filter(is_public=True)})


@login_required
def home(request):
    jobs = ScrapeJob.objects.filter(user=request.user)[:15]
    has_active = any(j.is_active for j in jobs)
    return render(request, "dashboard/home.html", {"jobs": jobs, "has_active": has_active})


@login_required
def jobs_table(request):
    """HTMX partial refreshed while any job is running."""
    jobs = ScrapeJob.objects.filter(user=request.user)[:15]
    return render(
        request, "dashboard/partials/jobs_table.html", {"jobs": jobs, "has_active": any(j.is_active for j in jobs)}
    )


def compute_metrics(days: int = 30) -> dict:
    now = timezone.now()
    since = now - timedelta(days=days)
    jobs = ScrapeJob.objects.filter(created_at__gte=since)
    per_day = list(
        jobs.annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(
            total=Count("id"),
            ok=Count("id", filter=Q(status__in=[ScrapeJob.Status.COMPLETED, ScrapeJob.Status.PARTIAL])),
        )
        .order_by("day")
    )
    max_day = max((d["total"] for d in per_day), default=0)
    per_platform = []
    for value, label in Platform.choices:
        p = jobs.filter(platform=value).aggregate(
            total=Count("id"),
            finished=Count("id", filter=Q(status__in=ScrapeJob.TERMINAL_STATUSES)),
            ok=Count("id", filter=Q(status__in=[ScrapeJob.Status.COMPLETED, ScrapeJob.Status.PARTIAL])),
        )
        rate = round(p["ok"] * 100 / p["finished"], 1) if p["finished"] else None
        per_platform.append({"label": label, **p, "success_rate": rate})

    mrr = {"INR": Decimal("0"), "USD": Decimal("0")}
    active_subs = Subscription.objects.select_related("plan").filter(status=Subscription.Status.ACTIVE)
    for sub in active_subs:
        currency = "INR" if sub.provider == Subscription.Provider.RAZORPAY else "USD"
        price = sub.plan.price_for(currency, sub.interval)
        mrr[currency] += (price / 12) if sub.interval == Subscription.Interval.YEAR else price
    total_users = User.objects.count()
    paying_ever = Subscription.objects.values("user").distinct().count()
    paying_now = active_subs.count()
    return {
        "days": days,
        "per_day": per_day,
        "max_day": max_day,
        "per_platform": per_platform,
        "mrr_inr": mrr["INR"].quantize(Decimal("0.01")),
        "mrr_usd": mrr["USD"].quantize(Decimal("0.01")),
        "total_users": total_users,
        "new_users": User.objects.filter(date_joined__gte=since).count(),
        "paying_now": paying_now,
        "conversion": round(paying_ever * 100 / total_users, 2) if total_users else 0,
        "jobs_total": jobs.count(),
        "posts_total": sum(jobs.values_list("posts_scraped", flat=True)),
    }


def admin_metrics(request):
    days = int(request.GET.get("days", 30)) if str(request.GET.get("days", "30")).isdigit() else 30
    days = max(1, min(days, 365))
    context = {**admin.site.each_context(request), "title": "Metrics", "m": compute_metrics(days)}
    return render(request, "admin/metrics.html", context)
