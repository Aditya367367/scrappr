import json
from datetime import UTC, date, datetime, timedelta

import pytest
from django import forms
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from apps.billing.models import UsageLedger
from apps.legal.services import matching_posts
from apps.scrapers.base import NormalizedPost, ScrapeFilters
from apps.scrapers.external import InstagramApifyProvider, LinkedInApifyProvider, XApifyProvider
from apps.scraping.exports import _cell, iter_csv, iter_json
from apps.scraping.forms import normalize_target
from apps.scraping.models import Post, ScheduledScrape, ScrapeJob
from apps.scraping.tasks import delete_expired_posts, reap_stuck_jobs, run_scheduled_scrape

from .factories import ScrapeJobFactory, SubscriptionFactory


class TestTargetValidation:
    @pytest.mark.parametrize(
        "platform,itype,raw,expected",
        [
            ("x", "username", "@NASA", "NASA"),
            ("x", "username", "https://twitter.com/nasa/status/1", "nasa"),
            ("x", "hashtag", "#django", "django"),
            ("x", "search", "django lang:en", "django lang:en"),
            ("instagram", "username", "https://www.instagram.com/natgeo/", "natgeo"),
            ("linkedin", "profile", "linkedin.com/in/jane-doe?trk=x", "https://www.linkedin.com/in/jane-doe/"),
            (
                "linkedin",
                "company",
                "https://in.linkedin.com/company/acme/posts",
                "https://www.linkedin.com/company/acme/posts/",
            ),
        ],
    )
    def test_valid(self, platform, itype, raw, expected):
        assert normalize_target(platform, itype, raw) == expected

    @pytest.mark.parametrize(
        "platform,itype,raw",
        [
            ("x", "username", "this-is-not-valid"),
            ("instagram", "username", "https://x.com/nasa"),
            ("linkedin", "profile", "https://evil.com/in/jane"),
            ("linkedin", "company", "https://www.linkedin.com/in/jane"),
            ("x", "hashtag", "two words"),
            ("x", "search", "a"),
        ],
    )
    def test_invalid(self, platform, itype, raw):
        with pytest.raises(forms.ValidationError):
            normalize_target(platform, itype, raw)


class TestFilters:
    def post(self, **kw):
        return NormalizedPost(platform="x", post_id="1", **kw)

    def test_unknown_values_fail_value_filters(self):
        f = ScrapeFilters(min_likes=10)
        assert not self.post(likes_count=None).matches(f)
        assert self.post(likes_count=10).matches(f)

    def test_dates_and_reposts(self):
        f = ScrapeFilters(date_from=date(2026, 1, 1), date_to=date(2026, 1, 31), include_reposts=False)
        jan = datetime(2026, 1, 15, tzinfo=UTC)
        assert self.post(posted_at=jan, is_repost=False).matches(f)
        assert not self.post(posted_at=jan, is_repost=True).matches(f)
        assert not self.post(posted_at=jan + timedelta(days=30)).matches(f)
        assert not self.post(posted_at=None).matches(f)


class TestExternalMapping:
    """Mappers must keep absent values as None, never invent them."""

    def test_x_item(self):
        provider = XApifyProvider.__new__(XApifyProvider)
        post = provider.map_item(
            {
                "id": "123",
                "url": "https://x.com/nasa/status/123",
                "text": "Launch! #space @esa",
                "likeCount": 10,
                "replyCount": 2,
                "retweetCount": 3,
                "createdAt": "Wed Oct 10 20:19:24 +0000 2026",
                "author": {"userName": "nasa", "name": "NASA", "followers": 1000},
                "entities": {"hashtags": [{"text": "space"}], "user_mentions": [{"screen_name": "esa"}]},
                "isRetweet": False,
            }
        )
        assert (post.post_id, post.author_handle, post.likes_count, post.shares_count) == ("123", "nasa", 10, 3)
        assert post.views_count is None and post.hashtags == ["space"] and post.mentions == ["esa"]
        assert post.posted_at.year == 2026 and post.is_repost is False

    def test_instagram_hidden_likes_are_null(self):
        provider = InstagramApifyProvider.__new__(InstagramApifyProvider)
        post = provider.map_item(
            {
                "id": "9",
                "shortCode": "Abc",
                "caption": "hi #chai",
                "likesCount": -1,
                "commentsCount": 4,
                "ownerUsername": "chai",
                "timestamp": "2026-11-01T10:00:00.000Z",
                "type": "Image",
                "displayUrl": "https://cdn/x.jpg",
            }
        )
        assert post.likes_count is None and post.comments_count == 4
        assert post.post_url == "https://www.instagram.com/p/Abc/" and post.hashtags == ["chai"]
        assert post.author_followers is None and post.shares_count is None

    def test_linkedin_item(self):
        provider = LinkedInApifyProvider.__new__(LinkedInApifyProvider)
        post = provider.map_item(
            {
                "id": "urn:li:activity:1",
                "content": "We're hiring",
                "linkedinUrl": "https://lnkd/1",
                "author": {"name": "Acme", "publicIdentifier": "acme"},
                "engagement": {"likes": 5, "comments": 1, "shares": 0},
                "postedAt": {"timestamp": 1764547200000},
            }
        )
        assert post.shares_count == 0 and post.views_count is None and post.posted_at.year == 2025
        assert provider.map_item({"content": "no id"}) is None


