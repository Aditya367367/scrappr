from __future__ import annotations

import json

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone


class Platform(models.TextChoices):
    LINKEDIN = "linkedin", "LinkedIn"
    INSTAGRAM = "instagram", "Instagram"
    X = "x", "X (Twitter)"
    WEBSITE = "website", "Website"


class InputType(models.TextChoices):
    PROFILE = "profile", "Profile URL"
    COMPANY = "company", "Company page URL"
    KEYWORD = "keyword", "Keyword"
    USERNAME = "username", "Username"
    HASHTAG = "hashtag", "Hashtag"
    SEARCH = "search", "Search query"
    URL = "url", "Website URL"


class SearchBatch(models.Model):
    """Groups parallel ScrapeJobs started from a single unified multi-platform search."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="search_batches")
    query = models.CharField(max_length=500)
    posts_per_platform = models.PositiveIntegerField(default=10)
    filters = models.JSONField(default=dict, blank=True)
    skipped_notes = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Search #{self.pk}: {self.query[:40]}"

    def get_absolute_url(self) -> str:
        return reverse("scraping:search_detail", args=[self.pk])

    @property
    def has_active_jobs(self) -> bool:
        return self.jobs.filter(status__in=ScrapeJob.ACTIVE_STATUSES).exists()


class ScrapeJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"

    ACTIVE_STATUSES = (Status.QUEUED, Status.RUNNING)
    TERMINAL_STATUSES = (Status.COMPLETED, Status.PARTIAL, Status.FAILED)

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scrape_jobs")
    platform = models.CharField(max_length=20, choices=Platform.choices)
    input_type = models.CharField(max_length=20, choices=InputType.choices)
    target = models.CharField(max_length=500)
    filters = models.JSONField(default=dict, blank=True)
    posts_requested = models.PositiveIntegerField()
    posts_scraped = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED, db_index=True)
    error_message = models.TextField(blank=True)
    celery_task_id = models.CharField(max_length=255, blank=True)
    provider = models.CharField(max_length=20, blank=True)
    webhook_url = models.URLField(max_length=500, blank=True)
    api_key = models.ForeignKey("api.ApiKey", null=True, blank=True, on_delete=models.SET_NULL, related_name="jobs")
    scheduled_scrape = models.ForeignKey(
        "scraping.ScheduledScrape", null=True, blank=True, on_delete=models.SET_NULL, related_name="runs"
    )
    search_batch = models.ForeignKey(
        SearchBatch, null=True, blank=True, on_delete=models.SET_NULL, related_name="jobs"
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "created_at"]),
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"#{self.pk} {self.get_platform_display()} {self.target}"

    def get_absolute_url(self) -> str:
        return reverse("scraping:job_detail", args=[self.pk])

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES

    @property
    def progress_percent(self) -> int:
        if self.status in self.TERMINAL_STATUSES:
            return 100
        if not self.posts_requested:
            return 0
        return min(100, round(self.posts_scraped * 100 / self.posts_requested))

    @property
    def duration(self):
        if self.started_at and self.finished_at:
            return self.finished_at - self.started_at
        return None


class Post(models.Model):
    job = models.ForeignKey(ScrapeJob, on_delete=models.CASCADE, related_name="posts")
    platform = models.CharField(max_length=20, choices=Platform.choices)
    post_id = models.CharField(max_length=255)
    post_url = models.URLField(max_length=1000, null=True, blank=True)
    author_name = models.CharField(max_length=255, null=True, blank=True)
    author_handle = models.CharField(max_length=255, null=True, blank=True)
    author_profile_url = models.URLField(max_length=1000, null=True, blank=True)
    author_followers = models.BigIntegerField(null=True, blank=True)
    text = models.TextField(null=True, blank=True)
    hashtags = ArrayField(models.CharField(max_length=255), default=list, blank=True)
    mentions = ArrayField(models.CharField(max_length=255), default=list, blank=True)
    links = ArrayField(models.TextField(), default=list, blank=True)
    media_type = models.CharField(max_length=40, null=True, blank=True)
    media_urls = ArrayField(models.TextField(), default=list, blank=True)
    likes_count = models.BigIntegerField(null=True, blank=True)
    comments_count = models.BigIntegerField(null=True, blank=True)
    shares_count = models.BigIntegerField(null=True, blank=True)
    views_count = models.BigIntegerField(null=True, blank=True)
    is_repost = models.BooleanField(null=True, blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    scraped_at = models.DateTimeField(default=timezone.now, db_index=True)
    raw_json = models.JSONField(default=dict, blank=True)

    EXPORT_FIELDS = [
        "platform",
        "post_id",
        "post_url",
        "author_name",
        "author_handle",
        "author_profile_url",
        "author_followers",
        "text",
        "hashtags",
        "mentions",
        "links",
        "media_type",
        "media_urls",
        "likes_count",
        "comments_count",
        "shares_count",
        "views_count",
        "is_repost",
        "posted_at",
        "scraped_at",
    ]

    class Meta:
        ordering = ["-posted_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["job", "platform", "post_id"], name="uniq_post_per_job"),
        ]
        indexes = [models.Index(fields=["platform", "post_id"])]

    def __str__(self) -> str:
        return f"{self.platform}:{self.post_id}"

    def export_row(self) -> dict:
        row = {}
        for field in self.EXPORT_FIELDS:
            value = getattr(self, field)
            if hasattr(value, "isoformat"):
                value = value.isoformat()
            row[field] = value
        return row


class ScheduledScrape(models.Model):
    class Frequency(models.TextChoices):
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scheduled_scrapes")
    name = models.CharField(max_length=100)
    platform = models.CharField(max_length=20, choices=Platform.choices)
    input_type = models.CharField(max_length=20, choices=InputType.choices)
    target = models.CharField(max_length=500)
    filters = models.JSONField(default=dict, blank=True)
    posts_requested = models.PositiveIntegerField()
    frequency = models.CharField(max_length=10, choices=Frequency.choices, default=Frequency.DAILY)
    hour_utc = models.PositiveSmallIntegerField(default=6)
    is_active = models.BooleanField(default=True)
    periodic_task = models.OneToOneField(
        "django_celery_beat.PeriodicTask", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    last_run_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.name} ({self.frequency})"

    def sync_periodic_task(self) -> None:
        """Create or update the django-celery-beat PeriodicTask that triggers this schedule."""
        from django_celery_beat.models import CrontabSchedule, PeriodicTask

        crontab, _ = CrontabSchedule.objects.get_or_create(
            minute=str(self.pk % 60),
            hour=str(self.hour_utc),
            day_of_week="*" if self.frequency == self.Frequency.DAILY else "1",
            day_of_month="*",
            month_of_year="*",
            timezone="UTC",
        )
        defaults = {
            "crontab": crontab,
            "interval": None,
            "task": "apps.scraping.tasks.run_scheduled_scrape",
            "args": json.dumps([self.pk]),
            "enabled": self.is_active,
            "queue": "default",
            "description": f"Scheduled scrape #{self.pk} for user {self.user_id}",
        }
        with transaction.atomic():
            if self.periodic_task_id:
                PeriodicTask.objects.filter(pk=self.periodic_task_id).update(**defaults)
                PeriodicTask.objects.get(pk=self.periodic_task_id).save()  # bump beat's change marker
            else:
                task = PeriodicTask.objects.create(name=f"scheduled-scrape-{self.pk}", **defaults)
                ScheduledScrape.objects.filter(pk=self.pk).update(periodic_task=task)
                self.periodic_task = task

    def delete(self, *args, **kwargs):
        task = self.periodic_task
        result = super().delete(*args, **kwargs)
        if task is not None:
            task.delete()
        return result
