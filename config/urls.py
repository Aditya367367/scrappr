from allauth.account import views as allauth_views
from django.conf import settings
from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path
from django.views.generic import TemplateView
from django_ratelimit.decorators import ratelimit

from apps.api import web_views as api_web_views
from apps.dashboard.views import admin_metrics, landing

admin.site.site_header = "Rachayitha admin"
admin.site.site_title = "Rachayitha admin"
admin.site.index_template = "admin/custom_index.html"


def healthz(request):
    return HttpResponse("ok")


# Per-IP rate limits on auth endpoints (on top of allauth's own ACCOUNT_RATE_LIMITS).
auth_overrides = [
    path(
        "accounts/signup/",
        ratelimit(key="ip", rate="10/h", method="POST", block=True)(allauth_views.SignupView.as_view()),
        name="account_signup",
    ),
    path(
        "accounts/login/",
        ratelimit(key="ip", rate="20/m", method="POST", block=True)(allauth_views.LoginView.as_view()),
        name="account_login",
    ),
    path(
        "accounts/password/reset/",
        ratelimit(key="ip", rate="5/h", method="POST", block=True)(allauth_views.PasswordResetView.as_view()),
        name="account_reset_password",
    ),
]

urlpatterns = [
    path("", landing, name="landing"),
    path("healthz/", healthz, name="healthz"),
    path("admin/metrics/", admin.site.admin_view(admin_metrics), name="admin_metrics"),
    path("admin/", admin.site.urls),
    *auth_overrides,
    path("accounts/", include("allauth.urls")),
    path("settings/", include("apps.accounts.urls")),
    path("dashboard/", include("apps.dashboard.urls")),
    path("jobs/", include("apps.scraping.urls")),
    path("billing/", include("apps.billing.urls")),
    path("api-keys/", api_web_views.api_keys, name="api_keys"),
    path("api-keys/<int:pk>/revoke/", api_web_views.revoke_api_key, name="api_key_revoke"),
    path("api/", include("apps.api.urls")),
    path("legal/", include("apps.legal.urls")),
    path("robots.txt", TemplateView.as_view(template_name="robots.txt", content_type="text/plain")),
]

if settings.DEBUG:
    from django.conf.urls.static import static

    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
