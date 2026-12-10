"""Text inference and cooldowns for the news providers."""

import base64
from datetime import datetime, time as wall_time, timedelta, timezone
import json
import re
import subprocess
import time

from proxy_gate import ProxyBlocked
from telegram_bot import proxy_curl


OPENROUTER_SUPER = "nvidia/nemotron-3.5-super-vl:free"
OPENROUTER_ULTRA = "nvidia/nemotron-3-ultra-550b-a55b:free"
OPENROUTER_GEMMA = "google/gemma-4-31b-it:free"
GROQ_QWEN = "qwen/qwen3.8-27b"
ENDPOINTS = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
}


def rate_limit_delay(raw, retry_after, rate_reset, now):
    source, headers = "", {}
    try:
        metadata = json.loads(raw)["error"]["metadata"]
        source = metadata.get("limit_source", "")
        headers = {str(key).lower(): str(value) for key, value in metadata.get("headers", {}).items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    retry_after = retry_after.strip() or headers.get("retry-after", "")
    rate_reset = rate_reset.strip() or headers.get("x-ratelimit-reset", "")
    upstream = source == "upstream_provider_shared_pool"
    shared = isinstance(source, str) and source.startswith("openrouter_free_tier")
    delay = 720 if upstream else 65
    if re.fullmatch(r"[0-9]{1,6}", retry_after.strip()):
        delay = max(5, int(retry_after))
    if shared and re.fullmatch(r"[0-9]{10,13}", rate_reset):
        reset = int(rate_reset)
        if reset >= 10**12:
            reset /= 1000
        delay = max(delay, reset - now + 5)
    elif source in {"openrouter_free_tier_daily", "openrouter_free_tier_per_day"}:
        tomorrow = datetime.fromtimestamp(now, timezone.utc).date() + timedelta(days=1)
        delay = max(delay, datetime.combine(tomorrow, wall_time(), tzinfo=timezone.utc).timestamp() - now + 5)
    reason = "upstream capacity" if upstream else f"OpenRouter account quota: {source}" if shared else "rate limit"
    return shared, min(90000, delay), reason


class ChatInference:
    def __init__(self, curl, gate, keys, db):
        self.curl, self.gate, self.keys, self.db = curl, gate, keys, db
        self.resume_at = {}
        if db is not None:
            self.resume_at.update(db.execute(
                "SELECT name,value FROM newsdesk_state WHERE name LIKE 'chat_resume:%'"
            ))

    def pause(self, name, seconds):
        until = time.time() + seconds
        self.resume_at[name] = until
        if self.db is not None:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO newsdesk_state VALUES (?,?)", (name, until))

    def call(self, provider, model, messages, tokens, limit, stage, *, images=()):
        key = self.keys.get(provider)
        provider_state = f"chat_resume:{provider}"
        model_state = f"{provider_state}:{model}"
        now = time.time()
        if not key or max(self.resume_at.get(provider_state, 0), self.resume_at.get(model_state, 0)) > now:
            return None

        if images:
            parts = [{"type": "text", "text": messages[-1]["content"]}]
            for label, image in images:
                parts.append({"type": "text", "text": label})
                parts.append({"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii"),
                }})
            messages = [*messages[:-1], {**messages[-1], "content": parts}]
        payload = {"model": model, "messages": messages, "max_tokens": tokens + 2500}
        if provider == "openrouter":
            if not model.endswith(":free"):
                raise ValueError("Only free OpenRouter model IDs are allowed")
            payload["provider"] = {"max_price": {"prompt": 0, "completion": 0}}
        if model != OPENROUTER_ULTRA:
            payload["response_format"] = {"type": "json_object"}
        if provider == "groq":
            payload["max_completion_tokens"] = payload.pop("max_tokens")
            payload.update(reasoning_effort="medium", reasoning_format="hidden")

        options = [
            "header = " + json.dumps("Authorization: Bearer " + key),
            'header = "Content-Type: application/json"',
            "data = " + json.dumps(json.dumps(payload, ensure_ascii=True)),
            'max-filesize = 180000',
            'write-out = "\\n%{http_code}\\n%header{retry-after}\\n%header{x-ratelimit-reset}"',
        ]
        try:
            response = proxy_curl(self.curl, self.gate.url, ENDPOINTS[provider], 30, options, self.gate)
            if response.returncode:
                raise OSError("Model transport failed")
        except ProxyBlocked:
            raise
        except (OSError, subprocess.TimeoutExpired):
            self.gate.check(recover=True)
            self.pause(model_state, 60)
            print(f"Newsdesk {stage} {model} transport failed", flush=True)
            return None
        raw, status, retry_after, rate_reset = response.stdout.rsplit("\n", 3)
        if status != "200":
            delay = 480 if status in {"401", "402", "403", "404"} else 65
            shared = status in {"401", "402"}
            detail = ""
            if status == "429":
                shared, delay, reason = rate_limit_delay(raw, retry_after, rate_reset, time.time())
                detail = f" ({reason}, retry in {int(delay)}s)"
            elif status in {"502", "503", "504"}:
                delay = min(900, max(90, int(retry_after))) if re.fullmatch(r"[0-9]{1,6}", retry_after) else 90
                detail = f" (temporarily unavailable, retry in {delay}s)"
            scope = provider_state if shared else model_state
            self.pause(scope, delay)
            print(f"Newsdesk {stage} {model} HTTP {status}{detail}", flush=True)
            return None
        try:
            choice = json.loads(raw)["choices"][0]
            content = choice["message"]["content"].strip()
            content = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", content, flags=re.I)
            if choice.get("finish_reason") == "length" or len(content) > limit:
                raise ValueError("Incomplete model response")
            result = json.loads(content)
            if not isinstance(result, dict):
                raise ValueError("Expected a JSON object")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            self.pause(model_state, 30)
            print(f"Newsdesk {stage} {model} returned no usable result", flush=True)
            return None
        print(f"Newsdesk {stage} completed with {model} via {provider}", flush=True)
        return result
