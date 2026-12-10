"""Find editorial photos through Serper and Tavily."""

import re
import time
from urllib.parse import urlsplit

from news_photo import (
    IGNORE, OUT_OF_CONTEXT, PUBLISHER_IMAGE_CDNS, Photo, is_wiki_url, trusted_url,
)


PROVIDERS = (
    ("serper", "https://google.serper.dev/images", "X-API-KEY: "),
    ("tavily", "https://api.tavily.com/search", "Authorization: Bearer "),
)
EDITORIAL_HOSTS = frozenset({
    "whitehouse.gov", "trumplibrary.gov", "roche.com", "assets.roche.com",
    "swissinfo.ch", "genengnews.com", "m.media-amazon.com", "variety.com",
    "deadline.com", "pmcvariety.files.wordpress.com", "hips.hearstapps.com",
    "time.com", "static.time.com", "api.time.com", "reuters.com",
    "cloudfront-us-east-2.images.arcpublishing.com", "images.wsj.net",
    "img.lemde.fr", "media.cnn.com", "static.foxnews.com", "rutube.ru",
    "static.kinoafisha.info", "kinopoisk.ru", "avatars.mds.yandex.net",
    *PUBLISHER_IMAGE_CDNS,
    *(cdn for cdns in PUBLISHER_IMAGE_CDNS.values() for cdn in cdns),
})


def editorial_image_url(value):
    if not isinstance(value, str) or is_wiki_url(value):
        return ""
    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return ""
    if host.removeprefix("www.") in EDITORIAL_HOSTS and trusted_url(value, host, "/"):
        return value
    return ""


def image_candidates(provider, payload):
    rows = payload.get("images") or []
    if not isinstance(rows, list):
        return []
    photos = []
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        url = row.get("imageUrl" if provider == "serper" else "url")
        page = row.get("link") if provider == "serper" else url
        if not isinstance(page, str) or is_wiki_url(page) or is_wiki_url(url):
            continue
        text = " ".join(str(row.get(field) or "") for field in ("title", "description"))
        if IGNORE.search(text) or OUT_OF_CONTEXT.search(text):
            continue
        original = editorial_image_url(url)
        thumb = row.get("thumbnailUrl")
        if not any(trusted_url(thumb, f"encrypted-tbn{index}.gstatic.com", "/images")
                   for index in range(4)):
            thumb = ""
        if original or thumb:
            photos.append(Photo(original or thumb, thumb, page, "", "", ""))
    return photos


def cooldown(status, payload):
    message = str(payload.get("message") or payload.get("detail") or payload.get("error") or "")
    if status in {"402", "432"} or re.search(
        r"insufficient.credit|not enough credit|no credits?|out of credits?|credit.limit|quota.exceeded|usage.limit",
        message, re.I,
    ):
        return 86400
    if status == "429":
        return 900
    if status in {"401", "403"}:
        return 3600
    return 0


def search_image_providers(request, keys, db, query, subject):
    for provider, url, authorization in PROVIDERS:
        if provider not in keys:
            continue
        state = "image_search_" + provider + "_retry_at"
        row = db.execute("SELECT value FROM newsdesk_state WHERE name=?", (state,)).fetchone() if db else None
        if row and row[0] > time.time():
            continue
        if provider == "serper":
            body = {"q": query, "gl": "ru", "hl": "ru", "num": 10}
        else:
            body = {"query": subject or query, "search_depth": "basic", "include_images": True,
                    "include_image_descriptions": True, "safe_search": True, "max_results": 5}
        status, payload = request(url, authorization + keys[provider], body)
        delay = cooldown(status, payload)
        if delay and db:
            with db:
                db.execute("INSERT OR REPLACE INTO newsdesk_state VALUES (?, ?)", (state, time.time() + delay))
        if status != "200" or delay:
            print(f"Newsdesk {provider} image search HTTP {status}, pause={delay}s", flush=True)
            continue
        matches = image_candidates(provider, payload)
        print(f"Newsdesk {provider} image search found {len(matches)} candidates", flush=True)
        yield from matches[:3]
