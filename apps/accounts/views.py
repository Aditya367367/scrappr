from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django_ratelimit.decorators import ratelimit

from .forms import DeleteAccountForm, ProfileForm
from .services import delete_account


def ratelimited(request, exception=None):
    response = render(request, "429.html", status=429)
    return response


@login_required
def settings_view(request):
    form = ProfileForm(request.POST or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Profile updated.")
        return redirect("accounts:settings")
    return render(
        request,
        "accounts/settings.html",
        {"form": form, "delete_form": DeleteAccountForm(user=request.user)},
    )


@login_required
@ratelimit(key="user", rate="5/h", method="POST", block=True)
def delete_account_view(request):
    form = DeleteAccountForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        user = request.user
        logout(request)
        delete_account(user)
        messages.success(request, "Your account and all associated data have been permanently deleted.")
        return redirect("landing")
    return render(request, "accounts/delete_account.html", {"delete_form": form})
