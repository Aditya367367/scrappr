from __future__ import annotations

from .base import BillingError, BillingEvent, BillingProvider, CheckoutResult, InvalidSignature  # noqa: F401
from .razorpay_billing import RazorpayBilling
from .stripe_billing import StripeBilling

PROVIDERS: dict[str, type[BillingProvider]] = {"razorpay": RazorpayBilling, "stripe": StripeBilling}


def get_billing_provider(name: str) -> BillingProvider:
    return PROVIDERS[name]()


def provider_for_user(user) -> BillingProvider:
    """India -> Razorpay (INR); everywhere else -> Stripe (USD)."""
    return RazorpayBilling() if user.is_indian else StripeBilling()


def provider_for_subscription(subscription) -> BillingProvider:
    return get_billing_provider(subscription.provider)
