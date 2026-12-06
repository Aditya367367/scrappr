"""API key management pages (session-authenticated web UI)."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.audit import audit
from apps.accounts.forms import TailwindFormMixin
from apps.accounts.models import AuditLog
from apps.billing.quota import effective_plan

from .models import ApiKey

MAX_KEYS = 10


class ApiKeyForm(TailwindFormMixin, forms.Form):
    name = forms.CharField(
        max_length=100, label="Key name", widget=forms.TextInput(attrs={"placeholder": "e.g. Zapier"})
    )


@login_required
def api_keys(request):
    plan = effective_plan(request.user)
    if not plan.allows_api:
        return render(request, "api/api_keys_locked.html", {"plan": plan})
    form = ApiKeyForm(request.POST or None)
    new_key = None
    keys = ApiKey.objects.filter(user=request.user)
    if request.method == "POST" and form.is_valid():
        if keys.active().count() >= MAX_KEYS:
            form.add_error(None, f"You can have at most {MAX_KEYS} active keys.")
        else:
            key, new_key = ApiKey.generate(request.user, form.cleaned_data["name"])
            audit(request.user, AuditLog.Action.API_KEY_CREATED, target=f"api_key:{key.pk}", prefix=key.prefix)
            form = ApiKeyForm()
    return render(
        request,
        "api/api_keys.html",
        {
            "keys": keys,
            "form": form,
            "new_key": new_key,
            "webhook_secret": request.user.get_webhook_secret(),
        },
    )


@login_required
@require_POST
def revoke_api_key(request, pk: int):
    key = get_object_or_404(ApiKey, pk=pk, user=request.user)
    key.revoke()
    audit(request.user, AuditLog.Action.API_KEY_REVOKED, target=f"api_key:{key.pk}", prefix=key.prefix)
    messages.success(request, f"Key '{key.name}' revoked.")
    return redirect("api_keys")