@pytest.mark.django_db
class TestScheduledScrapes:
    def test_schedule_creates_periodic_task_and_dedupes(self, django_capture_on_commit_callbacks):
        user = SubscriptionFactory().user
        schedule = ScheduledScrape.objects.create(
            user=user, name="NASA daily", platform="x", input_type="username", target="nasa", posts_requested=5
        )
        schedule.sync_periodic_task()
        task = PeriodicTask.objects.get(name=f"scheduled-scrape-{schedule.pk}")
        assert task.task == "apps.scraping.tasks.run_scheduled_scrape" and json.loads(task.args) == [schedule.pk]
        assert task.crontab.hour == "6" and task.enabled

        with django_capture_on_commit_callbacks(execute=True):
            run_scheduled_scrape(schedule.pk)
        first = ScrapeJob.objects.get(scheduled_scrape=schedule)
        assert first.posts_scraped == 5

        # second run: mock returns the same 10 ids; the 5 seen ones are skipped and not charged
        schedule.posts_requested = 10
        schedule.save()
        with django_capture_on_commit_callbacks(execute=True):
            run_scheduled_scrape(schedule.pk)
        second = ScrapeJob.objects.filter(scheduled_scrape=schedule).latest("id")
        new_ids = set(second.posts.values_list("post_id", flat=True))
        assert new_ids.isdisjoint(set(first.posts.values_list("post_id", flat=True)))
        assert UsageLedger.objects.get(job=second).count == second.posts_scraped == len(new_ids)

        schedule.delete()
        assert not PeriodicTask.objects.filter(name=f"scheduled-scrape-{schedule.pk}").exists()

    def test_schedules_require_paid_plan(self, client, user):
        client.force_login(user)
        assert client.get("/jobs/schedules/").status_code == 302


@pytest.mark.django_db
def test_retention_deletes_old_posts():
    job = ScrapeJobFactory()
    old = Post.objects.create(job=job, platform="x", post_id="old", scraped_at=timezone.now() - timedelta(days=31))
    new = Post.objects.create(job=job, platform="x", post_id="new")
    assert delete_expired_posts() == 1
    assert not Post.objects.filter(pk=old.pk).exists() and Post.objects.filter(pk=new.pk).exists()


@pytest.mark.django_db
def test_paid_retention_is_longer():
    job = ScrapeJobFactory(user=SubscriptionFactory().user)
    Post.objects.create(job=job, platform="x", post_id="45d", scraped_at=timezone.now() - timedelta(days=45))
    assert delete_expired_posts() == 0


@pytest.mark.django_db
def test_stuck_jobs_are_reaped_and_refunded(user):
    from apps.billing import quota

    job = ScrapeJobFactory(user=user, status="running", started_at=timezone.now() - timedelta(hours=3))
    quota.reserve(user, 5, job=job)
    assert reap_stuck_jobs() == 1
    job.refresh_from_db()
    assert job.status == "failed" and quota.get_quota(user).used == 0


@pytest.mark.django_db
class TestWebPermissions:
    def test_other_users_job_is_404(self, client, user):
        other = ScrapeJobFactory()
        client.force_login(user)
        for suffix in ["", "progress/", "results/", "export/csv/"]:
            assert client.get(f"/jobs/{other.pk}/{suffix}").status_code == 404
        assert client.post(f"/jobs/{other.pk}/delete/").status_code == 404
        assert client.post(f"/jobs/{other.pk}/rerun/").status_code == 404
        assert ScrapeJob.objects.filter(pk=other.pk).exists()

    def test_anonymous_redirected_to_login(self, client):
        job = ScrapeJobFactory()
        assert client.get(f"/jobs/{job.pk}/")["Location"].startswith("/accounts/login/")

    def test_scraped_text_is_escaped(self, client, user):
        job = ScrapeJobFactory(user=user, status="completed")
        Post.objects.create(
            job=job,
            platform="x",
            post_id="xss",
            text="<script>alert(1)</script>",
            author_name="<img src=x onerror=alert(1)>",
        )
        client.force_login(user)
        html = client.get(f"/jobs/{job.pk}/results/").content.decode()
        assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
        assert "<img src=x" not in html

    def test_progress_partial_stops_polling_when_done(self, client, user):
        job = ScrapeJobFactory(user=user, status="running")
        client.force_login(user)
        resp = client.get(f"/jobs/{job.pk}/progress/")
        assert b'hx-trigger="every 3s"' in resp.content
        job.status = "completed"
        job.save()
        resp = client.get(f"/jobs/{job.pk}/progress/")
        assert b"every 3s" not in resp.content and resp["HX-Trigger"] == "jobFinished"


