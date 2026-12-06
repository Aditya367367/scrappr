from django.contrib import messages
from django.core.mail import mail_admins
from django.shortcuts import redirect, render
from django_ratelimit.decorators import ratelimit

from .forms import DataRemovalRequestForm


def terms(request):
    return render(request, "legal/terms.html")


def privacy(request):
    return render(request, "legal/privacy.html")


def aup(request):
    return render(request, "legal/aup.html")


@ratelimit(key="ip", rate="5/h", method="POST", block=True)
def data_removal(request):
    form = DataRemovalRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        obj = form.save()
        mail_admins("New data removal request", f"Request #{obj.pk} for {obj.profile_url}", fail_silently=True)
        messages.success(request, "Request received. We will process it and email you within 30 days.")
        return redirect("legal:data_removal")
    return render(request, "legal/data_removal.html", {"form": form})
