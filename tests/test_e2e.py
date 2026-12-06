"""End-to-end: signup -> email verification -> free scrape -> limit reached -> upgrade -> scrape again."""

import json
import re
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core import mail

from apps.accounts.models import User
from apps.accounts.services import delete_account
from apps.billing.models import FreeTierClaim, Plan, UsageLedger
from apps.billing.quota import get_quota
from apps.scraping.models import Post, ScrapeJob

from .test_webhooks import post_stripe

PASSWORD = "Sup3r-Secret-Passw0rd"


def signup_and_verify(client, email):
    resp = client.post("/accounts/signup/", {"email": email, "password1": PASSWORD, "password2": PASSWORD})
    assert resp.status_code == 302, resp.content[:500]
    user = User.objects.get(email=email)
    assert not user.is_email_verified

    # mandatory verification: no access yet
    login = client.post("/accounts/login/", {"login": email, "password": PASSWORD})
    assert "confirm-email" in login.get("Location", "") or login.status_code == 200
    assert client.get("/dashboard/").status_code == 302

    link = re.search(r"https?://[^\s]+/accounts/confirm-email/([^/\s]+)/", mail.outbox[-1].body)
    assert link, mail.outbox[-1].body
    resp = client.post(f"/accounts/confirm-email/{link.group(1)}/")
    assert resp.status_code == 302
    user.refresh_from_db()
    assert user.is_email_verified
    if client.get("/dashboard/").status_code != 200:
        assert client.post("/accounts/login/", {"login": email, "password": PASSWORD}).status_code == 302
    return user


@pytest.mark.django_db
def test_signup_free_scrape_limit_upgrade(client, django_capture_on_commit_callbacks):
    user = signup_and_verify(client, "founder@acme.io")

    dash = client.get("/dashboard/")
    assert dash.status_code == 200 and b"0 of 10 free posts used" in dash.content

    # The AUP must be accepted on the first scrape
    resp = client.post(
        "/jobs/new/", {"platform": "x", "input_type": "username", "target": "nasa", "posts_requested": 4}
    )
    assert resp.status_code == 200 and b"This field is required" in resp.content
    assert not ScrapeJob.objects.exists()

    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(
            "/jobs/new/",
            {
                "platform": "x",
                "input_type": "username",
                "target": "nasa",
                "posts_requested": 4,
                "include_reposts": "on",
                "accept_aup": "on",
            },
        )
    assert resp.status_code == 302
    job = ScrapeJob.objects.get()
    assert job.status == "completed" and job.posts_scraped == 4
    user.refresh_from_db()
    assert user.accepted_aup_at is not None

    # Asking for more than remains is capped at the remaining 6
    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(
            "/jobs/new/",
            {
                "platform": "linkedin",
                "input_type": "company",
                "target": "linkedin.com/company/acme",
                "posts_requested": 50,
                "include_reposts": "on",
            },
            follow=True,
        )
    assert b"only 6 remain" in resp.content
    second = ScrapeJob.objects.latest("id")
    assert second.posts_requested == 6 and second.posts_scraped == 6
    assert second.target == "https://www.linkedin.com/company/acme/"

    # Free limit reached: banner, upgrade modal via HTMX, server refuses new jobs
    dash = client.get("/dashboard/")
    assert b"10 of 10 free posts used" in dash.content and b"used all 10 free posts" in dash.content
    resp = client.post(
        "/jobs/new/",
        {"platform": "x", "input_type": "hashtag", "target": "python", "posts_requested": 1},
        HTTP_HX_REQUEST="true",
    )
    assert resp["HX-Retarget"] == "#modal" and b"Upgrade to keep scraping" in resp.content
    resp = client.post(
        "/jobs/new/", {"platform": "x", "input_type": "hashtag", "target": "python", "posts_requested": 1}
    )
    assert resp.status_code == 302 and resp["Location"] == "/billing/pricing/"
    assert ScrapeJob.objects.count() == 2

    # Upgrade: Stripe checkout session, then webhooks activate the plan
    Plan.objects.filter(slug="pro").update(stripe_price_id="price_pro_m")
    fake_session = SimpleNamespace(url="https://checkout.stripe.com/c/pay/cs_test_1")
    with mock.patch("stripe.checkout.Session.create", return_value=fake_session) as create:
        resp = client.post("/billing/checkout/", {"plan": "pro", "interval": "month", "country": "US"})
    assert resp.status_code == 302 and resp["Location"] == fake_session.url
    kwargs = create.call_args.kwargs
    assert kwargs["mode"] == "subscription" and kwargs["client_reference_id"] == str(user.pk)

    meta = {"user_id": str(user.pk), "plan_slug": "pro", "interval": "month"}
    now = int(time.time())
    with django_capture_on_commit_callbacks(execute=True):
        post_stripe(
            client,
            {
                "id": "evt_cs_1",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "mode": "subscription",
                        "subscription": "sub_e2e",
                        "customer": "cus_e2e",
                        "client_reference_id": str(user.pk),
                        "metadata": meta,
                    }
                },
            },
        )
        post_stripe(
            client,
            {
                "id": "evt_in_1",
                "type": "invoice.paid",
                "data": {
                    "object": {
                        "id": "in_e2e",
                        "customer": "cus_e2e",
                        "amount_paid": 3900,
                        "currency": "usd",
                        "subscription": "sub_e2e",
                        "subscription_details": {"metadata": meta},
                        "lines": {"data": [{"period": {"start": now - 5, "end": now + 30 * 86400}}]},
                    }
                },
            },
        )

    status = get_quota(user)
    assert status.plan.slug == "pro" and status.used == 0 and status.limit == 10000
    billing = client.get("/billing/")
    assert b"Pro" in billing.content and b"in_e2e" not in billing.content  # internal id not leaked

    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(
            "/jobs/new/",
            {
                "platform": "instagram",
                "input_type": "hashtag",
                "target": "#chai",
                "posts_requested": 30,
                "include_reposts": "on",
            },
        )
    assert resp.status_code == 302
    paid_job = ScrapeJob.objects.latest("id")
    assert paid_job.status == "completed" and paid_job.posts_scraped == 30
    assert get_quota(user).used == 30
    # free-tier rows stay attributed to the free allowance
    assert UsageLedger.objects.filter(user=user, free_tier=True).count() == 2


