import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from apps.accounts.models import AuditLog
from apps.api.models import ApiKey, hash_key
from apps.billing.models import UsageLedger
from apps.scraping.models import ScrapeJob

from .factories import ScrapeJobFactory, SubscriptionFactory, UserFactory

JOB = {"platform": "x", "input_type": "username", "target": "@nasa", "posts_requested": 5}


@pytest.fixture
def pro_key(pro_user):
    key, raw = ApiKey.generate(pro_user, "test")
    return key, raw


def client_for(raw: str | None) -> APIClient:
    c = APIClient()
    if raw:
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return c


class TestApiKeyAuth:
    def test_only_hash_is_stored(self, pro_key):
        key, raw = pro_key
        assert key.hashed_key == hash_key(raw) and raw not in (key.hashed_key, key.prefix)
        assert raw.startswith(key.prefix + "_")

    def test_missing_key(self, db):
        assert client_for(None).get("/api/v1/jobs/").status_code in (401, 403)

    def test_malformed_header(self, pro_key):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {pro_key[1]}")
        assert c.get("/api/v1/jobs/").status_code == 401

    def test_wrong_secret_with_valid_prefix(self, pro_key):
        key, _ = pro_key
        assert client_for(f"{key.prefix}_not-the-secret").get("/api/v1/jobs/").status_code == 401

    def test_revoked_key(self, pro_key):
        key, raw = pro_key
        key.revoke()
        resp = client_for(raw).get("/api/v1/jobs/")
        assert resp.status_code == 401 and "revoked" in resp.json()["detail"]

    def test_valid_key_tracks_usage(self, pro_key):
        key, raw = pro_key
        assert client_for(raw).get("/api/v1/jobs/").status_code == 200
        key.refresh_from_db()
        assert key.request_count == 1 and key.last_used_at

    def test_free_plan_cannot_use_api(self, user):
        _, raw = ApiKey.generate(user, "free")
        resp = client_for(raw).get("/api/v1/jobs/")
        assert resp.status_code == 403 and "Pro" in resp.json()["detail"]

    def test_session_auth_not_accepted(self, client, pro_user):
        client.force_login(pro_user)
        assert client.get("/api/v1/jobs/").status_code in (401, 403)


class TestJobsEndpoints:
    def test_create_job_runs_and_returns_posts(self, pro_key, django_capture_on_commit_callbacks):
        key, raw = pro_key
        c = client_for(raw)
        with django_capture_on_commit_callbacks(execute=True):
            resp = c.post("/api/v1/jobs/", JOB, format="json")
        assert resp.status_code == 201, resp.content
        body = resp.json()
        assert body["target"] == "nasa" and body["capped"] is False
        job = ScrapeJob.objects.get(pk=body["id"])
        assert job.api_key == key and job.status == "completed" and job.posts_scraped == 5
        assert AuditLog.objects.filter(action="job_created", metadata__via="api").exists()

        status = c.get(f"/api/v1/jobs/{job.pk}/").json()
        assert status["status"] == "completed" and status["progress_percent"] == 100

        posts = c.get(f"/api/v1/jobs/{job.pk}/posts/?format=json").json()
        assert posts["count"] == 5 and len(posts["results"]) == 5
        assert set(posts["results"][0]) >= {"post_id", "text", "likes_count", "posted_at"}

        csv_resp = c.get(f"/api/v1/jobs/{job.pk}/posts/?format=csv&page_size=2")
        assert csv_resp.status_code == 200 and csv_resp["Content-Type"].startswith("text/csv")
        lines = csv_resp.content.decode().strip().splitlines()
        assert lines[0].startswith("platform,post_id") and len(lines) == 3
        assert 'rel="next"' in csv_resp["Link"]

    def test_validation_errors(self, pro_key):
        c = client_for(pro_key[1])
        assert c.post("/api/v1/jobs/", {**JOB, "input_type": "company"}, format="json").status_code == 400
        assert c.post("/api/v1/jobs/", {**JOB, "target": "bad user!"}, format="json").status_code == 400
        assert c.post("/api/v1/jobs/", {**JOB, "posts_requested": 0}, format="json").status_code == 400
        bad_hook = c.post("/api/v1/jobs/", {**JOB, "webhook_url": "https://127.0.0.1/hook"}, format="json")
        assert bad_hook.status_code == 400 and "webhook_url" in bad_hook.json()

    def test_quota_exhausted_returns_402(self, pro_key, pro_user):
        UsageLedger.objects.create(user=pro_user, count=10000, reserved=10000, free_tier=False)
        resp = client_for(pro_key[1]).post("/api/v1/jobs/", JOB, format="json")
        assert resp.status_code == 402

    def test_concurrency_limit_returns_409(self, pro_key, pro_user):
        for _ in range(pro_user.subscription.plan.max_concurrent_jobs):
            ScrapeJobFactory(user=pro_user, status="running")
        assert client_for(pro_key[1]).post("/api/v1/jobs/", JOB, format="json").status_code == 409

    def test_aup_required(self, db):
        user = SubscriptionFactory(user=UserFactory(accepted_aup_at=None)).user
        _, raw = ApiKey.generate(user, "k")
        assert client_for(raw).post("/api/v1/jobs/", JOB, format="json").status_code == 403

    def test_other_users_jobs_are_404(self, pro_key):
        other = ScrapeJobFactory()
        c = client_for(pro_key[1])
        assert c.get(f"/api/v1/jobs/{other.pk}/").status_code == 404
        assert c.get(f"/api/v1/jobs/{other.pk}/posts/").status_code == 404
        assert other.pk not in [j["id"] for j in c.get("/api/v1/jobs/").json()["results"]]


def test_throttle_60_per_minute(pro_key, settings):
    cache.clear()
    c = client_for(pro_key[1])
    codes = [c.get("/api/v1/jobs/").status_code for _ in range(61)]
    assert codes[:60] == [200] * 60 and codes[60] == 429


def test_openapi_docs_public(client, db):
    assert client.get("/api/docs/").status_code == 200
    schema = client.get("/api/schema/")
    assert schema.status_code == 200 and b"/api/v1/jobs/" in schema.content


def test_job_webhook_is_signed(pro_user, django_capture_on_commit_callbacks, monkeypatch):
    import hashlib
    import hmac

    from apps.api import tasks as api_tasks

    sent = {}

    class Resp:
        def raise_for_status(self):
            pass

    def fake_post(url, data, headers, timeout, allow_redirects):
        sent.update(url=url, data=data, headers=headers)
        return Resp()

    monkeypatch.setattr(api_tasks, "assert_public_url", lambda url: None)
    monkeypatch.setattr(api_tasks.requests, "post", fake_post)
    monkeypatch.setattr("apps.api.serializers.assert_public_url", lambda url: None)
    key, raw = ApiKey.generate(pro_user, "hook")
    with django_capture_on_commit_callbacks(execute=True):
        resp = client_for(raw).post(
            "/api/v1/jobs/", {**JOB, "webhook_url": "https://hooks.example.com/r"}, format="json"
        )
    assert resp.status_code == 201
    # the webhook is itself queued on commit from inside the task; run nested callbacks
    assert sent, "webhook not sent"
    ts = sent["headers"]["X-Rachayitha-Timestamp"]
    expected = hmac.new(
        pro_user.get_webhook_secret().encode(), f"{ts}.".encode() + sent["data"], hashlib.sha256
    ).hexdigest()
    assert sent["headers"]["X-Rachayitha-Signature"] == f"sha256={expected}"
