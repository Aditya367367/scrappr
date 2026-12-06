from django.conf import settings
from django.utils.module_loading import import_string

from .base import ScraperError, ScraperProvider

PROVIDERS: dict[str, dict[str, str]] = {
    "linkedin": {
        "external": "apps.scrapers.external.LinkedInApifyProvider",
        "inhouse": "apps.scrapers.inhouse.LinkedInInHouseProvider",
        "mock": "apps.scrapers.mock.MockScraperProvider",
    },
    "instagram": {
        "external": "apps.scrapers.external.InstagramApifyProvider",
        "inhouse": "apps.scrapers.inhouse.InstagramInHouseProvider",
        "mock": "apps.scrapers.mock.MockScraperProvider",
    },
    "x": {
        "external": "apps.scrapers.external.XApifyProvider",
        "inhouse": "apps.scrapers.inhouse.XInHouseProvider",
        "mock": "apps.scrapers.mock.MockScraperProvider",
    },
    "website": {
        "inhouse": "apps.scrapers.inhouse.WebsiteInHouseProvider",
        "mock": "apps.scrapers.mock.MockScraperProvider",
    },
}


def get_provider(platform: str) -> ScraperProvider:
    kind = getattr(settings, f"SCRAPER_PROVIDER_{platform.upper()}", "external")
    try:
        path = PROVIDERS[platform][kind]
    except KeyError as exc:
        raise ScraperError(f"No scraper provider '{kind}' for platform '{platform}'") from exc
    cls = import_string(path)
    return cls(platform=platform)
