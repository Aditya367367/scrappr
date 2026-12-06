"""Deterministic fake provider for tests and local development (SCRAPER_PROVIDER_*=mock).

It never touches the network. Do not enable it in production.
"""

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from .base import NormalizedPost, ScrapeInput, ScraperError, ScraperProvider


class MockScraperProvider(ScraperProvider):
    name = "mock"
    # Class-level knobs so tests can simulate scarce results or failures.
    available: int | None = None
    fail_with: Exception | None = None

    def __init__(self, platform: str = "x"):
        self.platform = platform

    def scrape(self, input: ScrapeInput, limit: int) -> Iterator[NormalizedPost]:  # noqa: A002
        if self.fail_with is not None:
            raise self.fail_with
        if input.target.strip().lower() == "fail":
            raise ScraperError("Target could not be scraped (mock failure)")
        total = limit if self.available is None else min(limit, self.available)
        seed = hashlib.sha256(f"{input.platform}:{input.target}".encode()).hexdigest()[:8]
        now = datetime.now(UTC)
        handle = input.target.lstrip("@#").split("/")[-1] or "example"
        for i in range(total):
            yield NormalizedPost(
                platform=input.platform,
                post_id=f"{seed}-{i}",
                post_url=f"https://example.com/{input.platform}/{handle}/{seed}-{i}",
                author_name=f"Mock {handle}",
                author_handle=handle,
                author_profile_url=f"https://example.com/{input.platform}/{handle}",
                author_followers=None,
                text=f"Mock post #{i} about #{handle} by @{handle}",
                hashtags=[handle],
                mentions=[handle],
                links=[],
                media_type="text",
                media_urls=[],
                likes_count=i * 3,
                comments_count=i,
                shares_count=None,
                views_count=None,
                posted_at=now - timedelta(hours=i),
                is_repost=(i % 7 == 6),
                raw_json={"mock": True, "index": i},
            )
