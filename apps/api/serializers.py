from __future__ import annotations

from django.conf import settings
from rest_framework import serializers

from apps.scrapers.base import PLATFORM_INPUT_TYPES
from apps.scraping.forms import normalize_target
from apps.scraping.models import InputType, Platform, Post, ScrapeJob

from .net import UnsafeUrl, assert_public_url


class FiltersSerializer(serializers.Serializer):
    date_from = serializers.DateField(required=False, allow_null=True)
    date_to = serializers.DateField(required=False, allow_null=True)
    min_likes = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    include_reposts = serializers.BooleanField(required=False, default=True)


class ScrapeJobSerializer(serializers.ModelSerializer):
    progress_percent = serializers.IntegerField(read_only=True)

    class Meta:
        model = ScrapeJob
        fields = [
            "id",
            "platform",
            "input_type",
            "target",
            "filters",
            "posts_requested",
            "posts_scraped",
            "status",
            "error_message",
            "progress_percent",
            "webhook_url",
            "created_at",
            "started_at",
            "finished_at",
        ]
        read_only_fields = fields


class CreateJobSerializer(serializers.Serializer):
    platform = serializers.ChoiceField(choices=Platform.choices)
    input_type = serializers.ChoiceField(choices=InputType.choices)
    target = serializers.CharField(max_length=500)
    posts_requested = serializers.IntegerField(min_value=1, max_value=settings.MAX_POSTS_PER_JOB)
    filters = FiltersSerializer(required=False)
    webhook_url = serializers.URLField(required=False, allow_blank=True, max_length=500)

    def validate_webhook_url(self, value: str) -> str:
        if value:
            try:
                assert_public_url(value)
            except UnsafeUrl as exc:
                raise serializers.ValidationError(str(exc)) from exc
        return value

    def validate(self, attrs):
        platform, input_type = attrs["platform"], attrs["input_type"]
        if input_type not in PLATFORM_INPUT_TYPES[platform]:
            raise serializers.ValidationError(
                {"input_type": f"Must be one of {PLATFORM_INPUT_TYPES[platform]} for {platform}."}
            )
        from django import forms

        try:
            attrs["target"] = normalize_target(platform, input_type, attrs["target"])
        except forms.ValidationError as exc:
            raise serializers.ValidationError({"target": exc.messages}) from exc
        filters = attrs.get("filters") or {}
        if filters.get("date_from") and filters.get("date_to") and filters["date_from"] > filters["date_to"]:
            raise serializers.ValidationError({"filters": "date_from must be before date_to."})
        attrs["filters"] = {
            "date_from": filters["date_from"].isoformat() if filters.get("date_from") else None,
            "date_to": filters["date_to"].isoformat() if filters.get("date_to") else None,
            "min_likes": filters.get("min_likes"),
            "include_reposts": filters.get("include_reposts", True),
        }
        return attrs


class PostSerializer(serializers.ModelSerializer):
    class Meta:
        model = Post
        fields = Post.EXPORT_FIELDS
