"""Find reusable documentary photographs and give them a neutral frame."""

from dataclasses import dataclass
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit


OPENVERSE = "https://api.openverse.org/v1/images/"
OPENVERSE_COLLECTIONS = {
    # Each entry allows only the asset hosts and landing pages of that collection.
    "flickr": (("live.staticflickr.com",), ("www.flickr.com",)),
    "geographorguk": (("s0.geograph.org.uk", "s1.geograph.org.uk", "s2.geograph.org.uk"), ("www.geograph.org.uk",)),
    "nasa": (("live.staticflickr.com", "images-assets.nasa.gov"), ("www.flickr.com", "images.nasa.gov")),
    "wordpress": (("pd.w.org",), ("wordpress.org",)),
    "stocksnap": (("cdn.stocksnap.io",), ("stocksnap.io",)),
    "woc_tech": (("live.staticflickr.com",), ("www.flickr.com",)),
    "rawpixel": (("images.rawpixel.com",), ("www.rawpixel.com",)),
    "justtakeitfree": (("justtakeitfree.com",), ("justtakeitfree.com",)),
    "smk": (("iip.smk.dk", "api.smk.dk"), ("open.smk.dk",)),
    "rijksmuseum": (("lh3.ggpht.com", "lh4.ggpht.com", "lh3.googleusercontent.com"), ("www.rijksmuseum.nl",)),
    "met": (("images.metmuseum.org",), ("www.metmuseum.org",)),
    "clevelandmuseum": (("openaccess-cdn.clevelandart.org",), ("clevelandart.org", "www.clevelandart.org")),
    "brooklynmuseum": (("d1lfxha3ugu3d4.cloudfront.net",), ("www.brooklynmuseum.org",)),
    "digitaltmuseum": (("dms-cf-07.dimu.org", "dms-cf-09.dimu.org"), ("digitaltmuseum.org", "digitaltmuseum.no")),
    "museumsvictoria": (("collections.museumsvictoria.com.au",), ("collections.museumsvictoria.com.au",)),
    "sciencemuseum": (("coimages.sciencemuseumgroup.org.uk",), ("collection.sciencemuseumgroup.org.uk",)),
    "wellcome_collection": (("iiif.wellcomecollection.org",), ("wellcomecollection.org",)),
    "nypl": (("images.nypl.org",), ("digitalcollections.nypl.org",)),
    "inaturalist": (("inaturalist-open-data.s3.amazonaws.com", "static.inaturalist.org"), ("www.inaturalist.org", "inaturalist.org")),
    "animaldiversity": (("animaldiversity.org",), ("animaldiversity.org",)),
    "bio_diversity": (("live.staticflickr.com",), ("www.flickr.com",)),
    "europeana": (("medialib.naturalis.nl",), ("www.europeana.eu",)),
    "smithsonian_national_museum_of_natural_history": (("ids.si.edu",), ("n2t.net", "naturalhistory.si.edu")),
    "smithsonian_air_and_space_museum": (("ids.si.edu",), ("n2t.net", "airandspace.si.edu")),
    "smithsonian_american_history_museum": (("ids.si.edu",), ("n2t.net", "americanhistory.si.edu")),
    "smithsonian_institution_archives": (("ids.si.edu",), ("siarchives.si.edu",)),
    "smithsonian_cooper_hewitt_museum": (("ids.si.edu",), ("collection.cooperhewitt.org",)),
    "finnish_heritage_agency": (("api.finna.fi",), ("www.finna.fi",)),
}
IGNORE = re.compile(r"\b(?:sticker|drawing|illustration|cartoon|flag|midjourney|ai.generated|dall.e)\b", re.I)
SEARCH_TERMS = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .&'’\-]{2,64}\Z")
OUT_OF_CONTEXT = re.compile(
    r"\b(?:cadet|yearbook|school uniform|military academy|as a child|childhood|"
    r"student portrait|high school|young donald)\b", re.I
)
CONTEXT_SKIP = {"the", "and", "for", "with", "photo", "portrait", "official", "new", "recent", "image"}
PUBLISHER_IMAGE_CDNS = {
    "rbc.ru": ("s0.rbk.ru", "s1.rbk.ru", "s2.rbk.ru", "s3.rbk.ru"),
    "ria.ru": ("cdnn21.img.ria.ru", "cdnn21.imgria.ru"),
    "tass.ru": ("cdn.tass.ru",),
    "lenta.ru": ("icdn.lenta.ru",),
    "habr.com": ("habrastorage.org",),
    "cnews.ru": ("filearchive.cnews.ru", "zoom.cnews.ru"),
    "bbc.co.uk": ("ichef.bbci.co.uk",),
    "bbc.com": ("ichef.bbci.co.uk",),
    "theguardian.com": ("i.guim.co.uk", "media.guim.co.uk"),
    "techcrunch.com": ("techcrunch.com", "i0.wp.com"),
    "arstechnica.com": ("cdn.arstechnica.net",),
    "theverge.com": ("cdn.vox-cdn.com", "platform.theverge.com"),
    "cnbc.com": ("image.cnbcfm.com",),
    "npr.org": ("media.npr.org",),
    "apnews.com": ("dims.apnews.com",),
    "wired.com": ("media.wired.com",),
    "openai.com": ("images.ctfassets.net", "cdn.openai.com"),
    "blog.google": ("storage.googleapis.com",),
    "anthropic.com": ("cdn.sanity.io",),
    "news.mit.edu": ("news.mit.edu",),
    "nature.com": ("media.springernature.com",),
    "ign.com": ("assets-prd.ignimgs.com",),
    "stopgame.ru": ("images.stopgame.ru",),
}
NON_EDITORIAL_IMAGE = re.compile(r"(?:^|[/_.-])(?:logo|avatar|favicon|sprite|placeholder|default-og)(?:[/_.-]|$)", re.I)


