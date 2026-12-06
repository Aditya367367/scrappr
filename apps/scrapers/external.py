"""External provider: runs Apify Actors and maps their dataset items to ``NormalizedPost``.

Actor IDs are configured with APIFY_ACTOR_* settings. Different actors use different output
shapes, so mappers read several candidate keys and leave anything absent as ``None``. When you
switch an actor, check its output schema and extend the mapper if needed.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.conf import settings

from .base import NormalizedPost, ScrapeInput, ScraperError, ScraperProvider, TransientScraperError

log = structlog.get_logger(__name__)

HASHTAG_RE = re.compile(r"#(\w+)", re.UNICODE)
MENTION_RE = re.compile(r"@([A-Za-z0-9_.]+)")
URL_RE = re.compile(r"https?://\S+")


# ---------------------------------------------------------------------------- helpers
def dig(data: Any, *paths: str) -> Any:
    """Return the first non-empty value among dotted ``paths`` in nested dicts."""
    for path in paths:
        cur = data
        for part in path.split("."):
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur not in (None, "", [], {}):
            return cur
    return None


def to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None  # actors use -1 for "hidden"


def to_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        ts = value / 1000 if value > 1e12 else value
        return datetime.fromtimestamp(ts, tz=UTC)
    text = str(value).strip()
    for fmt in ("%a %b %d %H:%M:%S %z %Y",):  # X/Twitter legacy format
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def str_list(values: Any, key: str | None = None) -> list[str]:
    out: list[str] = []
    for item in values or []:
        if isinstance(item, Mapping):
            item = item.get(key) if key else None
        if item:
            out.append(str(item).lstrip("#@"))
    return list(dict.fromkeys(out))


def text_entities(text: str | None) -> tuple[list[str], list[str], list[str]]:
    if not text:
        return [], [], []
    return (
        list(dict.fromkeys(HASHTAG_RE.findall(text))),
        list(dict.fromkeys(MENTION_RE.findall(text))),
        list(dict.fromkeys(URL_RE.findall(text))),
    )


def clean_handle(target: str) -> str:
    target = target.strip().rstrip("/")
    if "/" in target:
        target = target.split("/")[-1]
    return target.lstrip("@#")


# ---------------------------------------------------------------------------- provider
class ApifyProvider(ScraperProvider):
    name = "external"

    def __init__(self, platform: str):
        self.platform = platform
        if not settings.APIFY_TOKEN:
            raise ScraperError("APIFY_TOKEN is not configured")
        from apify_client import ApifyClient

        self.client = ApifyClient(settings.APIFY_TOKEN, max_retries=4)

    # Subclasses implement these two.
    def build_run(self, input: ScrapeInput, limit: int) -> tuple[str, dict[str, Any]]:  # noqa: A002
        raise NotImplementedError

    def map_item(self, item: dict[str, Any]) -> NormalizedPost | None:
        raise NotImplementedError

    def scrape(self, input: ScrapeInput, limit: int) -> Iterator[NormalizedPost]:  # noqa: A002
        from apify_client.errors import ApifyApiError

        actor_id, run_input = self.build_run(input, limit)
        # Over-fetch a little when filters may discard items, but cap the bill via max_items.
        filtered = input.filters.min_likes is not None or not input.filters.include_reposts
        max_items = min(limit * (3 if filtered else 1) + 5, settings.MAX_POSTS_PER_JOB * 3)
        log.info("apify_run_start", actor=actor_id, platform=self.platform, limit=limit)
        try:
            run = self.client.actor(actor_id).call(
                run_input=run_input,
                max_items=max_items,
                run_timeout=timedelta(seconds=settings.APIFY_RUN_TIMEOUT_SECS),
                logger=None,
            )
        except ApifyApiError as exc:
            status = getattr(exc, "status_code", None)
            if status in (429, 500, 502, 503, 504):
                raise TransientScraperError(f"Scraping provider temporarily unavailable ({status})") from exc
            raise ScraperError(f"Scraping provider rejected the request: {exc}") from exc

        if run is None:
            raise TransientScraperError("Scraping provider run did not start")
        status = getattr(run, "status", None) or (run.get("status") if isinstance(run, dict) else None)
        dataset_id = getattr(run, "default_dataset_id", None) or (
            run.get("defaultDatasetId") if isinstance(run, dict) else None
        )
        status = getattr(status, "value", status)
        log.info("apify_run_finished", actor=actor_id, status=status)
        if status not in ("SUCCEEDED", "TIMED-OUT", "TIMED_OUT"):
            raise TransientScraperError(f"Scraping provider run ended with status {status}")

        yielded = 0
        seen: set[str] = set()
        if not dataset_id:
            raise TransientScraperError("Scraping provider returned no dataset")
        for item in self.client.dataset(dataset_id).iterate_items(clean=True):
            if item.get("error") or item.get("errorDescription"):
                # Actors push error records for private/non-existent targets.
                if yielded == 0 and not seen:
                    log.warning("apify_item_error", error=item.get("error") or item.get("errorDescription"))
                continue
            post = self.map_item(item)
            if post is None or post.post_id in seen:
                continue
            seen.add(post.post_id)
            if not post.matches(input.filters):
                continue
            yield post
            yielded += 1
            if yielded >= limit:
                break


class XApifyProvider(ApifyProvider):
    def build_run(self, input: ScrapeInput, limit: int):  # noqa: A002
        run_input: dict[str, Any] = {"maxItems": limit, "sort": "Latest"}
        if input.input_type == "username":
            run_input["twitterHandles"] = [clean_handle(input.target)]
        elif input.input_type == "hashtag":
            run_input["searchTerms"] = [f"#{clean_handle(input.target)}"]
        else:
            run_input["searchTerms"] = [input.target.strip()]
        f = input.filters
        if f.date_from:
            run_input["start"] = f.date_from.isoformat()
        if f.date_to:
            run_input["end"] = f.date_to.isoformat()
        if f.min_likes:
            run_input["minimumFavorites"] = f.min_likes
        if not f.include_reposts:
            run_input["includeNativeRetweets"] = False
        return settings.APIFY_ACTOR_X, run_input

    def map_item(self, item):
        post_id = dig(item, "id", "id_str", "tweetId")
        if not post_id:
            return None
        text = dig(item, "fullText", "text", "full_text")
        handle = dig(item, "author.userName", "author.username", "user.screen_name")
        tags, mentions, links = text_entities(text)
        media = dig(item, "extendedEntities.media", "media") or []
        media_urls = [m.get("media_url_https") or m.get("url") for m in media if isinstance(m, Mapping)]
        media_urls = [u for u in media_urls if u]
        media_type = None
        if media and isinstance(media[0], Mapping):
            media_type = media[0].get("type")
        elif text:
            media_type = "text"
        shares = to_int(dig(item, "retweetCount", "retweet_count"))
        return NormalizedPost(
            platform="x",
            post_id=str(post_id),
            post_url=dig(item, "url", "twitterUrl") or (f"https://x.com/{handle}/status/{post_id}" if handle else None),
            author_name=dig(item, "author.name", "user.name"),
            author_handle=handle,
            author_profile_url=dig(item, "author.url") or (f"https://x.com/{handle}" if handle else None),
            author_followers=to_int(dig(item, "author.followers", "user.followers_count")),
            text=text,
            hashtags=str_list(dig(item, "entities.hashtags"), "text") or tags,
            mentions=str_list(dig(item, "entities.user_mentions"), "screen_name") or mentions,
            links=str_list(dig(item, "entities.urls"), "expanded_url") or links,
            media_type=media_type,
            media_urls=media_urls,
            likes_count=to_int(dig(item, "likeCount", "favorite_count")),
            comments_count=to_int(dig(item, "replyCount", "reply_count")),
            shares_count=shares,
            views_count=to_int(dig(item, "viewCount", "views")),
            posted_at=to_datetime(dig(item, "createdAt", "created_at")),
            is_repost=bool(item["isRetweet"]) if "isRetweet" in item else None,
            raw_json=item,
        )


class InstagramApifyProvider(ApifyProvider):
    def build_run(self, input: ScrapeInput, limit: int):  # noqa: A002
        handle = clean_handle(input.target)
        if input.input_type == "hashtag":
            return settings.APIFY_ACTOR_INSTAGRAM_HASHTAG, {
                "hashtags": [handle],
                "resultsLimit": limit,
                "resultsType": "posts",
            }
        run_input: dict[str, Any] = {
            "directUrls": [f"https://www.instagram.com/{handle}/"],
            "resultsType": "posts",
            "resultsLimit": limit,
            "addParentData": False,
        }
        if input.filters.date_from:
            run_input["onlyPostsNewerThan"] = input.filters.date_from.isoformat()
        return settings.APIFY_ACTOR_INSTAGRAM_PROFILE, run_input

    def map_item(self, item):
        post_id = dig(item, "id", "shortCode")
        if not post_id:
            return None
        text = dig(item, "caption")
        tags, mentions, links = text_entities(text)
        media_urls = [u for u in [dig(item, "videoUrl"), dig(item, "displayUrl")] if u]
        for img in item.get("images") or []:
            if isinstance(img, str) and img not in media_urls:
                media_urls.append(img)
        owner = dig(item, "ownerUsername")
        media_type = dig(item, "type")
        return NormalizedPost(
            platform="instagram",
            post_id=str(post_id),
            post_url=dig(item, "url")
            or (f"https://www.instagram.com/p/{item['shortCode']}/" if item.get("shortCode") else None),
            author_name=dig(item, "ownerFullName"),
            author_handle=owner,
            author_profile_url=f"https://www.instagram.com/{owner}/" if owner else None,
            author_followers=to_int(dig(item, "ownerFollowersCount")),
            text=text,
            hashtags=str_list(item.get("hashtags")) or tags,
            mentions=str_list(item.get("mentions")) or mentions,
            links=links,
            media_type=media_type.lower() if isinstance(media_type, str) else None,
            media_urls=media_urls,
            likes_count=to_int(dig(item, "likesCount")),
            comments_count=to_int(dig(item, "commentsCount")),
            shares_count=None,
            views_count=to_int(dig(item, "videoViewCount", "videoPlayCount")),
            posted_at=to_datetime(dig(item, "timestamp")),
            is_repost=None,
            raw_json=item,
        )


class LinkedInApifyProvider(ApifyProvider):
    def build_run(self, input: ScrapeInput, limit: int):  # noqa: A002
        if input.input_type == "keyword":
            run_input: dict[str, Any] = {"searchQueries": [input.target.strip()], "maxPosts": limit}
            return settings.APIFY_ACTOR_LINKEDIN_SEARCH, run_input
        target = input.target.strip()
        if not target.startswith("http"):
            kind = "company" if input.input_type == "company" else "in"
            target = f"https://www.linkedin.com/{kind}/{clean_handle(target)}/"
        run_input = {"targetUrls": [target], "maxPosts": limit}
        if not input.filters.include_reposts:
            run_input["includeReposts"] = False
        return settings.APIFY_ACTOR_LINKEDIN_POSTS, run_input

    def map_item(self, item):
        post_id = dig(item, "id", "urn", "activityUrn", "entityId")
        if not post_id:
            return None
        text = dig(item, "content", "text", "commentary")
        tags, mentions, links = text_entities(text)
        images = dig(item, "postImages", "images") or []
        media_urls = str_list(images, "url") if images and isinstance(images[0], Mapping) else str_list(images)
        video = dig(item, "postVideo.videoUrl", "video.url")
        if video:
            media_urls.append(video)
        media_type = "video" if video else ("image" if media_urls else ("text" if text else None))
        repost_flag = dig(item, "isRepost")
        if repost_flag is None and "repostedBy" in item:
            repost_flag = bool(item.get("repostedBy"))
        return NormalizedPost(
            platform="linkedin",
            post_id=str(post_id),
            post_url=dig(item, "linkedinUrl", "url", "postUrl"),
            author_name=dig(item, "author.name", "authorName"),
            author_handle=dig(item, "author.publicIdentifier", "author.universalName", "authorPublicId"),
            author_profile_url=dig(item, "author.linkedinUrl", "author.url", "authorProfileUrl"),
            author_followers=to_int(dig(item, "author.followersCount", "author.followers")),
            text=text,
            hashtags=tags,
            mentions=mentions,
            links=links,
            media_type=media_type,
            media_urls=media_urls,
            likes_count=to_int(dig(item, "engagement.likes", "numLikes", "likesCount")),
            comments_count=to_int(dig(item, "engagement.comments", "numComments", "commentsCount")),
            shares_count=to_int(dig(item, "engagement.shares", "numShares", "repostsCount")),
            views_count=to_int(dig(item, "engagement.impressions", "numImpressions")),
            posted_at=to_datetime(dig(item, "postedAt.timestamp", "postedAt.date", "postedAt", "postedDate")),
            is_repost=bool(repost_flag) if repost_flag is not None else None,
            raw_json=item,
        )
