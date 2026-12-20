"""Source collector adapted from LeoSigray/telegramTool api/miniapp_sources.py (a2e8c7c)."""
import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from telethon import utils
from telethon.errors import FloodWaitError, FrozenMethodInvalidError, RPCError
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.contacts import SearchRequest


log = logging.getLogger(__name__)
WORD_RE = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)
CYR_RE = re.compile(r"[а-яё]", re.IGNORECASE)
URL_RE = re.compile(r"(?:https?://|www\.)\S+|\b(?:t|telegram)\.me/\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{3,31}")

# Окончания для запасного стеммера (без pymorphy3). Длинные проверяются первыми.
_SUFFIXES = sorted({
    "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими", "ешь", "ете", "ите",
    "ишь", "ать", "ять", "ить", "еть", "уть", "ться", "тся", "ась", "ось", "ись",
    "ее", "ие", "ые", "ое", "ей", "ий", "ый", "ой", "ем", "им", "ым", "ом", "их", "ых",
    "ую", "юю", "ая", "яя", "ою", "ею", "ет", "ют", "ут", "ят", "ит", "ам", "ям", "ах",
    "ях", "ов", "ев", "ия", "ья", "ию", "ью", "ии", "ем", "ешь", "ут", "ют",
    "а", "я", "о", "е", "и", "ы", "у", "ю", "ь", "й",
}, key=len, reverse=True)


def _stem(word: str) -> str:
    if CYR_RE.search(word):
        for suf in _SUFFIXES:
            # основа от 2 букв: иначе «ищу» и «ищем» не сводятся к одному «ищ»
            if word.endswith(suf) and len(word) - len(suf) >= 2:
                return word[: -len(suf)]
        return word
    if len(word) > 4 and word.endswith("s"):
        return word[:-1]
    return word


class _Lemmatizer:
    def __init__(self) -> None:
        self._morph = None
        self.backend = "стеммер (pymorphy3 не установлен)"
        self._cache: dict[str, str] = {}
        try:
            import pymorphy3  # type: ignore
            self._morph = pymorphy3.MorphAnalyzer()
            self.backend = "pymorphy3"
        except Exception:  # noqa: BLE001 — нет пакета или словарей, работаем стеммером
            self._morph = None

    def lemma(self, word: str) -> str:
        w = word.lower().replace("ё", "е")
        hit = self._cache.get(w)
        if hit is not None:
            return hit
        res = w
        if self._morph is not None and CYR_RE.search(w):
            try:
                res = self._morph.parse(w)[0].normal_form.replace("ё", "е")
            except Exception:  # noqa: BLE001
                res = _stem(w)
        else:
            res = _stem(w)
        if len(self._cache) < 300_000:
            self._cache[w] = res
        return res


_LEM: _Lemmatizer | None = None


def lemmatizer() -> _Lemmatizer:
    global _LEM
    if _LEM is None:
        _LEM = _Lemmatizer()
    return _LEM


def clean(text: str) -> str:
    """Убирает ссылки и @упоминания: на тему сообщения они не влияют."""
    return MENTION_RE.sub(" ", URL_RE.sub(" ", text or ""))


def _tokens(text: str) -> list[str]:
    return WORD_RE.findall(clean(text).lower())


def lemmas(text: str) -> list[str]:
    lem = lemmatizer()
    return [lem.lemma(w) for w in _tokens(text)]


def fresh_enough(date, hours, now=None):
    if not hours:
        return True
    if date is None:
        return False
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date >= (now or datetime.now(timezone.utc)) - timedelta(hours=hours)


def phrases(search):
    cfg = search["filters"]
    raw = cfg.get("keywords") or search.get("project", "")
    return list(dict.fromkeys(p.strip()[:100] for p in re.split(r"[,;\n·]+", raw) if p.strip()))[:5]


def words(text):
    return set(lemmas(re.sub(r"[_@]", " ", text.casefold())))


def topic_match(queries, text):
    metadata = words(text)
    scores = [(len(terms & metadata) / len(terms), q)
              for q in queries if (terms := words(q))]
    return max(scores, key=lambda pair: pair[0], default=(0, ""))


