from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import AuditLog, User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ["-date_joined"]
    list_display = [
        "email",
        "country",
        "is_email_verified",
        "current_plan",
        "free_tier_eligible",
        "accepted_aup_at",
        "is_staff",
        "date_joined",
    ]
    list_filter = ["is_email_verified", "is_staff", "is_active", "country", "free_tier_eligible"]
    search_fields = ["email", "first_name", "last_name", "gstin"]
    readonly_fields = ["date_joined", "last_login", "accepted_aup_at"]
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Profile", {"fields": ("first_name", "last_name", "country")}),
        ("Billing", {"fields": ("billing_name", "billing_address", "gstin")}),
        ("Compliance", {"fields": ("is_email_verified", "accepted_aup_at", "free_tier_eligible")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Dates", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("email", "password1", "password2")}),)

    @admin.display(description="Plan")
    def current_plan(self, obj: User) -> str:
        from apps.billing.quota import effective_plan

        return effective_plan(obj).name


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ["created_at", "action", "user", "target"]
    list_filter = ["action"]
    search_fields = ["user__email", "target"]
    readonly_fields = ["user", "action", "target", "metadata", "created_at"]
    date_hierarchy = "created_at"

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False
