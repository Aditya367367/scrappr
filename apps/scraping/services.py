"""Job creation shared by the web UI, the REST API and scheduled scrapes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction

from apps.accounts.audit import audit
from apps.accounts.models import AuditLog
from apps.billing import quota
from apps.scrapers.base import PLATFORM_INPUT_TYPES

from .models import Platform, ScrapeJob, SearchBatch

log = structlog.get_logger(__name__)


class JobCreationError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ConcurrencyLimitReached(JobCreationError):
    pass


class AupNotAccepted(JobCreationError):
    pass


@dataclass
class JobRequest:
    platform: str
    input_type: str
    target: str
    posts_requested: int
    filters: dict[str, Any] = field(default_factory=dict)
    webhook_url: str = ""
    api_key: Any = None
    scheduled_scrape: Any = None
    search_batch: Any = None


@dataclass
class JobCreated:
    job: ScrapeJob
    capped: bool  # True when the request was reduced to the remaining quota


def _queue_for(user) -> str:
    return quota.effective_plan(user).queue or "scrape_free"


def create_job(user, req: JobRequest) -> JobCreated:
    """Validate, check concurrency, reserve quota and enqueue a scrape job.

    Raises QuotaExceeded, ConcurrencyLimitReached, AupNotAccepted or JobCreationError.
    """
    if not user.has_accepted_aup:
        raise AupNotAccepted("You must accept the Acceptable Use Policy before starting a scrape.")
    if req.input_type not in PLATFORM_INPUT_TYPES.get(req.platform, []):
        raise JobCreationError(f"'{req.input_type}' is not a valid input type for {req.platform}.")
    if req.posts_requested < 1:
        raise JobCreationError("Request at least one post.")
    requested = min(req.posts_requested, settings.MAX_POSTS_PER_JOB)

    with transaction.atomic():
        # Locks the user row: concurrent requests from the same user queue up behind this.
        locked_user = quota._lock_user(user)
        plan = quota.effective_plan(locked_user)
        active = ScrapeJob.objects.filter(user=locked_user, status__in=ScrapeJob.ACTIVE_STATUSES).count()
        if active >= plan.max_concurrent_jobs:
            raise ConcurrencyLimitReached(
                f"Your {plan.name} plan allows {plan.max_concurrent_jobs} job(s) at a time. "
                "Wait for a running job to finish."
            )
        job = ScrapeJob.objects.create(
            user=locked_user,
            platform=req.platform,
            input_type=req.input_type,
            target=req.target.strip(),
            filters=req.filters,
            posts_requested=requested,
            webhook_url=req.webhook_url,
            api_key=req.api_key,
            scheduled_scrape=req.scheduled_scrape,
            search_batch=req.search_batch,
            provider=getattr(settings, f"SCRAPER_PROVIDER_{req.platform.upper()}", ""),
        )
        granted = quota.reserve(locked_user, requested, job=job)
        if granted != requested:
            job.posts_requested = granted
            job.save(update_fields=["posts_requested"])
        audit(
            locked_user,
            AuditLog.Action.JOB_CREATED,
            target=f"job:{job.pk}",
            platform=job.platform,
            input_type=job.input_type,
            target_value=job.target,
            posts_requested=granted,
            via="api" if req.api_key else ("schedule" if req.scheduled_scrape else "web"),
        )
        queue = _queue_for(locked_user)
        transaction.on_commit(lambda: enqueue_job(job.pk, queue))

    log.info("job_created", job_id=job.pk, user_id=user.pk, requested=req.posts_requested, granted=granted)
    return JobCreated(job=job, capped=granted < req.posts_requested)


def enqueue_job(job_id: int, queue: str) -> None:
    from .tasks import run_scrape_job

    result = run_scrape_job.apply_async(args=[job_id], queue=queue)
    ScrapeJob.objects.filter(pk=job_id).update(celery_task_id=result.id or "")


def rerun_job(job: ScrapeJob) -> JobCreated:
    return create_job(
        job.user,
        JobRequest(
            platform=job.platform,
            input_type=job.input_type,
            target=job.target,
            posts_requested=job.posts_requested,
            filters=job.filters,
        ),
    )


def _infer_platform_target(platform: str, query: str) -> tuple[str, str]:
    """Map a single user search query/URL into (input_type, target) for ``platform``."""
    q = query.strip()
    lower = q.lower()
    if platform == Platform.WEBSITE:
        if lower.startswith(("http://", "https://")) or ("." in q and " " not in q):
            return "url", q if lower.startswith(("http://", "https://")) else f"https://{q}"
        return "search", q
    if platform == Platform.LINKEDIN:
        if "linkedin.com/in/" in lower:
            return "profile", q
        if "linkedin.com/company/" in lower:
            return "company", q
        return "keyword", q
    if platform == Platform.X:
        if q.startswith("@") and " " not in q:
            return "username", q.lstrip("@")
        if q.startswith("#") and " " not in q:
            return "hashtag", q.lstrip("#")
        return "search", q
    # Instagram supports username or hashtag; convert multi-word topics into a hashtag slug.
    if q.startswith("@") and " " not in q:
        return "username", q.lstrip("@")
    slug = "".join(ch for ch in q.lstrip("#") if ch.isalnum() or ch == "_")
    return "hashtag", slug or q


def create_unified_search(
    user,
    *,
    query: str,
    platforms: list[str],
    posts_per_platform: int,
    filters: dict[str, Any] | None = None,
) -> SearchBatch:
    """Create a SearchBatch and enqueue parallel jobs across all selected platforms."""
    from .forms import normalize_target

    batch = SearchBatch.objects.create(
        user=user,
        query=query.strip(),
        posts_per_platform=posts_per_platform,
        filters=filters or {},
    )
    skipped: list[str] = []
    created_any = False
    first_error: Exception | None = None

    for platform in platforms:
        input_type, raw_target = _infer_platform_target(platform, query)
        try:
            normalized = normalize_target(platform, input_type, raw_target)
            create_job(
                user,
                JobRequest(
                    platform=platform,
                    input_type=input_type,
                    target=normalized,
                    posts_requested=posts_per_platform,
                    filters=filters or {},
                    search_batch=batch,
                ),
            )
            created_any = True
        except Exception as exc:  # noqa: BLE001 - capture per-platform validation/quota errors
            if first_error is None:
                first_error = exc
            msg = getattr(exc, "message", None) or str(exc)
            skipped.append(f"{Platform(platform).label}: {msg}")

    if not created_any and first_error is not None:
        batch.delete()
        raise first_error
    if skipped:
        batch.skipped_notes = skipped
        batch.save(update_fields=["skipped_notes"])
    return batch
