from __future__ import annotations

import structlog
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from .models import Invoice, Plan, Subscription, WebhookEvent
from .quota import effective_subscription, get_quota
from .services import (
    BillingError,
    InvalidSignature,
    get_billing_provider,
    provider_for_subscription,
    provider_for_user,
)
from .services.razorpay_billing import RazorpayBilling
from .tasks import process_webhook_event

log = structlog.get_logger(__name__)


def _currency_for(request) -> str:
    user = request.user
    if user.is_authenticated:
        return "INR" if user.is_indian else "USD"
    country = (request.META.get("HTTP_CF_IPCOUNTRY") or "").upper()
    return "INR" if country == "IN" or request.GET.get("currency") == "INR" else "USD"


def _plans_context(request) -> dict:
    plans = Plan.objects.filter(is_public=True)
    current = None
    if request.user.is_authenticated:
        sub = effective_subscription(request.user)
        current = sub.plan.slug if sub else "free"
    return {"plans": plans, "currency": _currency_for(request), "current_plan": current}


def pricing(request):
    return render(request, "billing/pricing.html", _plans_context(request))


@login_required
def pricing_modal(request):
    ctx = _plans_context(request)
    ctx["message"] = request.GET.get("message") or "You've used all posts in your plan."
    return render(request, "billing/partials/upgrade_modal.html", ctx)


@login_required
@require_POST
@ratelimit(key="user", rate="20/h", block=True)
def checkout(request):
    plan = get_object_or_404(Plan, slug=request.POST.get("plan"), is_public=True, monthly_post_limit__isnull=False)
    interval = "year" if request.POST.get("interval") == "year" else "month"
    country = (request.POST.get("country") or "").strip().upper()
    if country and len(country) == 2 and country.isalpha() and not request.user.country:
        request.user.country = country
        request.user.save(update_fields=["country"])
    if not request.user.country:
        messages.info(request, "Select your country so we can bill you in the right currency.")
        return redirect(f"{reverse('billing:pricing')}?need_country=1")

    existing = Subscription.objects.filter(user=request.user).first()
    if existing and existing.is_live and existing.is_effective():
        if existing.plan_id == plan.pk and existing.interval == interval:
            messages.info(request, f"You are already on {plan.name}.")
            return redirect("billing:home")
        return change_plan(request, existing, plan, interval)

    provider = provider_for_user(request.user)
    try:
        result = provider.create_checkout(request.user, plan, interval, request)
    except BillingError as exc:
        messages.error(request, str(exc))
        return redirect("billing:pricing")
    except Exception:
        log.exception("checkout_failed", provider=provider.name)
        messages.error(request, "We couldn't start checkout. Please try again in a moment.")
        return redirect("billing:pricing")
    if result.redirect_url:
        return redirect(result.redirect_url)
    return render(request, result.template, {**result.context, "user_email": request.user.email})


def change_plan(request, sub: Subscription, plan: Plan, interval: str):
    try:
        provider_for_subscription(sub).change_plan(sub, plan, interval)
    except BillingError as exc:
        messages.error(request, str(exc))
    except Exception:
        log.exception("change_plan_failed", subscription_id=sub.pk)
        messages.error(request, "We couldn't change your plan. Please try again or contact support.")
    else:
        messages.success(
            request, f"Plan change to {plan.name} requested. It applies once the payment provider confirms."
        )
    return redirect("billing:home")


@login_required
@require_POST
def razorpay_callback(request):
    """Browser callback after Razorpay checkout. Activation itself happens via the webhook."""
    ok = RazorpayBilling().verify_payment_signature(
        request.POST.get("razorpay_payment_id", ""),
        request.POST.get("razorpay_subscription_id", ""),
        request.POST.get("razorpay_signature", ""),
    )
    if not ok:
        messages.error(request, "Payment verification failed. If you were charged, contact support.")
        return redirect("billing:pricing")
    messages.success(request, "Payment received. Your plan activates as soon as Razorpay confirms it.")
    return redirect(f"{reverse('billing:home')}?checkout=success")


@login_required
def billing_home(request):
    sub = Subscription.objects.select_related("plan").filter(user=request.user).first()
    context = {
        "subscription": sub,
        "effective": effective_subscription(request.user),
        "usage": get_quota(request.user),
        "invoices": Invoice.objects.filter(user=request.user)[:24],
        "plans": Plan.objects.filter(is_public=True, monthly_post_limit__isnull=False),
        "checkout_pending": request.GET.get("checkout") == "success",
        "currency": "INR" if request.user.is_indian else "USD",
    }
    return render(request, "billing/billing.html", context)


@login_required
def subscription_status(request):
    """HTMX poll after checkout until the webhook has activated the plan."""
    sub = effective_subscription(request.user)
    response = render(request, "billing/partials/subscription_status.html", {"effective": sub})
    if sub:
        response["HX-Refresh"] = "true"
    return response


@login_required
@require_POST
def cancel_subscription(request):
    sub = get_object_or_404(Subscription, user=request.user)
    if not sub.is_live:
        messages.info(request, "Your subscription is already cancelled.")
        return redirect("billing:home")
    try:
        provider_for_subscription(sub).cancel(sub, at_period_end=True)
    except Exception:
        log.exception("cancel_failed", subscription_id=sub.pk)
        messages.error(request, "We couldn't cancel right now. Please try again or contact support.")
        return redirect("billing:home")
    sub.cancel_at_period_end = True
    sub.save(update_fields=["cancel_at_period_end", "updated_at"])
    messages.success(request, "Your subscription will end at the close of the current billing period.")
    return redirect("billing:home")


@login_required
def customer_portal(request):
    sub = get_object_or_404(Subscription, user=request.user, provider=Subscription.Provider.STRIPE)
    url = provider_for_subscription(sub).portal_url(sub, request.build_absolute_uri(reverse("billing:home")))
    if not url:
        raise Http404
    return redirect(url)


@login_required
def invoice_download(request, pk: int):
    invoice = get_object_or_404(Invoice, pk=pk, user=request.user)
    if invoice.pdf:
        return FileResponse(invoice.pdf.open("rb"), as_attachment=True, filename=f"{invoice.number}.pdf")
    if invoice.hosted_url:
        return redirect(invoice.hosted_url)
    raise Http404("Invoice PDF is being generated. Try again shortly.")


# --------------------------------------------------------------------------- webhooks
def _handle_webhook(request, provider_name: str):
    provider = get_billing_provider(provider_name)
    try:
        verified = provider.verify_webhook(request.body, request.headers)
    except InvalidSignature:
        log.warning("webhook_invalid_signature", provider=provider_name)
        return HttpResponseBadRequest("invalid signature")
    event, created = WebhookEvent.objects.get_or_create(
        event_id=verified.event_id,
        defaults={"provider": provider_name, "type": verified.type, "payload": verified.payload},
    )
    if created:
        from django.db import transaction

        transaction.on_commit(lambda: process_webhook_event.delay(event.pk))
    else:
        log.info("webhook_duplicate", provider=provider_name, event_id=verified.event_id)
    return HttpResponse("ok")


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    return _handle_webhook(request, "razorpay")


@csrf_exempt
@require_POST
def stripe_webhook(request):
    return _handle_webhook(request, "stripe")