@dataclass(frozen=True)
class Photo:
    thumb: str
    small_original: str
    page: str
    author: str
    license_name: str
    license_url: str


def words(text):
    return {word for word in re.findall(r"[a-z0-9]+", text.casefold())
            if len(word) >= 3 and word not in CONTEXT_SKIP}


def trusted_url(value, hostname, prefix):
    try:
        p = urlsplit(value)
        return (p.scheme == "https" and p.hostname == hostname and p.port in (None, 443)
                and not p.username and not p.password and p.path.startswith(prefix))
    except (ValueError, TypeError):
        return False


def is_wiki_url(value):
    if not isinstance(value, str):
        return False
    try:
        host = (urlsplit(value).hostname or "").rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain)
               for domain in ("wikipedia.org", "wikimedia.org", "wikimediafoundation.org", "w.wiki"))


def license_label(url):
    if trusted_url(url, "creativecommons.org", "/licenses/"):
        match = re.fullmatch(r"/licenses/(by|by-sa)/([1-4]\.0)/?", urlsplit(url).path)
        if match:
            return f"CC {match[1].upper()} {match[2]}"
    if trusted_url(url, "creativecommons.org", "/publicdomain/zero/1.0/"):
        return "CC0"
    if trusted_url(url, "creativecommons.org", "/publicdomain/mark/1.0/"):
        return "Public domain"
    return ""


def publisher_image_url(value, article_url):
    if (not isinstance(value, str) or not value.strip() or len(value) > 1800
            or is_wiki_url(value) or is_wiki_url(article_url)):
        return ""
    try:
        url = urljoin(article_url, value.strip())
        host = urlsplit(article_url).hostname
        cdns = PUBLISHER_IMAGE_CDNS.get(host.removeprefix("www."), ())
        if not any(trusted_url(url, allowed, "/") for allowed in (host, *cdns)):
            return ""
        path = urlsplit(url).path
        if not path or path == "/" or NON_EDITORIAL_IMAGE.search(path):
            return ""
        return url
    except (ValueError, AttributeError):
        return ""


def publisher_reference_images(record, meta, inline_images, article_url):
    structured = record.get("image")
    if not isinstance(structured, list):
        structured = [structured]
    urls = [image.get("contentUrl") or image.get("url") if isinstance(image, dict) else image
            for image in structured[:5]]
    urls += [meta.get("og:image:secure_url"), meta.get("og:image"), meta.get("twitter:image"), *inline_images]
    return tuple(dict.fromkeys(url for value in urls if (url := publisher_image_url(value, article_url))))[:8]


def publisher_photos(record, article_url):
    images = record.get("image")
    if isinstance(images, dict):
        images = [images]
    if not isinstance(images, list):
        return ()
    results = []
    for image in images[:5]:
        if not isinstance(image, dict) or image.get("@type") != "ImageObject":
            continue
        url = image.get("contentUrl") or image.get("url")
        license_url = image.get("license")
        label = license_label(license_url)
        url = publisher_image_url(url, article_url)
        if not label or not url:
            continue
        creator = image.get("creator")
        if isinstance(creator, dict):
            creator = creator.get("name")
        author = next((name.strip() for name in (creator, image.get("creditText"))
                       if isinstance(name, str) and 1 <= len(name.strip()) <= 180), "")
        caption = image.get("caption")
        if isinstance(caption, str) and (IGNORE.search(caption) or OUT_OF_CONTEXT.search(caption)):
            continue
        if author or label == "CC0":
            results.append(Photo(url, "", article_url, author, label, license_url if label != "CC0" else ""))
    return tuple(results)


