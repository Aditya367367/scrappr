from django.contrib import admin, messages

from .models import Post, ScheduledScrape, ScrapeJob
from .tasks import _finish


class PostInline(admin.TabularInline):
    model = Post
    extra = 0
    fields = ["post_id", "author_handle", "likes_count", "posted_at"]
    readonly_fields = ("post_id", "author_handle", "likes_count", "posted_at")
    show_change_link = True
    max_num = 0

    def get_queryset(self, request):
        return super().get_queryset(request).order_by("-id")


@admin.register(ScrapeJob)
class ScrapeJobAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "user",
        "platform",
        "input_type",
        "target",
        "posts_requested",
        "posts_scraped",
        "status",
        "provider",
        "created_at",
        "finished_at",
    ]
    list_filter = ["status", "platform", "input_type", "provider"]
    search_fields = ["target", "user__email", "celery_task_id"]
    raw_id_fields = ["user", "api_key", "scheduled_scrape"]
    readonly_fields = ["created_at", "started_at", "finished_at", "celery_task_id"]
    date_hierarchy = "created_at"
    inlines = [PostInline]
    actions = ["force_fail"]

    @admin.action(description="Force-close selected active jobs (releases unused quota)")
    def force_fail(self, request, queryset):
        count = 0
        for job in queryset.filter(status__in=ScrapeJob.ACTIVE_STATUSES):
            _finish(job, ScrapeJob.Status.FAILED, "Closed by an administrator.")
            count += 1
        messages.success(request, f"Closed {count} job(s).")


@admin.register(Post)
class PostAdmin(admin.ModelAdmin):
    list_display = ["id", "platform", "author_handle", "short_text", "likes_count", "posted_at", "job"]
    list_filter = ["platform", "media_type"]
    search_fields = ["post_id", "author_handle", "author_name", "text"]
    raw_id_fields = ["job"]
    date_hierarchy = "scraped_at"

    @admin.display(description="Text")
    def short_text(self, obj):
        return (obj.text or "")[:80]


@admin.register(ScheduledScrape)
class ScheduledScrapeAdmin(admin.ModelAdmin):
    list_display = ["name", "user", "platform", "target", "frequency", "hour_utc", "is_active", "last_run_at"]
    list_filter = ["frequency", "platform", "is_active"]
    search_fields = ["name", "target", "user__email"]
    raw_id_fields = ["user", "periodic_task"]