@pytest.mark.django_db
def test_disposable_email_blocked(client):
    resp = client.post("/accounts/signup/", {"email": "x@mailinator.com", "password1": PASSWORD, "password2": PASSWORD})
    assert resp.status_code == 200 and b"Disposable email" in resp.content
    assert not User.objects.filter(email="x@mailinator.com").exists()


@pytest.mark.django_db
def test_one_free_tier_per_inbox(client):
    first = signup_and_verify(client, "jane.doe@gmail.com")
    assert first.free_tier_eligible
    client.logout()
    resp = client.post(
        "/accounts/signup/", {"email": "janedoe+again@gmail.com", "password1": PASSWORD, "password2": PASSWORD}
    )
    assert resp.status_code == 302
    second = User.objects.get(email="janedoe+again@gmail.com")
    assert not second.free_tier_eligible
    assert get_quota(second).limit == 0


@pytest.mark.django_db
def test_deleting_account_hard_deletes_but_keeps_free_tier_claim(client, django_capture_on_commit_callbacks):
    user = signup_and_verify(client, "temp@example.org")
    with django_capture_on_commit_callbacks(execute=True):
        client.post(
            "/jobs/new/",
            {
                "platform": "x",
                "input_type": "username",
                "target": "nasa",
                "posts_requested": 3,
                "accept_aup": "on",
                "include_reposts": "on",
            },
        )
    assert Post.objects.count() == 3
    resp = client.post("/settings/delete/", {"confirm_email": "temp@example.org"})
    assert resp.status_code == 302
    assert not User.objects.filter(pk=user.pk).exists()
    assert Post.objects.count() == 0 and ScrapeJob.objects.count() == 0 and UsageLedger.objects.count() == 0
    assert FreeTierClaim.objects.count() == 1

    client.post("/accounts/signup/", {"email": "temp@example.org", "password1": PASSWORD, "password2": PASSWORD})
    assert User.objects.get(email="temp@example.org").free_tier_eligible is False


@pytest.mark.django_db
def test_delete_account_cancels_live_subscription():
    from .factories import SubscriptionFactory

    sub = SubscriptionFactory()
    with mock.patch("apps.billing.services.stripe_billing.StripeBilling.cancel") as cancel:
        delete_account(sub.user)
    cancel.assert_called_once()
    assert json.dumps(cancel.call_args.kwargs) == json.dumps({"at_period_end": False})
