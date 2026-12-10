"""Transient discovery and independent publisher metadata for the newsdesk."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit
from xml.etree import ElementTree

from news_photo import publisher_photos, publisher_reference_images


PUBLISHERS = {
    "openai.com": "OpenAI", "blog.google": "Google", "blogs.microsoft.com": "Microsoft",
    "news.microsoft.com": "Microsoft", "anthropic.com": "Anthropic", "github.blog": "GitHub",
    "theguardian.com": "The Guardian", "bbc.com": "BBC", "bbc.co.uk": "BBC",
    "reuters.com": "Reuters", "apnews.com": "AP", "cnbc.com": "CNBC", "techcrunch.com": "TechCrunch",
    "arstechnica.com": "Ars Technica", "theverge.com": "The Verge", "abcnews.go.com": "ABC News",
    "npr.org": "NPR", "whitehouse.gov": "The White House", "fda.gov": "FDA",
    "nih.gov": "NIH", "cancer.gov": "NCI", "claymath.org": "Clay Mathematics Institute",
    "nature.com": "Nature", "science.org": "Science", "statnews.com": "STAT",
    "ft.com": "Financial Times", "bloomberg.com": "Bloomberg", "sec.gov": "SEC",
    "wired.com": "Wired", "engadget.com": "Engadget", "technologyreview.com": "MIT Technology Review",
    "news.mit.edu": "MIT News", "sciencedaily.com": "ScienceDaily", "marketwatch.com": "MarketWatch",
    "abcnews.com": "ABC News", "404media.co": "404 Media", "lemonde.fr": "Le Monde",
    "nbcnews.com": "NBC News", "quantamagazine.org": "Quanta Magazine",
    "theinformation.com": "The Information",
    "rbc.ru": "РБК", "tass.ru": "ТАСС", "ria.ru": "РИА Новости", "cnews.ru": "CNews",
    "habr.com": "Хабр", "nplus1.ru": "N + 1", "lenta.ru": "Лента.ру",
    "finam.ru": "Финам", "cbr.ru": "Банк России", "3dnews.ru": "3DNews",
    "pcgamer.com": "PC Gamer", "gamesradar.com": "GamesRadar+", "ign.com": "IGN",
    "polygon.com": "Polygon", "blog.playstation.com": "PlayStation Blog", "news.xbox.com": "Xbox Wire",
    "nintendolife.com": "Nintendo Life", "pcgamesn.com": "PCGamesN", "eurogamer.net": "Eurogamer",
    "variety.com": "Variety", "deadline.com": "Deadline", "hollywoodreporter.com": "The Hollywood Reporter",
    "indiewire.com": "IndieWire", "dtf.ru": "DTF", "knowyourmeme.com": "Know Your Meme",
    "boredpanda.com": "Bored Panda", "stopgame.ru": "StopGame",
}

ENTERTAINMENT_FEEDS = (
    "https://www.pcgamer.com/feeds.xml", "https://www.gamesradar.com/feeds.xml",
    "https://www.ign.com/rss/v2/articles/feed", "https://www.polygon.com/feed/",
    "https://blog.playstation.com/feed/", "https://news.xbox.com/en-us/feed/",
    "https://www.nintendolife.com/feeds/latest", "https://www.pcgamesn.com/mainrss.xml",
    "https://www.eurogamer.net/feed", "https://variety.com/v/film/feed/",
    "https://deadline.com/v/film/feed/", "https://www.hollywoodreporter.com/c/movies/feed/",
    "https://www.indiewire.com/c/film/feed/", "https://dtf.ru/rss",
    "https://knowyourmeme.com/newsfeed.rss", "https://www.boredpanda.com/feed/",
    "https://3dnews.ru/news/rss/", "https://rss.stopgame.ru/rss_news.xml",
)

RSS_INDEXES = (
    "https://www.theguardian.com/uk/business/rss",
    "https://arstechnica.com/feed/",
    "https://www.theguardian.com/world/rss",
    "https://www.theguardian.com/science/rss",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://techcrunch.com/feed/",
    "https://www.theverge.com/rss/index.xml",
    "https://feeds.npr.org/1001/rss.xml",
    "https://www.wired.com/feed/rss",
    "https://www.engadget.com/rss.xml",
    "https://www.technologyreview.com/feed/",
    "https://news.mit.edu/rss/topic/artificial-intelligence2",
    "https://news.mit.edu/rss/topic/medicine",
    "https://www.nature.com/nature.rss",
    "https://www.statnews.com/feed/",
    "https://www.sciencedaily.com/rss/computers_math/artificial_intelligence.xml",
    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "https://www.ft.com/technology?format=rss",
    "https://www.ft.com/companies?format=rss",
    "https://www.cnbc.com/id/19746125/device/rss/rss.html",
    "https://www.cnbc.com/id/10001147/device/rss/rss.html",
    "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
    "https://feeds.bbci.co.uk/news/health/rss.xml",
    "https://feeds.bbci.co.uk/news/politics/rss.xml",
    "https://feeds.npr.org/1019/rss.xml",
    "https://feeds.npr.org/1006/rss.xml",
    "https://abcnews.com/abcnews/technologyheadlines",
    "https://www.404media.co/rss/",
    "https://www.lemonde.fr/en/economy/rss_full.xml",
    "https://www.lemonde.fr/en/international/rss_full.xml",
    "https://feeds.nbcnews.com/nbcnews/public/business",
    "https://www.quantamagazine.org/feed/",
    "https://www.theinformation.com/feed",
    "https://rssexport.rbc.ru/rbcnews/news/30/full.rss",
    "https://tass.ru/rss/v2.xml",
    "https://ria.ru/export/rss2/archive/index.xml",
    "https://www.cnews.ru/inc/rss/news.xml",
    "https://habr.com/ru/rss/news/?fl=ru",
    "https://nplus1.ru/rss",
    "https://lenta.ru/rss/news",
    "https://www.finam.ru/analysis/nslent/rsspoint/",
    "https://www.cbr.ru/rss/RssPress",
    "https://3dnews.ru/news/rss/",
)

TOPICS = {
    "ai": r"\bai\b|\bagi\b|artificial intelligence|openai|anthropic|claude|gemini|nvidia|deepmind|нейросет|интеллект",
    "business": r"startup|start-up|acqui[rs]|merger|company|companies|musk|durov|launch|fundrais|стартап|компани|маск|дуров",
    "investing": r"\bipo\b|\bstock(?:s)?\b|\bshares\b|\bfed\b|invest|\bventure\b|valuat|earnings|ставк[аиу]|инвестиц|акции",
    "politics": r"trump|putin|president|senat|white house|kremlin|parliament|трамп|путин|президент",
    "science": r"cancer|oncolog|clinical trial|medicine|\bfda\b|breakthrough|centauri|millennium|riemann|poincar[eé]|cure|discover\w*|scientists?|archaeolog|fossils?|рак[аеу]?\b|лекарств|испытани|прорыв|обнаружил|открыти|археолог",
    "entrepreneurs": r"small business|business owners|entrepreneurs?|e-commerce|self-employed|предпринимател|самозанят|мал\w*\s+бизнес|селлер|маркетплейс|налогов\w*\s+(?:вычет|режим)",
    "buzz": r"goes viral|viral video|sparks debate|резонанс|завирусил|вирусн\w*\s+видео",
}
SIGNALS = re.compile(r"\b(?:first|record|billion|million|bans?|sues?|jokes?|mock\w*|launch\w*|acquir\w*|rais\w*|approv\w*|unveil\w*|breakthrough)\b|\$\d|миллиард|впервые|шутк|выпуст", re.I)
LOW_SIGNAL = re.compile(r"\b(?:coupon|deals|horoscope|live blog|sponsored|gift guide|black friday|cyber monday)\b", re.I)
TECHNICAL_ROUNDUP = re.compile(
    r"\b(?:rockets?|launch vehicle|orbital launch|ari[aá]ne|spectrum super heavy|"
    r"satellites?|spacecraft|in(?:to)? space|orbital|firmware|changelog|release candidate|"
    r"linux kernel|pull request|sdk update)\b", re.I
)
RUSSIAN_FOCUS = re.compile(
    r"\b(?:росси[ияюей]|российск\w*|рф|москв[ауыое]|московск\w*|петербург\w*|"
    r"яндекс\w*|сбер(?:банк)?\w*|озон\w*|мтс|мосбирж\w*|центробанк\w*|"
    r"минцифр\w*|роскомнадзор\w*|госдум\w*|кремл\w*|путин\w*|мфти|сколково|"
    r"russia|russian|moscow|yandex|sberbank|kremlin|putin)\b", re.I
)
RUSSIAN_TOPICS = {
    "ai": r"\bии\b|гигачат|giga(chat)?|алис[ауеой]\b",
    "business": r"яндекс|сбер|маркетплейс|озон|wildberries|мтс|выручк|бизнес|технологи",
    "investing": r"акци[яий]|мосбирж|центробанк|\bцб\b|рубл[ьяей]|дивиденд|облигаци|инфляц",
    "politics": r"госдум|кремл|санкци|минцифр|роскомнадзор",
    "science": r"уч[ёе]н|исследован|вакцин",
    "entrepreneurs": "",
    "buzz": "",
}
ROUTINE_POLITICS = re.compile(
    r"наградил|поздравил|вручил\w*\s+(?:орден|медал)|анонсировал\w*\s+встреч|"
    r"провед[её]т\s+встреч|подготовк\w*\s+к\s+прямой\s+линии|исполнит\s+желание|"
    r"присвоил\w*\s+звание", re.I
)
OFF_TOPIC_SPORT = re.compile(r"футбол\w*|хокке\w*|шахмат\w*|\bчемпионат\w*", re.I)


def russian_focus(text):
    return bool(RUSSIAN_FOCUS.search(text))


def publisher(url):
    try:
        p = urlsplit(url)
        host = (p.hostname or "").removeprefix("www.")
        if (p.scheme != "https" or p.username or p.password or p.port not in (None, 443)
                or not p.path.strip("/") or host not in PUBLISHERS):
            return None
        query = urlencode([(k, v) for k, v in parse_qsl(p.query) if not k.startswith(("utm_", "at_")) and k != "CMP"])
        return p._replace(netloc=p.hostname, query=query, fragment="").geturl(), PUBLISHERS[host]
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class Lead:
    url: str
    title: str
    date: datetime
    origin: str
    publisher_summary: str = ""


def category(title):
    for kind in ("ai", "science", "entrepreneurs", "investing", "politics", "business", "buzz"):
        patterns = [value for value in (TOPICS[kind], RUSSIAN_TOPICS[kind]) if value]
        if re.search("|".join(patterns), title, re.I):
            return kind
    return None


def worth_reading(title):
    return bool(category(title)) and not blocked_topic(title)


def blocked_topic(title, *, entertainment=False):
    if entertainment:
        return bool(LOW_SIGNAL.search(title))
    return bool(LOW_SIGNAL.search(title) or TECHNICAL_ROUNDUP.search(title)
                or ROUTINE_POLITICS.search(title) or OFF_TOPIC_SPORT.search(title)
                or re.search(r"\btrailer\b", title, re.I))


SECTION_WEIGHT = {"science": 16, "ai": 15, "politics": 7, "business": 7,
                  "investing": 6, "entrepreneurs": 6, "buzz": 5, "entertainment": 7}


def diversity_penalty(section, recent):
    return 32 * bool(recent and section == recent[0]) + 8 * recent[:6].count(section)


def priority(lead, now, preferred):
    hours = (now - lead.date).total_seconds() / 3600
    topic = category(lead.title)
    return (40 - min(hours, 72) * .32 + 12 * bool(SIGNALS.search(lead.title))
            + SECTION_WEIGHT.get(topic, 0) + 2 * (topic == preferred)
            + 8 * (topic == "politics" and russian_focus(lead.title))
            + 7 * (topic == "ai" and bool(re.search(r"openai|anthropic|claude|chatgpt", lead.title, re.I))))


def date_value(value, now, parse_date):
    if not value:
        return now
    for text in (value, value + "Z"):
        try:
            return parse_date(text)
        except (ValueError, TypeError, OverflowError):
            continue
    raise ValueError("Invalid publication date")


def api_leads(get, keys, now, parse_date, *, entertainment=False):
    slot = int(now.timestamp()) // 480
    preferred = ("ai", "business", "investing", "science")[slot % 4]
    if entertainment:
        keys = {}
    queries = {
        "ai": ("technology", "artificial intelligence"),
        "business": ("business", "startup"),
        "investing": ("business", "investment"),
        "politics": ("politics", "Trump"),
        "science": ("science", "clinical trial"),
    }
    news_category, query = queries[preferred]
    requests = {}
    if keys.get("currents"):
        domains = {"ai": "techcrunch.com", "business": "cnbc.com", "investing": "cnbc.com",
                   "politics": "theguardian.com", "science": "theguardian.com"}
        requests["Currents"] = (
            "https://api.currentsapi.services/v1/search?" + urlencode({
                "language": "en", "domain": domains[preferred], "page_size": 20,
                "start_date": (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }),
            ("Authorization: Bearer " + keys["currents"],), "news", "url", "published",
        )
    if keys.get("newsdata"):
        requests["NewsData.io"] = (
            "https://newsdata.io/api/2/news?" + urlencode({
                "apikey": keys["newsdata"], "language": "en", "category": news_category,
                "remove_duplicate": 1, "source_url": "bbc.com,theguardian.com,apnews.com,reuters.com,cnbc.com",
            }), (), "results", "url", "published_at",
        )
    if not entertainment and slot % 2 == 0:
        requests["GDELT"] = (
            "https://api.gdeltproject.org/api/v2/doc/doc?" + urlencode({
                "query": f'"{query}" sourcelang:english', "mode": "ArtList", "format": "json",
                "timespan": "2d", "maxrecords": 30, "sort": "DateDesc",
            }), (), "articles", "url", "seendate",
        )
    if not entertainment:
        requests["HN Algolia"] = (
            "https://hn.algolia.com/api/v1/search_by_date?" + urlencode({
                "tags": "story",
                "numericFilters": f"created_at_i>{int((now - timedelta(days=2)).timestamp())},points>4",
                "hitsPerPage": 50,
            }), (), "hits", "url", "created_at",
        )

    def fetch_api(source, config):
        url, headers, collection, link, published = config
        response = json.loads(get(url, headers))
        items = response.get(collection)
        if not isinstance(items, list):
            raise ValueError("Missing API result list")
        leads = []
        for item in items[:50]:
            if not isinstance(item, dict):
                continue
            match = publisher(item.get(link, ""))
            title = item.get("title")
            if not match or not isinstance(title, str):
                continue
            raw = item.get(published)
            try:
                if source == "GDELT" and isinstance(raw, str):
                    raw = datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).isoformat()
                date = date_value(raw, now, parse_date)
            except ValueError:
                continue
            leads.append(Lead(match[0], title[:250], date, source))
        return leads, len(items)

    leads, evidence = [], {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        jobs = {source: pool.submit(fetch_api, source, config) for source, config in requests.items()}
        if not entertainment:
            jobs["Hacker News"] = pool.submit(hacker_news, get, now)
        for rss in ENTERTAINMENT_FEEDS if entertainment else RSS_INDEXES:
            jobs[rss] = pool.submit(rss_index, get, rss, now, parse_date)
        for source, task in jobs.items():
            try:
                result = task.result()
                batch, raw_count = result if source in requests else (result, len(result))
                leads.extend(batch)
                evidence[source] = f"{len(batch)}/{raw_count}"
            except (OSError, ValueError, TimeoutError, AttributeError, ElementTree.ParseError) as error:
                evidence[source] = str(error) if isinstance(error, SourceHTTP) else type(error).__name__
    return leads, evidence, preferred


class SourceHTTP(OSError):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")


def rss_index(get, url, now, parse_date):
    body = get(url)
    if b"<!DOCTYPE" in body.upper():
        raise ValueError("Unexpected RSS")
    root = ElementTree.fromstring(body)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    origin = "RSS"
    result = []
    for node in (list(root.iter("item")) + list(root.iter("entry")))[:35]:
        link = next((element.get("href") or element.text or "" for element in node.findall("link")
                     if element.get("rel", "alternate") == "alternate"), "")
        match = publisher(link.strip())
        if not match:
            continue
        try:
            date = date_value(node.findtext("pubDate") or node.findtext("published") or node.findtext("updated"),
                              now, parse_date)
        except ValueError:
            continue
        summary = (node.findtext("description") or node.findtext("summary") or "")[:2400]
        result.append(Lead(match[0], (node.findtext("title") or "")[:250], date, origin, summary))
    return result


def hacker_news(get, now):
    base = "https://hacker-news.firebaseio.com/v0/"
    ids = json.loads(get(base + "topstories.json"))

    def item(story_id):
        payload = json.loads(get(base + f"item/{story_id}.json"))
        match = publisher(payload.get("url", "")) if isinstance(payload, dict) else None
        if match and (payload.get("score") or 0) >= 30 and type(payload.get("time")) is int:
            return Lead(match[0], str(payload.get("title", ""))[:250],
                        datetime.fromtimestamp(payload["time"], timezone.utc), "Hacker News")
        return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [lead for lead in pool.map(item, [i for i in ids[:8] if type(i) is int]) if lead]


class ArticleMetadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.articles = 0
        self.paragraph = None
        self.paragraphs = []
        self.structured = []
        self.script = None
        self.images = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script" and attributes.get("type") == "application/ld+json":
            self.script = []
        if tag == "article":
            self.articles += 1
        if tag == "p" and self.articles and len(self.paragraphs) < 12:
            self.paragraph = []
        if tag in {"img", "source"} and self.articles and len(self.images) < 12:
            src = attributes.get("data-src") or attributes.get("src")
            if not src or src.startswith("data:"):
                srcset = attributes.get("srcset") or attributes.get("data-srcset") or ""
                sources = [entry.strip().split()[0] for entry in srcset.split(",") if entry.strip()]
                src = sources[-1] if sources else ""
            if src:
                self.images.append(src)
        if tag != "meta":
            return
        field = attributes.get("property") or attributes.get("name")
        if field in {"og:title", "og:description", "description", "article:published_time",
                     "og:image", "og:image:secure_url", "og:image:alt", "twitter:image"}:
            self.meta.setdefault(field, attributes.get("content") or "")

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data[:100_000])
            return
        if self.paragraph is not None:
            self.paragraph.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            raw = "".join(self.script)
            self.script = None
            if len(raw) <= 100_000:
                try:
                    self.structured.append(json.loads(raw))
                except ValueError:
                    pass
        if tag == "p" and self.paragraph is not None:
            text = " ".join("".join(self.paragraph).split())
            if len(text) >= 70:
                self.paragraphs.append(text[:680])
            self.paragraph = None
        if tag == "article" and self.articles:
            self.articles -= 1
            self.paragraph = None

    def article_record(self):
        pending = list(self.structured)
        for _ in range(120):
            if not pending:
                break
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node[:30])
            elif isinstance(node, dict):
                kinds = node.get("@type", [])
                if isinstance(kinds, str):
                    kinds = [kinds]
                if isinstance(kinds, list) and any(
                        kind in ("Article", "NewsArticle", "ReportageNewsArticle") for kind in kinds):
                    return node
                if "@graph" in node:
                    pending.append(node["@graph"])
        return {}


def article_evidence(get, lead, now, parse_date):
    parser = ArticleMetadata()
    parser.feed(get(lead.url).decode("utf-8", "replace"))
    article = parser.article_record()
    def safe(key):
        value = article.get(key)
        return value if isinstance(value, str) else ""

    title = " ".join((safe("headline") or parser.meta.get("og:title", "")).split())[:250]
    summary = safe("description") or parser.meta.get("og:description") or parser.meta.get("description") or ""
    article_body = " ".join(safe("articleBody").split())[:6200]
    publicly_accessible = str(article.get("isAccessibleForFree", True)).casefold() != "false"
    material = ([article_body] if article_body else parser.paragraphs) if publicly_accessible else []
    notes = "\n".join(dict.fromkeys([" ".join(summary.split()), *material]))[:6200].strip()
    if not title or len(notes) < 70 or notes.casefold() == title.casefold():
        return None
    date = date_value(safe("datePublished") or parser.meta.get("article:published_time"), lead.date, parse_date)
    if not now - timedelta(days=3) <= date <= now + timedelta(minutes=5):
        return None
    photos = publisher_photos(article, lead.url)
    references = publisher_reference_images(article, parser.meta, parser.images, lead.url)
    return title, notes, date, photos, references
