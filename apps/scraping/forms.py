from __future__ import annotations

import re
from urllib.parse import urlparse

from django import forms
from django.conf import settings
from django.core.validators import MaxValueValidator

from apps.scrapers.base import PLATFORM_INPUT_TYPES

from .models import InputType, Platform, ScheduledScrape

INPUT_HELP = {
    ("linkedin", "profile"): ("https://www.linkedin.com/in/username/", "Public LinkedIn profile URL"),
    ("linkedin", "company"): ("https://www.linkedin.com/company/name/", "Public LinkedIn company page URL"),
    ("linkedin", "keyword"): ("generative ai hiring", "Keyword or phrase"),
    ("instagram", "username"): ("natgeo", "Instagram username (public account)"),
    ("instagram", "hashtag"): ("travelphotography", "Hashtag without #"),
    ("x", "username"): ("nasa", "X username without @"),
    ("x", "hashtag"): ("python", "Hashtag without #"),
    ("x", "search"): ("django lang:en", "Search query"),
    ("website", "url"): ("https://blog.python.org/", "Public website, blog, or news URL"),
    ("website", "search"): ("ai agents", "Keyword or topic to search across public web sources"),
}

USERNAME_RE = {
    "instagram": re.compile(r"^[A-Za-z0-9._]{1,30}$"),
    "x": re.compile(r"^[A-Za-z0-9_]{1,15}$"),
}
HASHTAG_RE = re.compile(r"^\w{1,100}$", re.UNICODE)
PLATFORM_HOSTS = {
    "instagram": {"instagram.com", "www.instagram.com"},
    "x": {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"},
}


def input_type_choices(platform: str) -> list[tuple[str, str]]:
    labels = dict(InputType.choices)
    return [(value, labels[value]) for value in PLATFORM_INPUT_TYPES.get(platform, [])]


def normalize_target(platform: str, input_type: str, raw: str) -> str:
    """Validate and normalise the scrape target. Raises ValidationError."""
    value = (raw or "").strip()
    if not value:
        raise forms.ValidationError("Enter a target.")
    if len(value) > 500:
        raise forms.ValidationError("Target is too long.")

    if platform == "website":
        if input_type == "search":
            if len(value) < 2:
                raise forms.ValidationError("Enter at least 2 characters.")
            return value
        if not value.startswith(("http://", "https://")):
            value = "https://" + value
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise forms.ValidationError("Enter a valid public website URL.")
        from apps.api.net import UnsafeUrl, assert_public_url

        check_url = f"https://{value[7:]}" if parsed.scheme == "http" else value
        try:
            assert_public_url(check_url)
        except UnsafeUrl as exc:
            raise forms.ValidationError(str(exc)) from exc
        return value

    if platform == "linkedin" and input_type in ("profile", "company"):
        if not value.startswith(("http://", "https://")):
            value = "https://" + value
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if not (host == "linkedin.com" or host.endswith(".linkedin.com")):
            raise forms.ValidationError("Enter a linkedin.com URL.")
        segment = "/in/" if input_type == "profile" else "/company/"
        if segment not in parsed.path:
            raise forms.ValidationError(f"The URL should contain {segment}.")
        return f"https://www.linkedin.com{parsed.path.rstrip('/')}/"

    if input_type == "username":
        if value.startswith(("http://", "https://")):
            parsed = urlparse(value)
            if (parsed.hostname or "").lower() not in PLATFORM_HOSTS.get(platform, set()):
                raise forms.ValidationError("That URL is not on the selected platform.")
            value = parsed.path.strip("/").split("/")[0]
        value = value.lstrip("@")
        if not USERNAME_RE[platform].match(value):
            raise forms.ValidationError("Enter a valid username.")
        return value

    if input_type == "hashtag":
        value = value.lstrip("#")
        if not HASHTAG_RE.match(value):
            raise forms.ValidationError("Enter a single hashtag (letters, numbers, underscores).")
        return value

    # keyword / search
    if len(value) < 2:
        raise forms.ValidationError("Enter at least 2 characters.")
    return value


class _ScrapeFieldsMixin(forms.Form):
    platform = forms.ChoiceField(choices=Platform.choices, widget=forms.HiddenInput)
    input_type = forms.ChoiceField(choices=InputType.choices)
    target = forms.CharField(max_length=500)
    date_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    min_likes = forms.IntegerField(required=False, min_value=0, label="Minimum likes")
    include_reposts = forms.BooleanField(required=False, initial=True, label="Include reposts / retweets")

    def _setup_input_types(self) -> None:
        platform = self.data.get("platform") or self.initial.get("platform") or "linkedin"
        if platform not in PLATFORM_INPUT_TYPES:
            platform = "linkedin"
        self.platform_value = platform
        self.fields["input_type"].choices = input_type_choices(platform)  # type: ignore[attr-defined]

    def clean(self):
        cleaned = super().clean()
        platform, input_type = cleaned.get("platform"), cleaned.get("input_type")
        if platform and input_type:
            if input_type not in PLATFORM_INPUT_TYPES[platform]:
                self.add_error("input_type", "Not available for this platform.")
            elif "target" in cleaned:
                try:
                    cleaned["target"] = normalize_target(platform, input_type, cleaned["target"])
                except forms.ValidationError as exc:
                    self.add_error("target", exc)
        if cleaned.get("date_from") and cleaned.get("date_to") and cleaned["date_from"] > cleaned["date_to"]:
            self.add_error("date_to", "End date must be after the start date.")
        return cleaned

    def filters(self) -> dict:
        c = self.cleaned_data
        return {
            "date_from": c["date_from"].isoformat() if c.get("date_from") else None,
            "date_to": c["date_to"].isoformat() if c.get("date_to") else None,
            "min_likes": c.get("min_likes"),
            "include_reposts": bool(c.get("include_reposts")),
        }


class NewScrapeForm(_ScrapeFieldsMixin):
    posts_requested = forms.IntegerField(min_value=1, label="Number of posts")
    accept_aup = forms.BooleanField(
        required=False,
        label="I will use scraped data lawfully, in line with the platforms' terms and privacy laws "
        "(DPDP Act 2023, GDPR) and Rachayitha's Acceptable Use Policy.",
    )

    def __init__(self, *args, user, remaining: int, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.remaining = remaining
        self._setup_input_types()
        max_posts = settings.MAX_POSTS_PER_JOB
        self.fields["posts_requested"].validators.append(MaxValueValidator(max_posts))
        self.fields["posts_requested"].widget.attrs.update({"max": max_posts, "min": 1})
        self.fields["posts_requested"].initial = min(max(remaining, 1), 25)
        if user.has_accepted_aup:
            del self.fields["accept_aup"]
        else:
            self.fields["accept_aup"].required = True


class ScheduledScrapeForm(_ScrapeFieldsMixin, forms.ModelForm):
    class Meta:
        model = ScheduledScrape
        fields = ["name", "platform", "input_type", "target", "posts_requested", "frequency", "hour_utc"]
        labels = {"posts_requested": "Posts per run", "hour_utc": "Hour (UTC)"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._setup_input_types()
        self.fields["hour_utc"].widget = forms.NumberInput(attrs={"min": 0, "max": 23})
        self.fields["posts_requested"].widget.attrs.update({"min": 1, "max": settings.MAX_POSTS_PER_JOB})

    def clean_hour_utc(self) -> int:
        hour = self.cleaned_data["hour_utc"]
        if not 0 <= hour <= 23:
            raise forms.ValidationError("Hour must be between 0 and 23.")
        return hour

    def clean_posts_requested(self) -> int:
        value = self.cleaned_data["posts_requested"]
        if not 1 <= value <= settings.MAX_POSTS_PER_JOB:
            raise forms.ValidationError(f"Choose between 1 and {settings.MAX_POSTS_PER_JOB}.")
        return value

    def save(self, commit: bool = True):
        instance = super().save(commit=False)
        instance.filters = self.filters()
        if commit:
            instance.save()
        return instance


class UnifiedSearchForm(forms.Form):
    query = forms.CharField(max_length=500, label="Search query or URL")
    platforms = forms.MultipleChoiceField(
        choices=Platform.choices,
        widget=forms.CheckboxSelectMultiple,
        initial=[Platform.WEBSITE, Platform.X, Platform.LINKEDIN, Platform.INSTAGRAM],
    )
    posts_per_platform = forms.IntegerField(min_value=1, initial=10, label="Posts per platform")
    date_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    min_likes = forms.IntegerField(required=False, min_value=0, label="Minimum likes")
    include_reposts = forms.BooleanField(required=False, initial=True, label="Include reposts / retweets")
    accept_aup = forms.BooleanField(
        required=False,
        label="I will use scraped data lawfully, in line with the platforms' terms and privacy laws "
        "(DPDP Act 2023, GDPR) and Rachayitha's Acceptable Use Policy.",
    )

    def __init__(self, *args, user, remaining: int, **kwargs):
        super().__init__(*args, **kwargs)
        max_posts = min(settings.MAX_POSTS_PER_JOB, 100)
        self.fields["posts_per_platform"].validators.append(MaxValueValidator(max_posts))
        self.fields["posts_per_platform"].widget.attrs.update({"max": max_posts, "min": 1})
        self.fields["posts_per_platform"].initial = min(max(remaining, 1), 15)
        if user.has_accepted_aup:
            del self.fields["accept_aup"]
        else:
            self.fields["accept_aup"].required = True

    def clean_query(self) -> str:
        value = (self.cleaned_data.get("query") or "").strip()
        if len(value) < 2:
            raise forms.ValidationError("Enter at least 2 characters.")
        return value

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("date_from") and cleaned.get("date_to") and cleaned["date_from"] > cleaned["date_to"]:
            self.add_error("date_to", "End date must be after the start date.")
        return cleaned

    def filters(self) -> dict:
        c = self.cleaned_data
        return {
            "date_from": c["date_from"].isoformat() if c.get("date_from") else None,
            "date_to": c["date_to"].isoformat() if c.get("date_to") else None,
            "min_likes": c.get("min_likes"),
            "include_reposts": bool(c.get("include_reposts")),
        }
