from urllib.parse import urlparse

from django.db.models import Q

from apps.scraping.models import Post

HOST_PLATFORMS = {
    "linkedin.com": "linkedin",
    "instagram.com": "instagram",
    "x.com": "x",
    "twitter.com": "x",
}


def platform_from_url(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    for domain, platform in HOST_PLATFORMS.items():
        if host == domain or host.endswith("." + domain):
            return platform
    return None


def handle_from_profile_url(url: str) -> str:
    path = urlparse(url).path.strip("/").split("/")
    # linkedin.com/in/<handle>, linkedin.com/company/<handle>, instagram.com/<handle>, x.com/<handle>
    if path and path[0] in ("in", "company") and len(path) > 1:
        return path[1]
    return path[0] if path and path[0] else ""


def matching_posts(profile_url: str):
    """Posts authored by the profile in a removal request, on that profile's platform only."""
    url = profile_url.rstrip("/")
    q = Q(author_profile_url__istartswith=url)
    handle = handle_from_profile_url(profile_url)
    platform = platform_from_url(profile_url)
    if handle and platform:
        q |= Q(platform=platform, author_handle__iexact=handle)
    return Post.objects.filter(q)
