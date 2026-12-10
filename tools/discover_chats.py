"""Find public entrepreneur groups for review using Telegram and YouTube."""

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
import threading
import time
from urllib.parse import urlencode

QUERIES = ("предприниматели чат", "малый бизнес чат", "бизнес сообщество",
           "владельцы бизнеса", "клуб предпринимателей", "самозанятые чат")
DATA_DIR = Path("/var/lib/outreach")
BUSINESS = re.compile(r"\b(?:предпринимател|бизнес|самозанят|стартап|поставщик|продаж|маркетплейс)\w*")
JUNK = re.compile(r"взаимопиар|накрутка|ставки на спорт|криптосигнал")
TG_LINK = re.compile(
    r"(?<![\w.@/-])(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?"
    r"([a-z][a-z0-9_]{4,31})(?![a-z0-9_])", re.I
)
RESERVED_PATHS = {"addemoji", "addlist", "addstickers", "boost", "contact",
                  "invoice", "joinchat", "proxy", "resolve", "share"}


def normalize_queries(values):
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(
        " ".join(value.casefold().split()) for value in values
        if isinstance(value, str) and re.fullmatch(r"[а-яё0-9 -]{4,80}", value.casefold())
    ))


def create_gate():
    from proxy_gate import ProxyGate
    from telegram_bot import credentials

    _, proxy = credentials(DATA_DIR)
    gate = ProxyGate(proxy, lambda _detail: None)
    gate.check(recover=True)
    return gate


def groq_keyword_response(seeds, recent, gate):
    from groq_ai import complete_text

    return complete_text(DATA_DIR, gate, [
        {"role": "system", "content": (
            "Подбирай русскоязычные фразы для поиска публичных Telegram-сообществ и видео YouTube. "
            "Аудитория — предприниматели, владельцы малого бизнеса и самозанятые, которым интересен "
            "поиск клиентов для своих товаров и услуг. Предлагай запросы для поиска обсуждений "
            "продаж, маркетинга, предпринимательских клубов и отраслевых бизнес-сообществ. "
            "Исключай взаимопиар и накрутку. Верни JSON-объект с массивом keywords из шести "
            "новых коротких фраз, без Markdown и ссылок."
        )},
        {"role": "user", "content": json.dumps({"seed": seeds, "exclude": recent}, ensure_ascii=False)},
    ], 1024, max_output=2000, json_output=True)


def search_queries(seeds, history_path, gate, generate=None):
    from proxy_gate import ProxyBlocked

    gate.require()
    try:
        recent = normalize_queries(json.loads(history_path.read_text()))[-36:]
    except (OSError, ValueError):
        recent = []
    try:
        response = json.loads(generate(seeds, recent) if generate is not None
                              else groq_keyword_response(seeds, recent, gate))
        generated = normalize_queries(response.get("keywords")) if isinstance(response, dict) else []
    except ProxyBlocked:
        raise
    except (OSError, ValueError, RuntimeError, ImportError):
        gate.require()
        print("Groq недоступен. Используются базовые поисковые фразы.", file=sys.stderr)
        return seeds
    gate.require()
    excluded = {*recent, *normalize_queries(seeds)}
    fresh = [phrase for phrase in generated if phrase not in excluded and not JUNK.search(phrase)][:6]
    if fresh:
        with NamedTemporaryFile(dir=history_path.parent, mode="w", encoding="utf-8", delete=False) as out:
            json.dump((recent + fresh)[-36:], out, ensure_ascii=False)
        Path(out.name).replace(history_path)
    return [*fresh, *seeds]


def handles(text):
    return {name.casefold() for name in TG_LINK.findall(text)} - RESERVED_PATHS