def search_web_photos(fetch, query, subject=""):
    class BingImages(HTMLParser):
        def __init__(self):
            super().__init__()
            self.results = []

        def handle_starttag(self, tag, attrs):
            fields = dict(attrs)
            if tag == "a" and "iusc" in (fields.get("class") or "").split():
                try:
                    self.results.append(json.loads(fields["m"]))
                except (KeyError, ValueError, TypeError):
                    pass

    def keywords(value):
        return set(re.findall(r"[^\W_]{3,}", value.casefold())) - CONTEXT_SKIP

    query = " ".join(query.split())[:150]
    key_terms = keywords(subject or query)
    query_terms = keywords(query)
    if not key_terms:
        return []
    params = urlencode({"q": query, "form": "HDRSC2", "adlt": "strict"})
    headers = ("User-Agent: Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",)
    page = fetch("https://www.bing.com/images/search?" + params, headers)
    results = BingImages()
    results.feed(page.decode("utf-8", "replace"))
    matches = []
    for row in results.results[:60]:
        if not isinstance(row, dict):
            continue
        url, source = row.get("turl"), row.get("purl")
        if is_wiki_url(source) or is_wiki_url(row.get("murl")):
            continue
        title = " ".join(str(row.get(field) or "") for field in ("t", "desc"))
        title_terms = keywords(title)
        matched = len(key_terms & title_terms)
        required = min(len(key_terms), 2) if not subject else max(1, len(key_terms) - 1)
        if matched < required or IGNORE.search(title) or OUT_OF_CONTEXT.search(title):
            continue
        if not any(trusted_url(url, f"{prefix}{number}.mm.bing.net", "/th")
                   for prefix in ("tse", "ts") for number in range(1, 5)):
            continue
        if not isinstance(source, str) or not source.startswith("https://"):
            continue
        matches.append(((matched, len(query_terms & title_terms)), Photo(url, "", source, "", "", "")))
    return [photo for _, photo in sorted(matches, key=lambda match: match[0], reverse=True)]


def search_yandex_photos(fetch, query, api_key):
    query = " ".join(query.split())[:150]
    if not query:
        return []
    params = urlencode({"engine": "yandex_images", "yandex_domain": "yandex.ru",
                        "text": query, "api_key": api_key})
    payload = json.loads(fetch("https://serpapi.com/search.json?" + params))
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError("Yandex image search failed")
    results = payload.get("images_results") or []
    if not isinstance(results, list):
        raise ValueError("Invalid Yandex image search response")
    matches = []
    for row in results[:20]:
        if not isinstance(row, dict):
            continue
        title = " ".join(str(row.get(field) or "") for field in ("title", "snippet"))
        if IGNORE.search(title) or OUT_OF_CONTEXT.search(title):
            continue
        source = row.get("link")
        if not isinstance(source, str) or not source.startswith("https://"):
            continue
        original = row.get("original")
        if is_wiki_url(source) or is_wiki_url(original):
            continue
        original = publisher_image_url(original, source) if any(
            trusted_url(source, host, "/") or trusted_url(source, "www." + host, "/")
            for host in PUBLISHER_IMAGE_CDNS
        ) else ""
        thumb = row.get("thumbnail")
        if not trusted_url(thumb, "avatars.mds.yandex.net", "/i"):
            thumb = ""
        if original or thumb:
            matches.append(Photo(original or thumb, thumb, source, "", "", ""))
    return matches


