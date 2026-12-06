"""In-house provider: Playwright (headless Chromium) driven by Crawlee.

Scope and rules:
* Only pages that are visible to a logged-out visitor are fetched. No credentials, cookies or
  session tokens are ever used, and login walls are treated as "no public data" (never bypassed).
* robots.txt is respected.
* Data is read from structured metadata the page publishes for anyone (JSON-LD
  ``SocialMediaPosting`` / ``DiscussionForumPosting`` objects). Anything not present is left as
  ``None``.
* Keyword / hashtag / search inputs need logged-in search on all three platforms, so they are not
  supported here; use the external provider for those.

Most profile pages on these platforms are login-walled for anonymous visitors, so this provider
often returns fewer posts than requested (the job ends as "partial"). It exists so the product
can move off a third-party provider for the targets where public data is available.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import random
import re
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

import requests
import structlog
from django.conf import settings

from .base import NormalizedPost, ScrapeInput, ScraperError, ScraperProvider, TransientScraperError
from .external import clean_handle, dig, text_entities, to_datetime, to_int

log = structlog.get_logger(__name__)

POST_TYPES = {"SocialMediaPosting", "DiscussionForumPosting", "BlogPosting", "Article", "NewsArticle"}
LOGIN_WALL_MARKERS = ("authwall", "/login", "accounts/login", "i/flow/login", "signup")


def _walk_jsonld(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, list):
        for child in node:
            yield from _walk_jsonld(child)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(t in POST_TYPES for t in types):
            yield node
        for key in ("@graph", "hasPart", "mainEntity", "itemListElement", "item"):
            if key in node:
                yield from _walk_jsonld(node[key])


def _interaction(node: dict[str, Any], kind: str) -> int | None:
    stats = node.get("interactionStatistic") or []
    if isinstance(stats, dict):
        stats = [stats]
    for stat in stats:
        itype = str(dig(stat, "interactionType.@type", "interactionType") or "")
        if kind.lower() in itype.lower():
            return to_int(stat.get("userInteractionCount"))
    return None


def jsonld_to_post(platform: str, node: dict[str, Any], page_url: str) -> NormalizedPost | None:
    url = node.get("url") or node.get("@id") or None
    post_id = node.get("identifier") or url
    if isinstance(post_id, dict):
        post_id = post_id.get("value")
    if not post_id:
        return None
    text = node.get("articleBody") or node.get("text") or node.get("headline")
    author = node.get("author") or {}
    if isinstance(author, list):
        author = author[0] if author else {}
    image = node.get("image") or []
    images = image if isinstance(image, list) else [image]
    media_urls = [i if isinstance(i, str) else i.get("url") for i in images]
    media_urls = [m for m in media_urls if m]
    video = dig(node, "video.contentUrl")
    if video:
        media_urls.append(video)
    tags, mentions, links = text_entities(text)
    return NormalizedPost(
        platform=platform,  # type: ignore[arg-type]
        post_id=str(post_id),
        post_url=url or page_url,
        author_name=author.get("name") if isinstance(author, dict) else None,
        author_handle=(author.get("alternateName") or None) if isinstance(author, dict) else None,
        author_profile_url=(author.get("url") or None) if isinstance(author, dict) else None,
        author_followers=None,
        text=text,
        hashtags=tags,
        mentions=mentions,
        links=links,
        media_type="video" if video else ("image" if media_urls else ("text" if text else None)),
        media_urls=media_urls,
        likes_count=_interaction(node, "Like"),
        comments_count=to_int(node.get("commentCount")) or _interaction(node, "Comment"),
        shares_count=_interaction(node, "Share"),
        views_count=_interaction(node, "Watch"),
        posted_at=to_datetime(node.get("datePublished") or node.get("dateCreated")),
        is_repost=None,
        raw_json=node,
    )


class InHouseProvider(ScraperProvider):
    name = "inhouse"
    supported_input_types: tuple[str, ...] = ()

    def __init__(self, platform: str):
        self.platform = platform

    def start_urls(self, input: ScrapeInput) -> list[str]:  # noqa: A002
        raise NotImplementedError

    def scrape(self, input: ScrapeInput, limit: int) -> Iterator[NormalizedPost]:  # noqa: A002
        if input.input_type not in self.supported_input_types:
            raise ScraperError(
                f"The in-house scraper cannot handle {input.input_type} targets on {self.platform}; "
                "they require a logged-in session. Switch SCRAPER_PROVIDER_"
                f"{self.platform.upper()} to 'external'."
            )
        urls = self.start_urls(input)
        posts = self._with_backoff(lambda: asyncio.run(self._crawl(urls, limit * 2)))
        yielded = 0
        for post in posts:
            if not post.matches(input.filters):
                continue
            yield post
            yielded += 1
            if yielded >= limit:
                break

    def _with_backoff(self, fn):
        attempts = max(1, settings.INHOUSE_MAX_RETRIES)
        for attempt in range(attempts):
            try:
                return fn()
            except TransientScraperError:
                if attempt == attempts - 1:
                    raise
                delay = min(60, 2**attempt * 2) + random.uniform(0, 1)
                log.warning("inhouse_retry", attempt=attempt + 1, delay=round(delay, 1))
                time.sleep(delay)
        return []

    async def _crawl(self, urls: list[str], max_posts: int) -> list[NormalizedPost]:
        from crawlee import ConcurrencySettings
        from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext
        from crawlee.proxy_configuration import ProxyConfiguration
        from crawlee.storage_clients import MemoryStorageClient
        from crawlee.storages import RequestQueue

        collected: dict[str, NormalizedPost] = {}
        state = {"pages": 0, "login_walled": 0}
        proxy = ProxyConfiguration(proxy_urls=settings.INHOUSE_PROXY_URLS) if settings.INHOUSE_PROXY_URLS else None
        storage = MemoryStorageClient()
        # Use an isolated RequestQueue per crawl so Celery prefork workers never skip re-scraped URLs.
        request_queue = await RequestQueue.open(name=f"crawl-{uuid.uuid4().hex}", storage_client=storage)
        crawler = PlaywrightCrawler(
            headless=settings.INHOUSE_HEADLESS,
            browser_type="chromium",
            max_request_retries=settings.INHOUSE_MAX_RETRIES,
            max_requests_per_crawl=len(urls) * 3,
            concurrency_settings=ConcurrencySettings(max_concurrency=settings.INHOUSE_MAX_CONCURRENCY),
            proxy_configuration=proxy,
            storage_client=storage,
            request_manager=request_queue,
            respect_robots_txt_file=True,
            request_handler_timeout=timedelta(seconds=90),
            configure_logging=False,
        )
        platform = self.platform

        @crawler.router.default_handler
        async def handle(context: PlaywrightCrawlingContext) -> None:
            page = context.page
            state["pages"] += 1
            if any(marker in page.url for marker in LOGIN_WALL_MARKERS):
                state["login_walled"] += 1
                log.info("inhouse_login_wall", url=page.url)
                return
            await page.wait_for_load_state("domcontentloaded")
            scripts = await page.locator('script[type="application/ld+json"]').all_text_contents()
            if platform == "website":
                dom_posts = await _extract_website_posts(page, page.url, max_posts - len(collected))
                for post in dom_posts:
                    if post.post_id not in collected:
                        collected[post.post_id] = post
                        if len(collected) >= max_posts:
                            return
            if len(collected) < max_posts and (platform != "website" or len(collected) == 0):
                for raw in scripts:
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    for node in _walk_jsonld(data):
                        post = jsonld_to_post(platform, node, page.url)
                        if post and post.post_id not in collected:
                            collected[post.post_id] = post
                            if len(collected) >= max_posts:
                                return

        try:
            await crawler.run(urls)
        except Exception as exc:  # noqa: BLE001 - browser/network failures are retryable
            raise TransientScraperError(f"Browser crawl failed: {exc}") from exc
        finally:
            await request_queue.drop()
        if state["pages"] == 0:
            raise ScraperError(
                "Target URL could not be loaded (disallowed by robots.txt or unreachable anonymously). "
                "For protected social platforms, configure the 'external' Apify provider, or use the Website platform."
            )
        log.info("inhouse_crawl_done", pages=state["pages"], login_walled=state["login_walled"], posts=len(collected))
        return list(collected.values())


async def _extract_website_posts(page: Any, page_url: str, limit: int) -> list[NormalizedPost]:
    """Extract real posts, articles, or directory listings from a general website DOM."""
    raw_items: list[dict[str, Any]] = await page.evaluate(
        """(maxItems) => {
          const items = [];
          const seen = new Set();
          const abs = (href) => {
            if (!href) return null;
            try { return new URL(href, window.location.href).href; } catch { return null; }
          };
          const pickText = (el) => (el && el.innerText ? el.innerText.trim().replace(/\\s+/g, ' ') : '');
          const skipRe = new RegExp(
            '^(home|about|contact|privacy|terms|disclaimer|login|sign ?in|sign ?up|' +
            'menu|read more|click here|join whatsapp|telegram)',
            'i'
          );
          const badPathRe = new RegExp(
            '(\\/privacy-policy|\\/contact-us|\\/about-us|\\/disclaimer|\\/terms|' +
            'whatsapp\\.com|t\\.me\\/|facebook\\.com|twitter\\.com|instagram\\.com)',
            'i'
          );

          // Tier 1: Distinct multi-item cards (skip single page-wrapper <article> elements)
          const rawCards = Array.from(document.querySelectorAll('article, [role="article"], .post, .entry, .athing'));
          const cards = rawCards.filter((el) => {
            const innerLinks = el.querySelectorAll('li a').length;
            return !(rawCards.length === 1 && innerLinks > 10);
          });
          for (const el of cards) {
            if (items.length >= maxItems) break;
            const heading = el.querySelector('h1, h2, h3, .titleline a, .entry-title a, .post-title a');
            const linkSel = 'h1 a, h2 a, h3 a, .titleline a, a[href]';
            const linkEl = (heading && heading.closest('a')) || el.querySelector(linkSel);
            const url = abs(linkEl ? linkEl.getAttribute('href') : null) || window.location.href;
            const title = pickText(heading);
            const body = pickText(el.querySelector('p, .summary, .excerpt, .entry-summary'));
            const fallbackText = body || title || pickText(el).slice(0, 500);
            const text = title && body && body !== title ? `${title} — ${body}` : fallbackText;
            if (!text || text.length < 4) continue;
            const key = `${url}|${text.slice(0, 80)}`;
            if (seen.has(key)) continue;
            seen.add(key);
            const authorEl = el.querySelector('[rel="author"], .author, .byline, .hnuser');
            const timeEl = el.querySelector('time[datetime]');
            const imgEl = el.querySelector('img[src]');
            items.push({
              url,
              text: text.slice(0, 2000),
              author: pickText(authorEl) || null,
              published: timeEl ? timeEl.getAttribute('datetime') : null,
              image: abs(imgEl ? imgEl.getAttribute('src') : null),
              section: null,
            });
          }

          // Tier 2: Content list/grid/table links (portals, job boards, directories, news lists)
          if (items.length < maxItems) {
            const container = document.querySelector('main, #main, #content, .entry-content, article') || document.body;
            const linkSel = 'li a[href], td a[href], .gb-headline a[href], h2 a[href], h3 a[href]';
            const anchors = Array.from(container.querySelectorAll(linkSel));
            for (const a of anchors) {
              if (items.length >= maxItems) break;
              if (a.closest('nav, header, footer, .menu, .navbar, .breadcrumb, .pagination, .social-links')) continue;
              const url = abs(a.getAttribute('href'));
              if (!url || !url.startsWith('http') || url.includes('#') || badPathRe.test(url)) continue;
              const text = pickText(a);
              if (text.length < 10 || text.length > 300 || skipRe.test(text)) continue;
              const key = `${url}|${text.slice(0, 80)}`;
              if (seen.has(key)) continue;
              seen.add(key);

              // Find nearest section/box heading if inside a categorized block
              let section = null;
              const box = a.closest('section, .gb-container, .wp-block-column, .wp-block-group, div');
              if (box) {
                const sh = box.querySelector('h2, h3, h4, .heading');
                const shText = pickText(sh);
                if (shText && shText !== text && shText.length <= 60) {
                  section = shText;
                }
              }
              items.push({
                url,
                text,
                author: null,
                published: null,
                image: null,
                section,
              });
            }
          }

          // Tier 3: Page-level metadata fallback when no structured items exist
          if (items.length === 0) {
            const meta = (sel) => {
              const m = document.querySelector(sel);
              return m ? (m.getAttribute('content') || '').trim() : '';
            };
            const title =
              meta('meta[property="og:title"]') ||
              document.title ||
              pickText(document.querySelector('h1'));
            const desc =
              meta('meta[property="og:description"]') ||
              meta('meta[name="description"]') ||
              pickText(document.querySelector('main p, p'));
            const text = title && desc && desc !== title ? `${title} — ${desc}` : (desc || title);
            if (text) {
              items.push({
                url: meta('link[rel="canonical"]') || window.location.href,
                text: text.slice(0, 2000),
                author: meta('meta[name="author"]') || null,
                published: meta('meta[property="article:published_time"]') || null,
                image: abs(meta('meta[property="og:image"]')) || null,
                section: null,
              });
            }
          }
          return items;
        }""",
        limit,
    )
    host = urlparse(page_url).hostname or "website"
    out: list[NormalizedPost] = []
    for idx, item in enumerate(raw_items):
        text = item.get("text") or ""
        post_url = item.get("url") or page_url
        section = item.get("section")
        digest = hashlib.sha256(f"{post_url}:{text[:120]}:{idx}".encode()).hexdigest()[:24]
        tags, mentions, links = text_entities(text)
        if section:
            clean_sec = "".join(ch for ch in section if ch.isalnum() or ch in ("_", " ")).strip().replace(" ", "_")
            if clean_sec and clean_sec not in tags:
                tags = [clean_sec[:50], *tags]
        if post_url and post_url not in links:
            links = [post_url, *links]
        image = item.get("image")
        media_urls = [image] if image else []
        out.append(
            NormalizedPost(
                platform="website",
                post_id=digest,
                post_url=post_url,
                author_name=section or item.get("author") or host,
                author_handle=host,
                author_profile_url=f"{urlparse(page_url).scheme}://{host}/",
                text=text,
                hashtags=tags,
                mentions=mentions,
                links=links,
                media_type="image" if media_urls else "text",
                media_urls=media_urls,
                posted_at=to_datetime(item.get("published")),
                raw_json=item,
            )
        )
    return out


class LinkedInInHouseProvider(InHouseProvider):
    supported_input_types = ("profile", "company")

    def start_urls(self, input):  # noqa: A002
        target = input.target.strip()
        if target.startswith("http"):
            return [target]
        kind = "company" if input.input_type == "company" else "in"
        return [f"https://www.linkedin.com/{kind}/{clean_handle(target)}/"]


class InstagramInHouseProvider(InHouseProvider):
    supported_input_types = ("username",)

    def start_urls(self, input):  # noqa: A002
        return [f"https://www.instagram.com/{clean_handle(input.target)}/"]


class XInHouseProvider(InHouseProvider):
    supported_input_types = ("username",)

    def start_urls(self, input):  # noqa: A002
        return [f"https://x.com/{clean_handle(input.target)}"]


class WebsiteInHouseProvider(InHouseProvider):
    supported_input_types = ("url", "search")

    def start_urls(self, input):  # noqa: A002
        return [input.target.strip()]

    def scrape(self, input: ScrapeInput, limit: int) -> Iterator[NormalizedPost]:  # noqa: A002
        if input.input_type == "search":
            yielded = 0
            for post in _search_public_web(input.target.strip(), limit * 2):
                if not post.matches(input.filters):
                    continue
                yield post
                yielded += 1
                if yielded >= limit:
                    break
            return
        yield from super().scrape(input, limit)


_TAG_RE = re.compile(r"<[^>]+>")


def _search_public_web(query: str, limit: int) -> list[NormalizedPost]:
    """Search official open public APIs (Hacker News Algolia, Dev.to, Wikipedia) with no API key."""
    from itertools import zip_longest

    headers = {"User-Agent": "Rachayitha/1.0 (+https://rachayitha.app)"}
    per_source = max(5, limit)
    hn_posts: list[NormalizedPost] = []
    devto_posts: list[NormalizedPost] = []
    wiki_posts: list[NormalizedPost] = []

    # 1. Hacker News Algolia official public search API
    try:
        resp = requests.get(
            "https://hn.algolia.com/api/v1/search",
            params={"query": query, "tags": "story", "hitsPerPage": per_source},
            headers=headers,
            timeout=10,
        )
        if resp.ok:
            for hit in resp.json().get("hits", []):
                title = hit.get("title") or ""
                url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                if not title:
                    continue
                tags, mentions, links = text_entities(title)
                if url not in links:
                    links = [url, *links]
                hn_posts.append(
                    NormalizedPost(
                        platform="website",
                        post_id=f"hn-{hit.get('objectID')}",
                        post_url=url,
                        author_name=hit.get("author") or "Hacker News",
                        author_handle="news.ycombinator.com",
                        author_profile_url="https://news.ycombinator.com/",
                        text=title,
                        hashtags=["HackerNews", *tags],
                        mentions=mentions,
                        links=links,
                        media_type="text",
                        likes_count=to_int(hit.get("points")),
                        comments_count=to_int(hit.get("num_comments")),
                        posted_at=to_datetime(hit.get("created_at")),
                        raw_json=hit,
                    )
                )
    except requests.RequestException as exc:
        log.warning("public_search_hn_failed", error=str(exc))

    # 2. Dev.to official public articles API
    try:
        tag_slug = re.sub(r"[^a-z0-9]", "", query.lower())
        params: dict[str, Any] = {"per_page": per_source}
        if tag_slug:
            params["tag"] = tag_slug
        resp = requests.get("https://dev.to/api/articles", params=params, headers=headers, timeout=10)
        if resp.ok:
            for art in resp.json():
                title = art.get("title") or ""
                desc = art.get("description") or ""
                url = art.get("url")
                if not title or not url:
                    continue
                text = f"{title} — {desc}" if desc and desc != title else title
                user = art.get("user") or {}
                tags = list(dict.fromkeys([*(art.get("tag_list") or []), "DevTo"]))
                cover = art.get("cover_image") or art.get("social_image")
                media_urls = [cover] if cover else []
                devto_posts.append(
                    NormalizedPost(
                        platform="website",
                        post_id=f"devto-{art.get('id')}",
                        post_url=url,
                        author_name=user.get("name") or "DEV Community",
                        author_handle=user.get("username") or "dev.to",
                        author_profile_url=(
                            f"https://dev.to/{user['username']}" if user.get("username") else "https://dev.to/"
                        ),
                        text=text[:2000],
                        hashtags=tags,
                        links=[url],
                        media_type="image" if media_urls else "text",
                        media_urls=media_urls,
                        likes_count=to_int(art.get("positive_reactions_count")),
                        comments_count=to_int(art.get("comments_count")),
                        posted_at=to_datetime(art.get("published_at")),
                        raw_json=art,
                    )
                )
    except requests.RequestException as exc:
        log.warning("public_search_devto_failed", error=str(exc))

    # 3. Wikipedia official MediaWiki search API
    try:
        resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": query, "srlimit": per_source, "format": "json"},
            headers=headers,
            timeout=10,
        )
        if resp.ok:
            for item in dig(resp.json(), "query.search") or []:
                title = item.get("title") or ""
                snippet = html.unescape(_TAG_RE.sub("", item.get("snippet") or "")).strip()
                if not title:
                    continue
                url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
                text = f"{title} — {snippet}" if snippet else title
                wiki_posts.append(
                    NormalizedPost(
                        platform="website",
                        post_id=f"wiki-{item.get('pageid')}",
                        post_url=url,
                        author_name="Wikipedia",
                        author_handle="en.wikipedia.org",
                        author_profile_url="https://en.wikipedia.org/",
                        text=text[:2000],
                        hashtags=["Wikipedia"],
                        links=[url],
                        media_type="text",
                        posted_at=to_datetime(item.get("timestamp")),
                        raw_json=item,
                    )
                )
    except requests.RequestException as exc:
        log.warning("public_search_wiki_failed", error=str(exc))

    posts: list[NormalizedPost] = []
    seen: set[str] = set()
    for triple in zip_longest(hn_posts, devto_posts, wiki_posts):
        for post in triple:
            if post is not None and post.post_id not in seen:
                seen.add(post.post_id)
                posts.append(post)
                if len(posts) >= limit:
                    return posts
    return posts
