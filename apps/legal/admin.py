from django.contrib import admin, messages
from django.utils import timezone

from .models import DataRemovalRequest
from .services import matching_posts


@admin.register(DataRemovalRequest)
class DataRemovalRequestAdmin(admin.ModelAdmin):
    list_display = [
        "created_at",
        "requester_name",
        "requester_email",
        "profile_url",
        "status",
        "matching_post_count",
        "posts_deleted",
        "handled_at",
    ]
    list_filter = ["status"]
    search_fields = ["requester_email", "requester_name", "profile_url"]
    readonly_fields = ["created_at", "handled_at", "posts_deleted", "matching_post_count"]
    actions = ["delete_posts_and_complete", "mark_rejected"]

    @admin.display(description="Matching posts")
    def matching_post_count(self, obj):
        return matching_posts(obj.profile_url).count()

    @admin.action(description="Delete matching posts and mark completed")
    def delete_posts_and_complete(self, request, queryset):
        total = 0
        for req in queryset:
            deleted, _ = matching_posts(req.profile_url).delete()
            req.posts_deleted += deleted
            req.status = DataRemovalRequest.Status.COMPLETED
            req.handled_at = timezone.now()
            req.save(update_fields=["posts_deleted", "status", "handled_at"])
            total += deleted
        messages.success(request, f"Deleted {total} post(s) across {queryset.count()} request(s).")

    @admin.action(description="Mark rejected")
    def mark_rejected(self, request, queryset):
        queryset.update(status=DataRemovalRequest.Status.REJECTED, handled_at=timezone.now())
