"""Scraper provider interface.

Every provider yields ``NormalizedPost`` objects. Fields a provider cannot obtain MUST be left as
``None`` (or an empty list for list fields): never guess or invent values.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Platform = Literal["linkedin", "instagram", "x", "website"]
InputType = Literal["profile", "company", "keyword", "username", "hashtag", "search", "url"]

# Which input types each platform supports (also drives the web form).
PLATFORM_INPUT_TYPES: dict[str, list[str]] = {
    "linkedin": ["profile", "company", "keyword"],
    "instagram": ["username", "hashtag"],
    "x": ["username", "hashtag", "search"],
    "website": ["url", "search"],
}


class ScrapeFilters(BaseModel):
    date_from: date | None = None
    date_to: date | None = None
    min_likes: int | None = Field(default=None, ge=0)
    include_reposts: bool = True


class ScrapeInput(BaseModel):
    platform: Platform
    input_type: InputType
    target: str
    filters: ScrapeFilters = Field(default_factory=ScrapeFilters)


class NormalizedPost(BaseModel):
    platform: Platform
    post_id: str
    post_url: str | None = None
    author_name: str | None = None
    author_handle: str | None = None
    author_profile_url: str | None = None
    author_followers: int | None = None
    text: str | None = None
    hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    media_type: str | None = None
    media_urls: list[str] = Field(default_factory=list)
    likes_count: int | None = None
    comments_count: int | None = None
    shares_count: int | None = None
    views_count: int | None = None
    posted_at: datetime | None = None
    is_repost: bool | None = None
    raw_json: dict[str, Any] = Field(default_factory=dict)

    def matches(self, filters: ScrapeFilters) -> bool:
        """Apply user filters. Posts with unknown values are kept unless the filter needs the value."""
        if not filters.include_reposts and self.is_repost:
            return False
        if filters.min_likes is not None and (self.likes_count is None or self.likes_count < filters.min_likes):
            return False
        if self.posted_at is not None:
            posted = self.posted_at.date()
            if filters.date_from and posted < filters.date_from:
                return False
            if filters.date_to and posted > filters.date_to:
                return False
        elif filters.date_from or filters.date_to:
            return False
        return True


class ScraperError(Exception):
    """Permanent failure: the job is marked failed with this message."""


class TransientScraperError(ScraperError):
    """Temporary failure (rate limit, network, provider outage): the task may retry."""


class ScraperProvider(ABC):
    platform: str
    name: str = "base"

    @abstractmethod
    def scrape(self, input: ScrapeInput, limit: int) -> Iterator[NormalizedPost]:  # noqa: A002
        """Yield up to ``limit`` posts for ``input``. May yield fewer if fewer are public."""
        raise NotImplementedError
