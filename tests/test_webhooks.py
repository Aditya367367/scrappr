import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Invoice, Subscription, UsageLedger, WebhookEvent
from apps.billing.quota import effective_plan, get_quota
from apps.billing.tasks import expire_grace_periods

from .factories import SubscriptionFactory, UserFactory

RZP_URL = "/billing/webhooks/razorpay/"
STRIPE_URL = "/billing/webhooks/stripe/"


def rzp_sign(body: bytes, secret="rzp_webhook_secret") -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def stripe_sign(body: bytes, secret="whsec_test_secret", ts=None) -> str:
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def rzp_event(event, user, sub_id="sub_RZP1", start=None, end=None, payment=None, plan_id="plan_pro_m"):
    start = start or int(time.time())
    end = end or start + 30 * 86400
    payload = {
        "entity": "event",
        "event": event,
        "payload": {
            "subscription": {
                "entity": {
                    "id": sub_id,
                    "plan_id": plan_id,
                    "customer_id": "cust_1",
                    "status": "active",
                    "current_start": start,
                    "current_end": end,
                    "notes": {"user_id": str(user.pk), "plan_slug": "pro", "interval": "month"},
                }
            },
        },
    }
    if payment:
        payload["payload"]["payment"] = {"entity": payment}
    return json.dumps(payload).encode()


def post_rzp(client, body, event_id="evt_1", signature=None):
    return client.post(
        RZP_URL,
        data=body,
        content_type="application/json",
        HTTP_X_RAZORPAY_SIGNATURE=signature or rzp_sign(body),
        HTTP_X_RAZORPAY_EVENT_ID=event_id,
    )


def post_stripe(client, payload, signature=None):
    body = json.dumps(payload).encode()
    return client.post(
        STRIPE_URL, data=body, content_type="application/json", HTTP_STRIPE_SIGNATURE=signature or stripe_sign(body)
    )


@pytest.fixture
def indian_user(db):
    return UserFactory(country="IN", gstin="29ABCDE1234F1Z5", billing_name="Acme Pvt Ltd")


class TestSignatures:
    def test_razorpay_invalid_signature_rejected(self, client, indian_user):
        body = rzp_event("subscription.activated", indian_user)
        resp = post_rzp(client, body, signature="deadbeef")
        assert resp.status_code == 400
        assert not WebhookEvent.objects.exists()

    def test_razorpay_tampered_body_rejected(self, client, indian_user):
        body = rzp_event("subscription.activated", indian_user)
        resp = post_rzp(client, body.replace(b"pro", b"biz"), signature=rzp_sign(body))
        assert resp.status_code == 400

    def test_stripe_invalid_signature_rejected(self, client):
        resp = post_stripe(
            client, {"id": "evt_x", "type": "invoice.paid", "data": {"object": {}}}, signature="t=1,v1=bad"
        )
        assert resp.status_code == 400
        assert not WebhookEvent.objects.exists()

    def test_stripe_wrong_secret_rejected(self, client):
        payload = {"id": "evt_x", "type": "invoice.paid", "data": {"object": {}}}
        body = json.dumps(payload).encode()
        resp = client.post(
            STRIPE_URL,
            data=body,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=stripe_sign(body, secret="whsec_other"),
        )
        assert resp.status_code == 400

    def test_webhooks_are_csrf_exempt_and_post_only(self, client):
        assert client.get(RZP_URL).status_code == 405
        assert client.get(STRIPE_URL).status_code == 405