def youtube_request(resource, key, gate, **params):
    from proxy_gate import ProxyBlocked
    from telegram_bot import proxy_curl

    gate.require()
    curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
    if not curl:
        raise RuntimeError("Для связи с YouTube через прокси нужен curl.")
    url = "https://www.googleapis.com/youtube/v3/" + resource + "?" + urlencode(params)
    options = ["header = " + json.dumps(f"X-Goog-Api-Key: {key}"),
               'write-out = "\\n%{http_code}"']
    try:
        response = proxy_curl(curl, gate.url, url, 12, options, gate)
    except (OSError, subprocess.TimeoutExpired):
        gate.trip(source="discovery YouTube transport failure")
        raise ProxyBlocked(gate.fault) from None
    if response.returncode:
        gate.trip(source="discovery YouTube transport failure")
        raise ProxyBlocked(gate.fault)
    gate.require()
    body, _, status = response.stdout.rpartition("\n")
    if status != "200":
        raise RuntimeError(f"YouTube API вернул HTTP {status or 'unknown'}")
    try:
        return json.loads(body).get("items", [])
    except (ValueError, AttributeError):
        raise RuntimeError("YouTube API вернул неожиданный ответ.") from None


def youtube_handles(key, queries, gate):
    video_ids = set()
    for query in queries[:3]:
        videos = youtube_request("search", key, gate, part="snippet", type="video",
                                 relevanceLanguage="ru", maxResults=8, q=query)
        video_ids.update(video["id"]["videoId"] for video in videos)
    if not video_ids:
        return set()
    videos = youtube_request("videos", key, gate, part="snippet", id=",".join(sorted(video_ids)))
    return {name for video in videos for name in handles(video["snippet"].get("description", ""))}


def youtube_api_key():
    configured = os.environ.get("DISCOVERY_YOUTUBE_API_KEY", "").strip()
    path = DATA_DIR / "discovery-youtube-token.dat"
    if configured or not path.is_file():
        return configured
    from telegram_bot import reveal_secret

    return reveal_secret(path.read_text(encoding="ascii").strip())


def topic_count(messages, cutoff):
    return sum(
        message.date >= cutoff and bool(BUSINESS.search(message.raw_text.casefold()))
        for message in messages if message.date and message.raw_text
    )


async def discover(client, queries, suggested, min_members, limit):
    from telethon.errors import FloodPremiumWaitError, FloodWaitError

    cooldown = DATA_DIR / "discovery-telegram-cooldown.json"
    try:
        retry_at = float(json.loads(cooldown.read_text())["retry_at"])
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        retry_at = 0
    if retry_at > time.time():
        until = datetime.fromtimestamp(retry_at, timezone.utc).isoformat(timespec="seconds")
        raise RuntimeError(f"Telegram просит подождать до {until}.")
    try:
        return await _discover(client, queries, suggested, min_members, limit)
    except (FloodWaitError, FloodPremiumWaitError) as error:
        seconds = int(error.seconds)
        method = type(getattr(error, "request", None)).__name__
        until = time.time() + seconds
        with NamedTemporaryFile(dir=DATA_DIR, mode="w", encoding="utf-8", delete=False) as out:
            json.dump({"retry_at": until, "seconds": seconds, "request": method}, out)
        temporary = Path(out.name)
        try:
            temporary.replace(cooldown)
        finally:
            temporary.unlink(missing_ok=True)
        raise RuntimeError(f"Telegram вернул {type(error).__name__} на {method}: пауза {seconds} сек.") from None


async def _discover(client, queries, suggested, min_members, limit):
    from telethon.errors import FloodPremiumWaitError, FloodWaitError, RPCError
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.functions.contacts import SearchRequest
    from telethon.tl.types import Channel

    candidates = {}
    sources = defaultdict(set)
    for query in queries:
        response = await client(SearchRequest(q=query[:100], limit=20))
        for group in response.chats:
            name = (getattr(group, "username", None) or "").casefold()
            if name and isinstance(group, Channel) and group.megagroup:
                candidates.setdefault(name, group)
                sources[name].add("telegram")
    extra = sorted(suggested - candidates.keys())
    for name in suggested:
        sources[name].add("youtube")
    search_order = (
        name for pair in zip_longest(candidates, extra) for name in pair if name is not None
    )

    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    rows = []
    seen_groups = set()
    for name in search_order:
        if len(rows) >= limit:
            break
        try:
            group = candidates.get(name)
            if group is None:
                group = await client.get_entity(name)
            if not isinstance(group, Channel) or not group.megagroup or not group.username:
                continue
            if group.id in seen_groups:
                continue
            seen_groups.add(group.id)
            full = (await client(GetFullChannelRequest(group))).full_chat
            members = getattr(full, "participants_count", None) or group.participants_count or 0
            metadata = f"{group.title} {full.about or ''}".casefold()
            if members < min_members or JUNK.search(metadata):
                continue
            messages = await client.get_messages(group, limit=25)
            topical = topic_count(messages, cutoff)
            if topical < (1 if BUSINESS.search(metadata) else 3):
                continue
            newest = max(message.date for message in messages if message.date)
        except (FloodWaitError, FloodPremiumWaitError):
            raise
        except (RPCError, ValueError) as error:
            print(f"Проверка публичной группы пропущена ({type(error).__name__}).", file=sys.stderr)
            continue
        rows.append({"title": group.title, "url": f"https://t.me/{group.username}",
                     "members": members, "recent_topic_messages": topical,
                     "last_activity": newest.isoformat(), "sources": sorted(sources[name]),
                     "publication_status": "requires_permission_review"})
    return sorted(rows, key=lambda row: (row["recent_topic_messages"], row["members"]), reverse=True)


