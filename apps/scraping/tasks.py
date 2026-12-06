from __future__ import annotations

from datetime import timedelta

import structlog
from celery import shared_task
from celery.exceptions import MaxRetriesExceededError, SoftTimeLimitExceeded
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.billing import quota
from apps.scrapers.base import NormalizedPost, ScrapeFilters, ScrapeInput, ScraperError, TransientScraperError
from apps.scrapers.registry import get_provider

from .models import Post, ScheduledScrape, ScrapeJob

log = structlog.get_logger(__name__)


def _to_model(job: ScrapeJob, p: NormalizedPost) -> Post:
    return Post(
        job=job,
        platform=job.platform,
        post_id=p.post_id[:255],
        post_url=p.post_url,
        author_name=p.author_name,
        author_handle=p.author_handle,
        author_profile_url=p.author_profile_url,
        author_followers=p.author_followers,
        text=p.text,
        hashtags=p.hashtags,
        mentions=p.mentions,
        links=p.links,
        media_type=p.media_type,
        media_urls=p.media_urls,
        likes_count=p.likes_count,
        comments_count=p.comments_count,
        shares_count=p.shares_count,
        views_count=p.views_count,
        is_repost=p.is_repost,
        posted_at=p.posted_at,
        raw_json=p.raw_json,
    )


class _Saver:
    """Buffers posts and writes them in batches, never exceeding the job's limit."""

    def __init__(self, job: ScrapeJob, limit: int, dedupe_against_history: bool):
        self.job = job
        self.limit = limit
        self.dedupe = dedupe_against_history
        self.buffer: list[NormalizedPost] = []
        self.saved = job.posts.count()  # >0 when resuming after a retry

    @property
    def full(self) -> bool:
        return self.saved >= self.limit

    def add(self, post: NormalizedPost) -> None:
        self.buffer.append(post)
        if len(self.buffer) >= settings.SCRAPE_BATCH_SIZE:
            self.flush()

    def flush(self) -> None:
        if not self.buffer:
            return
        batch, self.buffer = self.buffer, []
        if self.dedupe:
            seen = set(
                Post.objects.filter(
                    job__user_id=self.job.user_id,
                    platform=self.job.platform,
                    post_id__in=[p.post_id for p in batch],
                ).values_list("post_id", flat=True)
            )
            batch = [p for p in batch if p.post_id not in seen]
        room = self.limit - self.saved
        if room <= 0:
            return
        Post.objects.bulk_create([_to_model(self.job, p) for p in batch[:room]], ignore_conflicts=True)
        self.saved = self.job.posts.count()
        ScrapeJob.objects.filter(pk=self.job.pk).update(posts_scraped=self.saved)


def _finish(job: ScrapeJob, status: str, error: str = "") -> None:
    job.refresh_from_db()
    if job.status in ScrapeJob.TERMINAL_STATUSES:
        return
    job.posts_scraped = job.posts.count()
    if status == ScrapeJob.Status.FAILED and job.posts_scraped > 0:
        status = ScrapeJob.Status.PARTIAL
    job.status = status
    job.error_message = error[:2000]
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "error_message", "finished_at", "posts_scraped"])
    quota.settle(job)  # charge only for posts actually scraped
    log.info("job_finished", job_id=job.pk, status=str(status), scraped=job.posts_scraped)

    if job.webhook_url:
        from apps.api.tasks import send_job_webhook

        transaction.on_commit(lambda: send_job_webhook.delay(job.pk))
    if job.scheduled_scrape_id:
        transaction.on_commit(lambda: send_scheduled_summary.delay(job.pk))


