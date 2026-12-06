from rest_framework.permissions import BasePermission

from apps.billing.quota import effective_plan


class HasApiAccess(BasePermission):
    message = "API access requires a Pro or Business plan."

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not (user and user.is_authenticated and request.auth is not None):
            return False
        return effective_plan(user).allows_api