async def run(args):
    from accounts import create_client
    from proxy_gate import ProxyBlocked

    api_id = os.environ.get("DISCOVERY_TELEGRAM_API_ID")
    api_hash = os.environ.get("DISCOVERY_TELEGRAM_API_HASH")
    session = os.environ.get("DISCOVERY_TELEGRAM_SESSION")
    if not all((api_id, api_hash, session)) or not Path(session).is_file() or not session.endswith(".session"):
        raise ValueError("Нужна отдельная авторизованная Telegram-сессия для поиска и её API-параметры.")
    youtube_key = "" if args.telegram_only else youtube_api_key()
    if not args.telegram_only and not youtube_key:
        raise ValueError("Для второго источника укажи DISCOVERY_YOUTUBE_API_KEY.")
    gate = create_gate()
    stop = threading.Event()
    monitor = threading.Thread(target=gate.monitor, args=(stop,), daemon=True)
    monitor.start()
    loop = asyncio.get_running_loop()
    client = None
    try:
        try:
            with gate.track(asyncio.current_task, lambda task: loop.call_soon_threadsafe(task.cancel)):
                queries = await asyncio.to_thread(search_queries, args.keyword or QUERIES,
                                                  DATA_DIR / "discovery-query-history.json", gate)
                suggested = set() if args.telegram_only else await asyncio.to_thread(
                    youtube_handles, youtube_key, queries, gate)
                gate.require()
                client = create_client(session, int(api_id), api_hash, gate.url, receive_updates=False)
                await client.connect()
                if not await client.is_user_authorized():
                    raise ValueError("Telegram-сессия для поиска требует авторизации.")
                gate.require()
                return await discover(client, queries, suggested, args.min_members, args.limit)
        finally:
            stop.set()
            if client is not None:
                await client.disconnect()
    except asyncio.CancelledError:
        if not gate.ready.is_set():
            raise ProxyBlocked(gate.fault or "Поиск остановлен: связь с SOCKS5 потеряна.") from None
        raise
    except (OSError, asyncio.TimeoutError):
        gate.trip(source="discovery Telegram transport failure")
        raise ProxyBlocked(gate.fault) from None
    finally:
        monitor.join(timeout=4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keyword", action="append", help="Ключевая фраза (можно повторять)")
    parser.add_argument("--min-members", type=int, default=300)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--telegram-only", action="store_true")
    parser.add_argument("--keywords-only", action="store_true", help="Проверить поисковые фразы без обращения к Telegram и YouTube")
    args = parser.parse_args()
    if args.min_members < 1 or not 1 <= args.limit <= 50:
        parser.error("Минимум участников должен быть положительным, лимит результатов — от 1 до 50.")
    try:
        if args.keywords_only:
            rows = search_queries(args.keyword or QUERIES, DATA_DIR / "discovery-query-history.json", create_gate())
        else:
            rows = asyncio.run(run(args))
    except (ValueError, RuntimeError) as error:
        parser.exit(1, str(error) + "\n")
    except Exception as error:
        parser.exit(1, f"Поиск остановлен ({type(error).__name__}).\n")
    print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