@dataclass
class SourcePass:
    initial_count: int
    plan: tuple[list[str], list[str]] | None = None
    phrase_hits: dict[str, list[int]] = field(default_factory=dict)
    # Метаданные сохраняем только для порядка; Telegram entity/access_hash не переносим.
    telegram_hits: dict[int, tuple[str, float]] = field(default_factory=dict)
    inspected: set[int] = field(default_factory=set)
    published: set[str] = field(default_factory=set)
    selection: list[int] | None = None
    youtube_task: asyncio.Task | None = None
    youtube_names: list[str] | None = None
    youtube_pos: int = 0
    youtube_id: int | None = None
    misses: dict[str, int] = field(default_factory=lambda: dict.fromkeys(
        ("topic", "city", "size", "activity", "spam", "excluded", "comments", "access"), 0))
    about_budget: float = 8.0  # Дополнительное описание не должно задерживать выдачу надолго.

    async def close(self):
        if self.youtube_task is not None:
            if not self.youtube_task.done():
                self.youtube_task.cancel()
            await asyncio.gather(self.youtube_task, return_exceptions=True)


def recent_publications(messages):
    """Group newest-first messages into at most three distinct channel posts."""
    posts = {}
    for message in messages:
        if not getattr(message, "post", False) or getattr(message, "action", None):
            continue
        album = getattr(message, "grouped_id", None)
        key = ("album", album) if album else ("post", message.id)
        if key not in posts and len(posts) == 3:
            break
        posts.setdefault(key, []).append(message)
    return list(posts.values())


def open_post(publications):
    for publication in publications:
        for message in publication:
            if getattr(getattr(message, "replies", None), "comments", False):
                return message
    return None


async def latest_publications(client, channel, messages):
    posts = recent_publications(messages)
    if len(messages) >= 8 and (len(posts) < 3 or
            (posts and getattr(posts[-1][-1], "grouped_id", None))):
        posts = recent_publications(await client.get_messages(channel, limit=40))
    return posts


