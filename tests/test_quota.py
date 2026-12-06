import threading
from datetime import timedelta

import pytest
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from apps.billing import quota
from apps.billing.models import Subscription, UsageLedger
from apps.scrapers.mock import MockScraperProvider
from apps.scraping.models import ScrapeJob
from apps.scraping.services import ConcurrencyLimitReached, JobRequest, create_job

from .factories import ScrapeJobFactory, SubscriptionFactory, UserFactory


def req(n=5, **kw):
    return JobRequest(platform="x", input_type="username", target="nasa", posts_requested=n, **kw)


class TestReserve:
    def test_free_user_gets_lifetime_limit(self, user, settings):
        status = quota.get_quota(user)
        assert status.is_free and status.limit == settings.FREE_POST_LIMIT == 10 and status.remaining == 10

    def test_reserve_caps_at_remaining(self, user):
        job = ScrapeJobFactory(user=user, posts_requested=25)
        granted = quota.reserve(user, 25, job=job)
        assert granted == 10
        assert quota.get_quota(user).remaining == 0

    def test_reserve_raises_when_exhausted(self, user):
        quota.reserve(user, 10, job=ScrapeJobFactory(user=user))
        with pytest.raises(quota.QuotaExceeded):
            quota.reserve(user, 1, job=ScrapeJobFactory(user=user))

    def test_release_refunds_unused(self, user):
        job = ScrapeJobFactory(user=user, posts_requested=8)
        quota.reserve(user, 8, job=job)
        job.posts_scraped = 3
        job.save()
        quota.settle(job)
        entry = UsageLedger.objects.get(job=job)
        assert entry.count == 3 and entry.reserved == 8 and entry.settled_at
        assert quota.get_quota(user).remaining == 7
        quota.settle(job)  # idempotent
        assert quota.get_quota(user).remaining == 7

    def test_ineligible_user_has_no_free_posts(self, db):
        user = UserFactory(free_tier_eligible=False)
        with pytest.raises(quota.QuotaExceeded):
            quota.reserve(user, 1, job=ScrapeJobFactory(user=user))

    def test_paid_usage_counts_only_current_period(self, pro_user):
        sub = pro_user.subscription
        old = UsageLedger.objects.create(user=pro_user, count=500, reserved=500, free_tier=False)
        UsageLedger.objects.filter(pk=old.pk).update(created_at=sub.current_period_start - timedelta(days=3))
        UsageLedger.objects.create(user=pro_user, count=40, reserved=40, free_tier=False)
        UsageLedger.objects.create(user=pro_user, count=9, reserved=9, free_tier=True)  # free-tier usage ignored
        status = quota.get_quota(pro_user)
        assert not status.is_free
        assert status.limit == 10000 and status.used == 40

    def test_renewal_resets_paid_quota(self, pro_user):
        UsageLedger.objects.create(user=pro_user, count=10000, reserved=10000, free_tier=False)
        assert quota.get_quota(pro_user).exhausted
        sub = pro_user.subscription
        sub.current_period_start = timezone.now() + timedelta(seconds=1)
        sub.current_period_end = timezone.now() + timedelta(days=30)
        sub.save()
        assert quota.get_quota(pro_user, now=timezone.now() + timedelta(seconds=2)).used == 0

    def test_yearly_plan_gets_monthly_slices(self, db):
        start = timezone.now() - timedelta(days=45)
        sub = SubscriptionFactory(
            interval="year", current_period_start=start, current_period_end=start + timedelta(days=365)
        )
        window_start, window_end = quota.quota_window(sub)
        assert window_start > start and window_start <= timezone.now() < window_end
        assert 27 <= (window_end - window_start).days <= 31

    def test_past_due_within_grace_keeps_plan_then_downgrades(self, pro_user):
        sub = pro_user.subscription
        sub.status = Subscription.Status.PAST_DUE
        sub.grace_until = timezone.now() + timedelta(days=1)
        sub.save()
        assert quota.effective_plan(pro_user).slug == "pro"
        sub.grace_until = timezone.now() - timedelta(minutes=1)
        sub.save()
        assert quota.effective_plan(pro_user).slug == "free"


class TestJobCreation:
    def test_job_capped_and_charged_per_post_scraped(self, user, run_on_commit):
        MockScraperProvider.available = 4
        created, _ = run_on_commit(create_job, user, req(25))
        assert created.capped and created.job.posts_requested == 10
        job = ScrapeJob.objects.get(pk=created.job.pk)
        assert job.status == ScrapeJob.Status.PARTIAL and job.posts_scraped == 4
        assert quota.get_quota(user).used == 4  # 6 unused posts were released

    def test_concurrency_limit(self, user):
        ScrapeJobFactory(user=user, status=ScrapeJob.Status.RUNNING)
        with pytest.raises(ConcurrencyLimitReached):
            create_job(user, req(1))
        assert not UsageLedger.objects.filter(user=user).exists()  # nothing reserved

    def test_failed_job_refunds_everything(self, user, run_on_commit):
        from apps.scrapers.base import ScraperError

        MockScraperProvider.fail_with = ScraperError("private account")
        created, _ = run_on_commit(create_job, user, req(5))
        job = ScrapeJob.objects.get(pk=created.job.pk)
        assert job.status == ScrapeJob.Status.FAILED and "private account" in job.error_message
        assert quota.get_quota(user).used == 0

    def test_quota_exceeded_rolls_back_job(self, user):
        quota.reserve(user, 10, job=ScrapeJobFactory(user=user, status=ScrapeJob.Status.COMPLETED))
        before = ScrapeJob.objects.count()
        with pytest.raises(quota.QuotaExceeded):
            create_job(user, req(3))
        assert ScrapeJob.objects.count() == before


@pytest.mark.django_db(transaction=True)
def test_concurrent_reservations_never_exceed_limit():
    """8 parallel reservations of 3 posts against a 10-post free quota: exactly 10 granted."""
    from django.core.management import call_command

    call_command("seed_plans", verbosity=0)
    user = UserFactory()
    jobs = [ScrapeJobFactory(user=user, posts_requested=3).pk for _ in range(8)]
    barrier = threading.Barrier(len(jobs))
    granted: list[int] = []
    rejected: list[int] = []
    lock = threading.Lock()

    def worker(job_id):
        close_old_connections()
        try:
            barrier.wait()
            with transaction.atomic():
                job = ScrapeJob.objects.get(pk=job_id)
                n = quota.reserve(user, 3, job=job)
            with lock:
                granted.append(n)
        except quota.QuotaExceeded:
            with lock:
                rejected.append(job_id)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(j,)) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(granted) == 10
    assert len(granted) + len(rejected) == 8
    assert sorted(granted) == [1, 3, 3, 3]
    assert quota.get_quota(user).used == 10