@pytest.mark.django_db
def test_exports_neutralise_formulas_and_stream():
    job = ScrapeJobFactory()
    Post.objects.create(job=job, platform="x", post_id="1", text='=HYPERLINK("http://evil")', hashtags=["a", "b"])
    csv_text = "".join(iter_csv(job.posts.all()))
    assert "'=HYPERLINK" in csv_text and "a, b" in csv_text
    data = json.loads("".join(iter_json(job.posts.all())))
    assert data[0]["text"].startswith("=HYPERLINK")  # JSON keeps raw value
    assert data[0]["likes_count"] is None
    assert _cell(None) == "" and _cell("-1") == "'-1"


@pytest.mark.django_db
def test_data_removal_matching():
    job = ScrapeJobFactory()
    Post.objects.create(job=job, platform="x", post_id="1", author_handle="JaneDoe")
    Post.objects.create(
        job=job, platform="linkedin", post_id="2", author_profile_url="https://www.linkedin.com/in/janedoe/"
    )
    Post.objects.create(job=job, platform="x", post_id="3", author_handle="someone")
    assert matching_posts("https://x.com/janedoe").count() == 1
    assert matching_posts("https://www.linkedin.com/in/janedoe").count() == 1


@pytest.mark.django_db
def test_data_removal_form_public(client):
    resp = client.post(
        "/legal/data-removal/",
        {
            "requester_name": "Jane",
            "requester_email": "jane@example.com",
            "profile_url": "https://x.com/janedoe",
            "reason": "Please remove",
            "confirm": "on",
        },
    )
    assert resp.status_code == 302
    from apps.legal.models import DataRemovalRequest

    assert DataRemovalRequest.objects.get().status == "pending"


@pytest.mark.django_db
def test_audit_log_for_export(client, user):
    from apps.accounts.models import AuditLog

    job = ScrapeJobFactory(user=user, status="completed")
    client.force_login(user)
    resp = client.get(f"/jobs/{job.pk}/export/csv/")
    assert resp.status_code == 200
    assert AuditLog.objects.filter(user=user, action="export", target=f"job:{job.pk}").exists()


@pytest.mark.django_db
def test_signup_is_rate_limited(client, settings):
    settings.RATELIMIT_ENABLE = True
    codes = [
        client.post(
            "/accounts/signup/",
            {"email": f"r{i}@example.com", "password1": "x", "password2": "x"},
            REMOTE_ADDR="10.0.0.9",
        ).status_code
        for i in range(12)
    ]
    assert codes[:10] == [200] * 10 and codes[10:] == [429, 429]


class TestInHouseProvider:
    def test_jsonld_extraction_keeps_missing_values_null(self):
        from apps.scrapers.inhouse import _walk_jsonld, jsonld_to_post

        data = {
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "Organization", "name": "Acme"},
                {
                    "@type": "SocialMediaPosting",
                    "url": "https://www.linkedin.com/posts/acme_1",
                    "articleBody": "Hello #ai",
                    "datePublished": "2026-11-20T10:00:00Z",
                    "author": {"name": "Acme", "url": "https://linkedin.com/company/acme"},
                    "interactionStatistic": [{"interactionType": {"@type": "LikeAction"}, "userInteractionCount": 42}],
                    "commentCount": 3,
                },
            ],
        }
        nodes = list(_walk_jsonld(data))
        assert len(nodes) == 1
        post = jsonld_to_post("linkedin", nodes[0], "https://www.linkedin.com/company/acme/")
        assert post.likes_count == 42 and post.comments_count == 3 and post.hashtags == ["ai"]
        assert post.shares_count is None and post.views_count is None and post.author_followers is None

    def test_rejects_inputs_that_need_login(self):
        from apps.scrapers.base import ScrapeInput, ScraperError
        from apps.scrapers.inhouse import XInHouseProvider

        with pytest.raises(ScraperError, match="logged-in"):
            list(XInHouseProvider("x").scrape(ScrapeInput(platform="x", input_type="search", target="django"), 5))

    def test_registry_selects_provider_from_settings(self, settings):
        from apps.scrapers.inhouse import LinkedInInHouseProvider
        from apps.scrapers.registry import get_provider

        settings.SCRAPER_PROVIDER_LINKEDIN = "inhouse"
        assert isinstance(get_provider("linkedin"), LinkedInInHouseProvider)
