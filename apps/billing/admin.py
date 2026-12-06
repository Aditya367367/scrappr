from django.contrib import admin, messages

from .models import FreeTierClaim, Invoice, Plan, Subscription, UsageLedger, WebhookEvent
from .tasks import process_webhook_event


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "slug",
        "monthly_post_limit",
        "price_inr",
        "price_usd",
        "allows_api",
        "allows_scheduling",
        "max_concurrent_jobs",
        "retention_days",
        "queue",
        "is_public",
    ]
    list_editable = ["is_public"]
    prepopulated_fields = {"slug": ["name"]}
    fieldsets = (
        (None, {"fields": ("name", "slug", "description", "sort_order", "is_public")}),
        (
            "Limits",
            {
                "fields": (
                    "monthly_post_limit",
                    "max_concurrent_jobs",
                    "retention_days",
                    "export_formats",
                    "allows_api",
                    "allows_scheduling",
                    "queue",
                )
            },
        ),
        ("Pricing", {"fields": ("price_inr", "price_inr_yearly", "price_usd", "price_usd_yearly")}),
        (
            "Provider IDs",
            {"fields": ("razorpay_plan_id", "razorpay_plan_id_yearly", "stripe_price_id", "stripe_price_id_yearly")},
        ),
    )


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = [
        "user",
        "plan",
        "provider",
        "interval",
        "status",
        "cancel_at_period_end",
        "current_period_end",
        "grace_until",
    ]
    list_filter = ["status", "provider", "plan", "interval"]
    search_fields = ["user__email", "provider_subscription_id", "provider_customer_id"]
    raw_id_fields = ["user"]
    readonly_fields = ["created_at", "updated_at"]


@admin.register(UsageLedger)
class UsageLedgerAdmin(admin.ModelAdmin):
    list_display = ["created_at", "user", "job", "reserved", "count", "free_tier", "settled_at"]
    list_filter = ["free_tier"]
    search_fields = ["user__email"]
    raw_id_fields = ["user", "job"]
    date_hierarchy = "created_at"


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    list_display = ["received_at", "provider", "type", "event_id", "processed_at", "has_error"]
    list_filter = ["provider", "type"]
    search_fields = ["event_id"]
    readonly_fields = ["provider", "event_id", "type", "payload", "received_at", "processed_at", "error"]
    actions = ["reprocess"]

    @admin.display(boolean=True)
    def has_error(self, obj):
        return bool(obj.error)

    @admin.action(description="Re-process selected events")
    def reprocess(self, request, queryset):
        for event in queryset:
            event.processed_at = None
            event.save(update_fields=["processed_at"])
            process_webhook_event.delay(event.pk)
        messages.success(request, f"Queued {queryset.count()} event(s).")


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ["number", "user", "plan_name", "currency", "amount_total", "issued_at"]
    list_filter = ["currency", "provider"]
    search_fields = ["number", "user__email", "provider_invoice_id", "customer_gstin"]
    raw_id_fields = ["user"]


admin.site.register(FreeTierClaim)
