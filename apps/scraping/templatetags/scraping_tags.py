import json

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def safe_json(value) -> str:
    """JSON for use inside an HTML attribute (e.g. Alpine x-data). Every quote/angle bracket is
    entity-escaped, so data can never break out of the attribute."""
    return mark_safe(escape(json.dumps(value)))  # noqa: S308 - escaped above


@register.simple_tag(takes_context=True)
def sort_param(context, key: str) -> str:
    current = context.get("sort", "")
    return key if current == f"-{key}" else f"-{key}"


@register.filter
def compact(value):
    if value is None:
        return "—"
    try:
        n = int(value)
    except (TypeError, ValueError):
        return value
    for div, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= div:
            return f"{n / div:.1f}".rstrip("0").rstrip(".") + suffix
    return str(n)