def search_openverse(fetch, subject, context, mode, visual_review=False, exclude_flickr=False):
    if mode not in {"event", "object"} or not isinstance(subject, str) or not SEARCH_TERMS.fullmatch(subject):
        return []
    tokens = words(subject)
    if len(tokens) < (1 if visual_review and mode == "object" else 2):
        return []
    context = context if isinstance(context, str) and SEARCH_TERMS.fullmatch(context) else ""
    contextual = words(context) - tokens
    if mode == "event" and len(contextual) < 2 and not visual_review:
        return []
    sources = [name for name in OPENVERSE_COLLECTIONS if not (exclude_flickr and name == "flickr")]
    response = json.loads(fetch(OPENVERSE + "?" + urlencode({
        "q": subject if visual_review else f"{subject} {context}".strip(),
        "source": ",".join(sources),
        "page_size": 20,
    })))
    matches = []
    for item in response.get("results", []):
        title, author = item.get("title"), item.get("creator")
        if not isinstance(title, str):
            continue
        author = author.strip()[:180] if isinstance(author, str) else ""
        if IGNORE.search(title) or OUT_OF_CONTEXT.search(title) or item.get("sensitive") or item.get("mature"):
            continue
        tags = " ".join(tag["name"] for tag in (item.get("tags") or [])
                        if isinstance(tag, dict) and isinstance(tag.get("name"), str))
        title_tokens = words(title)
        terms = title_tokens | words(tags)
        matched = len(tokens & terms)
        if matched < (max(1, len(tokens) - 1) if visual_review else len(tokens)):
            continue
        if not visual_review and (not title_tokens & tokens or (mode == "event" and len(terms & contextual) < 2)):
            continue
        url, page, license_url = (item.get(key) for key in ("url", "foreign_landing_url", "license_url"))
        provider = item.get("source")
        if not isinstance(provider, str) or provider not in OPENVERSE_COLLECTIONS:
            continue
        assets, pages = OPENVERSE_COLLECTIONS[provider]
        if isinstance(license_url, str) and license_url.startswith("http://creativecommons.org/"):
            license_url = "https://" + license_url.removeprefix("http://")
        label = license_label(license_url)
        if (not any(trusted_url(url, host, "/") for host in assets)
                or not any(trusted_url(page, host, "/") for host in pages)):
            continue
        if (urlsplit(url).hostname == "live.staticflickr.com"
                and not re.fullmatch(r"/\d+/\d+_[0-9a-f]+(?:_[a-z0-9]+)?\.(?:jpg|jpeg|png)",
                                     urlsplit(url).path, re.I)):
            continue
        public = label in {"CC0", "Public domain"}
        matches.append((len(title_tokens & tokens) + len(title_tokens & contextual) + bool(public),
                        Photo(url, "", page, author, label, license_url if label and not public else "")))
    return [photo for _, photo in sorted(matches, key=lambda match: match[0], reverse=True)]


def search_public_archives(fetch, subject, mode):
    if mode != "object" or not isinstance(subject, str) or not SEARCH_TERMS.fullmatch(subject):
        return []
    results = []

    def request(url):
        try:
            response = json.loads(fetch(url))
            return response if isinstance(response, dict) else {}
        except (OSError, ValueError, TimeoutError):
            return {}

    chicago = request("https://api.artic.edu/api/v1/artworks/search?" + urlencode({
        "q": subject, "limit": 4,
        "fields": "id,image_id,is_public_domain",
    }))
    for row in chicago.get("data", []):
        image_id = row.get("image_id")
        if (type(row.get("id")) is int
                and isinstance(image_id, str) and re.fullmatch(r"[a-f0-9-]{36}", image_id)):
            url = f"https://www.artic.edu/iiif/2/{image_id}/full/843,/0/default.jpg"
            results.append(Photo(url, "", f"https://www.artic.edu/artworks/{row['id']}",
                                 "Art Institute of Chicago", "Public domain" if row.get("is_public_domain") else "", ""))
            break

    cleveland = request("https://openaccess-api.clevelandart.org/api/artworks/?" + urlencode({
        "q": subject, "has_image": "1", "limit": 4,
    }))
    for row in cleveland.get("data", []):
        url = ((row.get("images") or {}).get("web") or {}).get("url")
        page = row.get("url")
        if (trusted_url(url, "openaccess-cdn.clevelandart.org", "/")
                and any(trusted_url(page, host, "/art/") for host in ("clevelandart.org", "www.clevelandart.org"))):
            label = "CC0" if str(row.get("share_license", "")).casefold() == "cc0" else ""
            results.append(Photo(url, "", page, "Cleveland Museum of Art", label, ""))
            break

    library = request("https://www.loc.gov/photos/?" + urlencode({"q": subject, "fo": "json", "c": 5}))
    for row in library.get("results", []):
        if not isinstance(row, dict):
            continue
        page = row.get("id")
        images = row.get("image_url")
        if not (trusted_url(page, "www.loc.gov", "/") and isinstance(images, list)):
            continue
        url = next((url for url in reversed(images) if trusted_url(url, "tile.loc.gov", "/image-services/")
                    or trusted_url(url, "cdn.loc.gov", "/service/")), None)
        if url:
            results.append(Photo(url, "", page, "Library of Congress", "", ""))
            break
    return results


def frame_photo(source, destination):
    from PIL import Image, ImageOps

    try:
        from pillow_heif import register_heif_opener
    except ImportError:
        pass
    else:
        register_heif_opener(thumbnails=False, depth_images=False, aux_images=False)
    with Image.open(source, formats=("JPEG", "PNG", "WEBP", "AVIF", "GIF", "TIFF", "JPEG2000", "BMP", "HEIF")) as image:
        if min(image.size) < 240 or image.width * image.height > 24_000_000:
            raise ValueError("Unsuitable photo dimensions")
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((1180, 900), Image.Resampling.LANCZOS)
        image.save(destination, "JPEG", quality=91, optimize=True)
