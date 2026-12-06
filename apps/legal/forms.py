from django import forms

from apps.accounts.forms import TailwindFormMixin

from .models import DataRemovalRequest


class DataRemovalRequestForm(TailwindFormMixin, forms.ModelForm):
    confirm = forms.BooleanField(
        label="I confirm I am the person in this profile or authorised to act for them.", required=True
    )

    class Meta:
        model = DataRemovalRequest
        fields = ["requester_name", "requester_email", "profile_url", "reason"]
        labels = {"profile_url": "Profile URL whose posts should be removed"}
        widgets = {"reason": forms.Textarea(attrs={"rows": 4})}