@shared_task(
    bind=True,
    soft_time_limit=settings.SCRAPE_SOFT_TIME_LIMIT,
    time_limit=settings.SCRAPE_TIME_LIMIT,
    acks_late=True,
    reject_on_worker_lost=False,
    max_retries=2,
)
def run_scrape_job(self, job_id: int) -> str:
    job = ScrapeJob.objects.select_related("user").filter(pk=job_id).first()
    if job is None or job.status in ScrapeJob.TERMINAL_STATUSES:
        return "skipped"
    structlog.contextvars.bind_contextvars(job_id=job.pk, user_id=job.user_id, platform=job.platform)

    if job.status == ScrapeJob.Status.QUEUED:
        job.status = ScrapeJob.Status.RUNNING
        job.started_at = timezone.now()
        job.save(update_fields=["status", "started_at"])

    limit = job.posts_requested  # already capped at the reserved quota
    saver = _Saver(job, limit, dedupe_against_history=job.scheduled_scrape_id is not None)
    if saver.full:
        _finish(job, ScrapeJob.Status.COMPLETED)
        return job.status

    try:
        provider = get_provider(job.platform)
        scrape_input = ScrapeInput.model_validate(
            {
                "platform": job.platform,
                "input_type": job.input_type,
                "target": job.target,
                "filters": ScrapeFilters(**(job.filters or {})),
            }
        )
        # When deduplicating against history, ask for extra so already-seen posts don't starve the job.
        want = (limit - saver.saved) * (2 if saver.dedupe else 1)
        for post in provider.scrape(scrape_input, want):
            saver.add(post)
            if saver.full or (len(saver.buffer) + saver.saved) >= limit and not saver.dedupe:
                break
        saver.flush()
    except SoftTimeLimitExceeded:
        saver.flush()
        _finish(
            job,
            ScrapeJob.Status.PARTIAL if saver.saved else ScrapeJob.Status.FAILED,
            "Time limit reached before all posts were collected.",
        )
        return job.status
    except TransientScraperError as exc:
        saver.flush()
        try:
            raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1))
        except MaxRetriesExceededError:
            _finish(job, ScrapeJob.Status.FAILED, str(exc))
            return job.status
    except ScraperError as exc:
        saver.flush()
        _finish(job, ScrapeJob.Status.FAILED, str(exc))
        return job.status
    except Exception as exc:  # unexpected bug: never leave a job running or quota reserved
        log.exception("scrape_job_crashed")
        saver.flush()
        _finish(job, ScrapeJob.Status.FAILED, "Unexpected error while scraping. Our team has been notified.")
        raise exc

    status = ScrapeJob.Status.COMPLETED if saver.saved >= limit else ScrapeJob.Status.PARTIAL
    note = (
        ""
        if status == ScrapeJob.Status.COMPLETED
        else (f"Only {saver.saved} matching public post(s) were available." if saver.saved else "")
    )
    if saver.saved == 0:
        status = ScrapeJob.Status.PARTIAL
        note = "No matching public posts were found for this target."
    _finish(job, status, note)
    return status


@shared_task
def run_scheduled_scrape(schedule_id: int) -> str:
    from apps.billing.quota import QuotaExceeded

    from .services import JobCreationError, JobRequest, create_job

    schedule = ScheduledScrape.objects.select_related("user").filter(pk=schedule_id, is_active=True).first()
    if schedule is None:
        return "inactive"
    if not quota.effective_plan(schedule.user).allows_scheduling:
        schedule.is_active = False
        schedule.save(update_fields=["is_active"])
        schedule.sync_periodic_task()
        return "plan_disallows"
    try:
        created = create_job(
            schedule.user,
            JobRequest(
                platform=schedule.platform,
                input_type=schedule.input_type,
                target=schedule.target,
                posts_requested=schedule.posts_requested,
                filters=schedule.filters,
                scheduled_scrape=schedule,
            ),
        )
    except (QuotaExceeded, JobCreationError) as exc:
        log.info("scheduled_scrape_skipped", schedule_id=schedule_id, reason=str(exc))
        send_mail(
            subject=f"Scheduled scrape '{schedule.name}' skipped",
            message=f"Your scheduled scrape could not run: {getattr(exc, 'message', str(exc))}",
            from_email=None,
            recipient_list=[schedule.user.email],
            fail_silently=True,
        )
        return "skipped"
    ScheduledScrape.objects.filter(pk=schedule_id).update(last_run_at=timezone.now())
    return f"job:{created.job.pk}"


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def send_scheduled_summary(job_id: int) -> None:
    job = ScrapeJob.objects.select_related("user", "scheduled_scrape").get(pk=job_id)
    context = {
        "job": job,
        "schedule": job.scheduled_scrape,
        "site_url": settings.SITE_URL,
        "posts": job.posts.all()[:5],
    }
    send_mail(
        subject=f"[Rachayitha] {job.scheduled_scrape.name if job.scheduled_scrape else 'Scheduled scrape'}: "
        f"{job.posts_scraped} new post(s)",
        message=render_to_string("emails/scheduled_summary.txt", context),
        html_message=render_to_string("emails/scheduled_summary.html", context),
        from_email=None,
        recipient_list=[job.user.email],
    )


@shared_task
def delete_expired_posts() -> int:
    """Daily retention: delete posts older than the owner's plan retention_days."""
    from apps.accounts.models import User

    total = 0
    now = timezone.now()
    for user in User.objects.filter(scrape_jobs__isnull=False).distinct().iterator():
        days = quota.effective_plan(user).retention_days
        deleted, _ = Post.objects.filter(job__user=user, scraped_at__lt=now - timedelta(days=days)).delete()
        total += deleted
    log.info("retention_deleted_posts", count=total)
    return total


@shared_task
def reap_stuck_jobs() -> int:
    """Close jobs whose worker died (hard time limit, OOM, deploy) so quota is released."""
    now = timezone.now()
    running_cutoff = now - timedelta(seconds=settings.SCRAPE_TIME_LIMIT * 4)
    queued_cutoff = now - timedelta(hours=6)
    stuck = ScrapeJob.objects.filter(
        status=ScrapeJob.Status.RUNNING, started_at__lt=running_cutoff
    ) | ScrapeJob.objects.filter(status=ScrapeJob.Status.QUEUED, created_at__lt=queued_cutoff)
    count = 0
    for job in stuck:
        _finish(job, ScrapeJob.Status.FAILED, "The job stopped responding and was closed.")
        count += 1
    return count