class TestRazorpayLifecycle:
    def test_activation_creates_subscription(self, client, indian_user, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            resp = post_rzp(client, rzp_event("subscription.activated", indian_user))
        assert resp.status_code == 200
        sub = Subscription.objects.get(user=indian_user)
        assert sub.plan.slug == "pro" and sub.provider == "razorpay" and sub.status == "active"
        assert WebhookEvent.objects.get().processed_at is not None
        assert effective_plan(indian_user).slug == "pro"

    def test_duplicate_event_is_idempotent(self, client, indian_user, django_capture_on_commit_callbacks):
        payment = {"id": "pay_1", "amount": 249900, "currency": "INR"}
        body = rzp_event("subscription.charged", indian_user, payment=payment)
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            assert post_rzp(client, body, event_id="evt_dup").status_code == 200
            assert post_rzp(client, body, event_id="evt_dup").status_code == 200
        assert WebhookEvent.objects.count() == 1
        assert Invoice.objects.count() == 1
        # second delivery queued nothing
        assert len([c for c in callbacks if "process_webhook_event" in repr(c)]) <= 1

    def test_charged_creates_gst_invoice(self, client, indian_user, django_capture_on_commit_callbacks):
        payment = {"id": "pay_9", "amount": 249900, "currency": "INR"}
        with mock.patch("apps.billing.invoices.render_invoice_pdf", return_value=b"%PDF-1.4 test"):
            with django_capture_on_commit_callbacks(execute=True):
                post_rzp(client, rzp_event("subscription.charged", indian_user, payment=payment), event_id="e9")
        invoice = Invoice.objects.get()
        assert invoice.amount_total == Decimal("2499.00")
        assert invoice.amount_taxable == Decimal("2117.80")
        assert invoice.cgst + invoice.sgst == Decimal("381.20") and invoice.igst == 0  # same state (29)
        assert invoice.customer_gstin == "29ABCDE1234F1Z5"
        assert invoice.number.startswith("RCH-") and invoice.pdf

    def test_renewal_moves_period_and_resets_quota(self, client, indian_user, django_capture_on_commit_callbacks):
        now = int(time.time())
        with django_capture_on_commit_callbacks(execute=True):
            post_rzp(
                client,
                rzp_event("subscription.activated", indian_user, start=now - 31 * 86400, end=now - 86400),
                event_id="a1",
            )
        sub = Subscription.objects.get(user=indian_user)
        UsageLedger.objects.create(
            user=indian_user,
            count=10000,
            reserved=10000,
            free_tier=False,
            created_at=timezone.now() - timedelta(days=5),
        )
        # period ended a day ago: not effective until renewal confirmed
        assert effective_plan(indian_user).slug == "free"
        with django_capture_on_commit_callbacks(execute=True):
            post_rzp(
                client,
                rzp_event(
                    "subscription.charged",
                    indian_user,
                    start=now - 60,
                    end=now + 30 * 86400,
                    payment={"id": "pay_2", "amount": 249900, "currency": "INR"},
                ),
                event_id="r1",
            )
        sub.refresh_from_db()
        assert sub.current_period_end > timezone.now()
        status = get_quota(indian_user)
        assert status.plan.slug == "pro" and status.used == 0

    def test_payment_failure_grace_then_downgrade(self, client, indian_user, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            post_rzp(client, rzp_event("subscription.activated", indian_user), event_id="a")
            post_rzp(client, rzp_event("subscription.pending", indian_user), event_id="p")
        sub = Subscription.objects.get(user=indian_user)
        assert sub.status == "past_due"
        assert timedelta(days=2, hours=23) < sub.grace_until - timezone.now() <= timedelta(days=3)
        assert effective_plan(indian_user).slug == "pro"  # still inside grace

        Subscription.objects.filter(pk=sub.pk).update(grace_until=timezone.now() - timedelta(minutes=1))
        with mock.patch("apps.billing.services.razorpay_billing.RazorpayBilling.cancel") as cancel:
            assert expire_grace_periods() == 1
        cancel.assert_called_once()
        sub.refresh_from_db()
        assert sub.status == "canceled" and effective_plan(indian_user).slug == "free"

    def test_cancel_keeps_access_until_period_end(self, client, indian_user, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            post_rzp(client, rzp_event("subscription.activated", indian_user), event_id="a")
            post_rzp(client, rzp_event("subscription.cancelled", indian_user), event_id="c")
        sub = Subscription.objects.get(user=indian_user)
        assert sub.status == "canceled"
        assert effective_plan(indian_user).slug == "pro"  # paid period not over yet

    def test_refund_downgrades_immediately(self, client, indian_user, django_capture_on_commit_callbacks):
        with mock.patch("apps.billing.invoices.render_invoice_pdf", return_value=b"%PDF"):
            with django_capture_on_commit_callbacks(execute=True):
                post_rzp(
                    client,
                    rzp_event(
                        "subscription.charged",
                        indian_user,
                        payment={"id": "pay_r", "amount": 249900, "currency": "INR"},
                    ),
                    event_id="c",
                )
                refund = json.dumps(
                    {
                        "event": "refund.processed",
                        "payload": {"refund": {"entity": {"id": "rfnd_1", "payment_id": "pay_r", "amount": 249900}}},
                    }
                ).encode()
                post_rzp(client, refund, event_id="rf")
        assert effective_plan(indian_user).slug == "free"


class TestStripeLifecycle:
    def _invoice_paid(self, user, sub_id="sub_S1", start=None, end=None, event_id="evt_inv"):
        start = start or int(time.time())
        return {
            "id": event_id,
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_1",
                    "customer": "cus_9",
                    "amount_paid": 3900,
                    "currency": "usd",
                    "hosted_invoice_url": "https://invoice.stripe.com/i/x",
                    "parent": {
                        "subscription_details": {
                            "subscription": sub_id,
                            "metadata": {"user_id": str(user.pk), "plan_slug": "pro", "interval": "month"},
                        }
                    },
                    "lines": {
                        "data": [
                            {
                                "period": {"start": start, "end": start + 30 * 86400},
                                "pricing": {"price_details": {"price": "price_pro_m"}},
                            }
                        ]
                    },
                }
            },
        }

    def test_checkout_then_invoice_paid(self, client, user, django_capture_on_commit_callbacks):
        checkout = {
            "id": "evt_cs",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "mode": "subscription",
                    "subscription": "sub_S1",
                    "customer": "cus_9",
                    "client_reference_id": str(user.pk),
                    "metadata": {"user_id": str(user.pk), "plan_slug": "pro", "interval": "month"},
                }
            },
        }
        with django_capture_on_commit_callbacks(execute=True):
            assert post_stripe(client, checkout).status_code == 200
            assert post_stripe(client, self._invoice_paid(user)).status_code == 200
        sub = Subscription.objects.get(user=user)
        assert (sub.provider, sub.provider_subscription_id, sub.provider_customer_id) == ("stripe", "sub_S1", "cus_9")
        assert sub.current_period_end > timezone.now()
        inv = Invoice.objects.get()
        assert inv.currency == "USD" and inv.amount_total == Decimal("39.00") and inv.cgst == 0

    def test_duplicate_stripe_event(self, client, user, django_capture_on_commit_callbacks):
        payload = self._invoice_paid(user)
        with django_capture_on_commit_callbacks(execute=True):
            post_stripe(client, payload)
            post_stripe(client, payload)
        assert WebhookEvent.objects.count() == 1 and Invoice.objects.count() == 1

    def test_subscription_deleted(self, client, django_capture_on_commit_callbacks):
        sub = SubscriptionFactory(provider_subscription_id="sub_del")
        payload = {
            "id": "evt_del",
            "type": "customer.subscription.deleted",
            "data": {
                "object": {
                    "id": "sub_del",
                    "customer": sub.provider_customer_id,
                    "metadata": {},
                    "ended_at": int(time.time()),
                }
            },
        }
        with django_capture_on_commit_callbacks(execute=True):
            post_stripe(client, payload)
        sub.refresh_from_db()
        assert sub.status == "canceled"
        assert effective_plan(sub.user).slug == "free"

    def test_payment_failed_sets_grace(self, client, django_capture_on_commit_callbacks):
        sub = SubscriptionFactory(provider_subscription_id="sub_f")
        payload = {
            "id": "evt_f",
            "type": "invoice.payment_failed",
            "data": {"object": {"id": "in_f", "customer": sub.provider_customer_id, "subscription": "sub_f"}},
        }
        with django_capture_on_commit_callbacks(execute=True):
            post_stripe(client, payload)
        sub.refresh_from_db()
        assert sub.status == "past_due" and sub.grace_until

    def test_unknown_events_are_stored_and_ignored(self, client, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            resp = post_stripe(client, {"id": "evt_u", "type": "customer.created", "data": {"object": {}}})
        assert resp.status_code == 200
        assert WebhookEvent.objects.get().processed_at is not None
        assert not Subscription.objects.exists()


def test_webhook_urls():
    assert reverse("billing:webhook_razorpay") == RZP_URL
    assert reverse("billing:webhook_stripe") == STRIPE_URL
