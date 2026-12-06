import re

from django import forms

from .models import User

GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


class TailwindFormMixin:
    """Adds the shared Tailwind classes to every widget."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, (forms.CheckboxInput, forms.RadioSelect, forms.CheckboxSelectMultiple)):
                widget.attrs.setdefault("class", "rounded border-slate-300 text-brand-600")
            else:
                widget.attrs.setdefault("class", "input")


class ProfileForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ["first_name", "last_name", "country", "billing_name", "billing_address", "gstin"]
        widgets = {"billing_address": forms.Textarea(attrs={"rows": 3})}
        help_texts = {"gstin": "Optional. Indian businesses can add a GSTIN to appear on invoices."}

    def clean_country(self) -> str:
        country = self.cleaned_data["country"].strip().upper()
        if country and not re.fullmatch(r"[A-Z]{2}", country):
            raise forms.ValidationError("Use a two-letter country code, e.g. IN or US.")
        return country

    def clean_gstin(self) -> str:
        gstin = self.cleaned_data["gstin"].strip().upper()
        if gstin and not GSTIN_RE.match(gstin):
            raise forms.ValidationError("Enter a valid 15-character GSTIN.")
        return gstin


class DeleteAccountForm(TailwindFormMixin, forms.Form):
    confirm_email = forms.EmailField(label="Type your email address to confirm")

    def __init__(self, *args, user: User, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_confirm_email(self) -> str:
        value = self.cleaned_data["confirm_email"].strip().lower()
        if value != self.user.email.lower():
            raise forms.ValidationError("The email address does not match your account.")
        return value