async def collect(client, search, items, youtube, *, on_found=None, on_unavailable=None, progress: SourcePass | None = None):
    cfg = search["filters"]
    groups = search["kind"] == "groups"
    continuous = search.get('deadline_at') is not None
    round_index = search.get('round_index', 0)
    own_progress = progress is None
    if progress is None:
        progress = SourcePass(len(items) if continuous else 0)
    if progress.plan is None:
        queries = discovery_queries = phrases(search)
        if round_index and discovery_queries:
            offset = round_index % len(discovery_queries)
            discovery_queries = discovery_queries[offset:] + discovery_queries[:offset]
        progress.plan = queries, discovery_queries
    queries, discovery_queries = progress.plan
    if not queries:
        return
    city = (cfg.get("city") or "").strip() if groups else ""
    required = [words(q) for q in queries]
    city_terms = words(city)
    excluded = [words(q) for q in phrases({"filters": {"keywords": cfg.get("exclude_keywords") or ""}})] if groups else []
    candidates = {}
    misses = progress.misses

    def public_name(ent):
        name = (getattr(ent, "username", None) or "").lower()
        if not re.fullmatch(r"[a-z0-9_]{4,32}", name):
            return
        if not getattr(ent, "megagroup" if groups else "broadcast", False):
            return
        if search.get("project_kind") == "channel" and name == search.get("project", "").lower().lstrip("@"):
            return
        return name

    async def prefetch_youtube():
        try:
            async with asyncio.timeout(32):
                return await youtube(discovery_queries[:3]), False
        except (TimeoutError, OSError):
            log.warning("[search-sources] YouTube недоступен, сохраняем выдачу Telegram")
            return [], True

    # HTTP-поиск не использует Telegram-аккаунт: запускаем его до обхода Telegram.
    if not groups and progress.youtube_task is None:
        progress.youtube_task = asyncio.create_task(prefetch_youtube())
    try:
        for q in discovery_queries if progress.selection is None else ():
            if q in progress.phrase_hits:
                continue
            try:
                direct = cfg.get("direct")
                if direct:
                    entities = [await client.get_entity(direct)]
                else:
                    result = await client(SearchRequest(q=f"{q} {city}".strip()[:100], limit=20))
                    entities = result.chats
                hits = []
                for ent in entities:
                    if name := public_name(ent):
                        candidates.setdefault(ent.id, ent)
                        if ent.id not in progress.telegram_hits:
                            score = topic_match(queries, f"{getattr(ent, 'title', '')} {name} {getattr(ent, 'about', '')}")[0]
                            progress.telegram_hits[ent.id] = (name, score)
                        hits.append(ent.id)
                progress.phrase_hits[q] = hits
            except (FloodWaitError, FrozenMethodInvalidError):
                raise
            except (RPCError, OSError, ValueError) as exc:
                if cfg.get("direct") and isinstance(exc, ValueError):
                    raise ValueError(f"Telegram не смог открыть @{cfg['direct']} с выбранного аккаунта.") from exc
                log.warning("[search-sources] Telegram: %s", type(exc).__name__)

        async def inspect(entries):
            for name, ent in entries:
                if not groups and len(items) - progress.initial_count >= 30:
                    return
                if name in progress.published or (continuous and name in items):
                    continue
                try:
                    title = getattr(ent, "title", "") or name
                    about = getattr(ent, "about", "") or ""
                    members = getattr(ent, "participants_count", None)
                    metadata = words(f"{title} {name} {about}")
                    topic_ok = any(term and term <= metadata for term in required)
                    full = None
                    full_needed = (members is None or not topic_ok or not city_terms <= metadata
                                   or not groups or bool(excluded and not about))
                    if full_needed:
                        full = (await client(GetFullChannelRequest(ent))).full_chat
                        about = getattr(full, "about", "") or about
                        members = getattr(full, "participants_count", None) or members
                        metadata = words(f"{title} {name} {about}")
                        topic_ok = any(term and term <= metadata for term in required)
                    if city and not city_terms <= metadata:
                        misses["city"] += 1
                        continue
                    if groups:
                        if any(term and term <= metadata for term in excluded):
                            misses["excluded"] += 1
                            continue
                        topic_score, topic_phrase = topic_match(queries, f"{title} {name} {about}")
                        topic_ok = topic_score >= cfg.get("match_min", 100) / 100
                        if not topic_ok:
                            misses["topic"] += 1
                            continue
                    minimum = cfg.get("min_members", 0)
                    if minimum and (members is None or members < minimum):
                        misses["size"] += 1
                        continue
                    messages = await client.get_messages(ent, limit=12 if groups else 8)
                    recent = [m for m in messages
                              if getattr(m, "date", None) and not getattr(m, "action", None)]
                    newest = max((m.date for m in recent), default=None)
                    texts = [" ".join((getattr(m, "message", "") or "").lower().split()) for m in recent]
                    if groups and len(texts) >= 8 and max((texts.count(t) for t in texts if t), default=0) >= len(texts) * .75:
                        misses["spam"] += 1
                        continue
                    if not cfg.get("direct") and not topic_ok and not any(term and term <= words(text) for term in required for text in texts):
                        misses["topic"] += 1
                        continue
                    channel_id = str(utils.get_peer_id(ent))
                    comments = False
                    if not groups:
                        linked = bool(getattr(full, "linked_chat_id", None))
                        if linked and recent:
                            posts = await latest_publications(client, ent, messages)
                            comments = open_post(posts) is not None
                        if cfg.get("comments_only") and not comments:
                            misses["comments"] += 1
                            if on_unavailable and (not linked or recent):
                                on_unavailable({"chat_id": channel_id, "title": title, "username": name})
                            continue
                    if not fresh_enough(newest, cfg.get("source_days", 0) * 24):
                        misses["activity"] += 1
                        continue
                    account_error = None
                    if groups and not about and not full_needed and progress.about_budget > 0:
                        # Только после допуска. Пустое/недоступное описание не отменяет карточку.
                        loop = asyncio.get_running_loop()
                        start = loop.time()
                        try:
                            async with asyncio.timeout(min(1.5, progress.about_budget)):
                                result = await client(GetFullChannelRequest(ent))
                                about = getattr(getattr(result, "full_chat", None), "about", "") or ""
                        except (FloodWaitError, FrozenMethodInvalidError) as error:
                            account_error = error
                        except (RPCError, TimeoutError, ValueError, OSError):
                            pass
                        finally:
                            progress.about_budget -= loop.time() - start
                    items[name] = {"chat_id": channel_id, "username": name,
                                   "name": title, "url": f"https://t.me/{name}", "members": members,
                                   "description": about.strip()[:1024], "last_activity": newest.isoformat() if newest else None,
                                   "sources": ["Telegram" if ent.id in progress.telegram_hits else "YouTube"],
                                   **({"comments": comments} if not groups else {"topic_score": topic_score, "topic_phrase": topic_phrase})}
                    progress.published.add(name)
                    if on_found is not None:
                        on_found()
                    if account_error is not None:
                        raise account_error
                except (FloodWaitError, FrozenMethodInvalidError):
                    raise
                except (RPCError, ValueError, OSError):
                    misses["access"] += 1

        if progress.selection is None:
            # Порядок прежних фраз не меняется при смене аккаунта и одинаковых оценках.
            ordered = list(dict.fromkeys(i for q in discovery_queries for i in progress.phrase_hits.get(q, ())))
            if cfg.get('_policy', {}).get('name', 'focused') == 'focused':
                ordered.sort(key=lambda i: -progress.telegram_hits[i][1])
            if continuous:
                ordered = [i for i in ordered if progress.telegram_hits[i][0] not in items]
            if round_index and len(ordered) > 36:
                offset = (36 * round_index) % len(ordered)
                ordered = ordered[offset:] + ordered[:offset]
            progress.selection = ordered[:36]
        for chat_id in progress.selection:
            if not groups and len(items) - progress.initial_count >= 30:
                break
            name, _ = progress.telegram_hits[chat_id]
            if chat_id in progress.inspected or name in progress.published:
                continue
            try:
                ent = candidates.get(chat_id) or await client.get_entity(name)
                if getattr(ent, 'id', None) == chat_id and public_name(ent) == name:
                    await inspect([(name, ent)])
                else:
                    misses['access'] += 1
            except (FloodWaitError, FrozenMethodInvalidError):
                raise
            except (RPCError, ValueError, OSError):
                misses['access'] += 1
            progress.inspected.add(chat_id)
        yt_error = False
        if not groups:
            assert progress.youtube_task is not None
            names, yt_error = await progress.youtube_task
            if progress.youtube_names is None:
                # Зафиксируем порцию до публикации: изменения items не сдвигают курсор.
                progress.youtube_names = [name.lower() for name in names
                                          if not continuous or name.lower() not in items][:16]
            seen = {name for name, _ in progress.telegram_hits.values()}
            while progress.youtube_pos < len(progress.youtube_names):
                if len(items) - progress.initial_count >= 30:
                    break
                name = progress.youtube_names[progress.youtube_pos]
                try:
                    if name not in seen and name not in progress.published:
                        ent = await client.get_entity(name)
                        resolved = public_name(ent)
                        if resolved and (progress.youtube_id is None or ent.id == progress.youtube_id):
                            progress.youtube_id = ent.id
                            if ent.id not in progress.telegram_hits and ent.id not in progress.inspected:
                                await inspect([(resolved, ent)])
                                progress.inspected.add(ent.id)
                        elif resolved:
                            misses['access'] += 1
                except (FloodWaitError, FrozenMethodInvalidError):
                    raise
                except (RPCError, ValueError, OSError):
                    misses["access"] += 1
                progress.youtube_id = None
                progress.youtube_pos += 1
    finally:
        if own_progress:
            await progress.close()
    candidate_count = len(progress.telegram_hits) + len(progress.inspected - progress.telegram_hits.keys())
    search_errors = len(discovery_queries) - len(progress.phrase_hits)
    log.info("[search-sources] %s: запросы=%s кандидаты=%s выдано=%s отсеяно=%s ошибок Telegram=%s",
             search["kind"], len(queries), candidate_count, len(items), misses, search_errors)
    if not progress.phrase_hits and not items and (groups or yt_error):
        raise RuntimeError("Поиск источников недоступен")

    return {"checked": min(36, candidate_count), "misses": misses, "search_errors": search_errors}
