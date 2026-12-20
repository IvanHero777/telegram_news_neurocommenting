"""Connect the TelegramTool channel collector to this mini app's accounts and proxy."""
import asyncio
import re
import threading
import time

from proxy_gate import ProxyBlocked, ProxyGate
from tools.discover_chats import handles, youtube_api_key, youtube_handles


_lock = threading.Lock()
_cache = {}


def find_channels(accounts, gate, topic, record_discussions, *, refresh=False, account_ids=None, report=None):
    direct = sorted(handles(topic) | set(re.findall(r"@([A-Za-z][A-Za-z0-9_]{3,31})\b", topic)))[:1]
    if len(topic.strip()) < 3:
        raise ValueError("Укажи тематику канала или его @username.")
    key = (topic.casefold(), tuple(account_ids or ()))
    gate.require()
    with _lock:
        cached = _cache.get(key)
    if not refresh and cached and cached[0] > time.monotonic():
        return [dict(channel) for channel in cached[1]]

    def youtube_lookup(queries):
        if direct:
            return []
        api_key = youtube_api_key()
        if not api_key:
            return []
        isolated = ProxyGate(gate.url, lambda _: None)
        try:
            isolated.check(recover=True)
            return sorted(youtube_handles(api_key, queries, isolated))
        except (RuntimeError, ValueError, OSError, ProxyBlocked):
            return []

    async def youtube(queries):
        return await asyncio.to_thread(youtube_lookup, queries)

    items = {}
    unavailable = {}

    def closed(channel):
        unavailable[channel["chat_id"]] = channel

    search = {"kind": "channels", "filters": {
        "keywords": topic, "source_days": 0 if direct else 30, "comments_only": True,
        "direct": direct[0] if direct else None,
    }}
    if report is not None:
        search["report"] = report
    accounts.search_comment_sources(search, items, youtube, closed, account_ids=account_ids)
    gate.require()
    channels = [dict(item, title=item["name"]) for item in items.values()]
    record_discussions(channels, unavailable.values())
    if channels or unavailable:
        with _lock:
            if len(_cache) >= 64:
                _cache.pop(next(iter(_cache)))
            _cache[key] = time.monotonic() + 300, [dict(channel) for channel in channels]
    return channels
