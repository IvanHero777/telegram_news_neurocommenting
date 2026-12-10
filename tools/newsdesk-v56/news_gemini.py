"""Generate and review editorial text through the Gemini API."""

import base64
from datetime import datetime, time as wall_time, timedelta
from hashlib import sha256
import json
import re
import subprocess
import time
from zoneinfo import ZoneInfo

from proxy_gate import ProxyBlocked

from telegram_bot import proxy_curl


MODEL = "gemini-3.5-flash-lite"
PRIMARY_TEXT_MODEL = "gemini-3.8-flash"
FLASH_FALLBACK = "gemini-2.5-flash"
MODELS = (MODEL, "gemini-3.1-flash-lite", "gemma-4-26b-a4b-it", FLASH_FALLBACK)
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"


class GeminiError(ValueError):
    def __init__(self, status, quota="", delay=0):
        self.status = status
        self.quota = quota
        self.delay = delay
        super().__init__(f"Gemini HTTP {status}")

    @classmethod
    def from_response(cls, status, raw):
        quota, delay = "", 0
        try:
            details = json.loads(raw)["error"].get("details", [])
            for detail in details:
                for violation in detail.get("violations", []):
                    name = violation.get("quotaId", "")
                    if re.fullmatch(r"[a-zA-Z0-9_]{1,140}", name):
                        if not quota or "PerDay" in name:
                            quota = name
                retry = re.fullmatch(r"(\d+(?:\.\d+)?)s", detail.get("retryDelay", ""))
                if retry:
                    delay = max(delay, float(retry[1]))
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        return cls(status, quota, delay)


def editorial_json(curl, gate, key, messages, tokens, limit, images=(), model=MODEL):
    if model not in (*MODELS, PRIMARY_TEXT_MODEL):
        raise ValueError("Unexpected Google model")
    system = [message["content"] for message in messages if message["role"] == "system"]
    contents = [{"role": "model" if message["role"] == "assistant" else "user",
                 "parts": [{"text": message["content"]}]}
                for message in messages if message["role"] != "system"]
    for label, image in images:
        contents[-1]["parts"].append({"text": label})
        contents[-1]["parts"].append({"inlineData": {
            "mimeType": "image/jpeg", "data": base64.b64encode(image).decode("ascii"),
        }})
    payload = {
        "systemInstruction": {"parts": [{"text": text} for text in system]},
        "contents": contents,
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": tokens},
    }
    if model == PRIMARY_TEXT_MODEL:
        payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "MEDIUM"}
        payload["generationConfig"]["maxOutputTokens"] = tokens + 3500
    elif images and model in (MODEL, "gemini-3.1-flash-lite"):
        payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
    elif model == FLASH_FALLBACK:
        payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
    options = [
        "header = " + json.dumps("x-goog-api-key: " + key),
        'header = "Content-Type: application/json"',
        "data = " + json.dumps(json.dumps(payload, ensure_ascii=True)),
        'max-filesize = 180000',
        'write-out = "\\n%{http_code}"',
    ]
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    timeout = 40 if model == PRIMARY_TEXT_MODEL else 25
    response = proxy_curl(curl, gate.url, endpoint, timeout, options, gate)
    if response.returncode:
        raise OSError("Gemini transport failed")
    raw, _, status = response.stdout.rpartition("\n")
    if status != "200":
        raise GeminiError.from_response(int(status) if status.isdecimal() else 0, raw)
    try:
        candidate = json.loads(raw)["candidates"][0]
        if candidate.get("finishReason") != "STOP":
            raise ValueError("Incomplete Gemini response")
        text = "".join(part["text"] for part in candidate["content"]["parts"]
                       if not part.get("thought") and isinstance(part.get("text"), str)).strip()
        if not text or len(text) > limit:
            raise ValueError("Unexpected Gemini response length")
        result = json.loads(text)
        if not isinstance(result, dict):
            raise ValueError("Expected Gemini JSON object")
        return result
    except (KeyError, IndexError, AttributeError, TypeError) as error:
        raise ValueError("Unexpected Gemini response") from error


class GeminiRouter:
    def __init__(self, curl, gate, key, db=None):
        self.curl, self.gate, self.key, self.db = curl, gate, key, db
        self.resume_at = {}
        if db is not None:
            db.execute("""CREATE TABLE IF NOT EXISTS gemini_results (
                fingerprint TEXT PRIMARY KEY, result TEXT NOT NULL, created REAL NOT NULL
            )""")
            with db:
                db.execute("DELETE FROM gemini_results WHERE created < ?", (time.time() - 3 * 3600,))
            self.resume_at = {
                name.removeprefix("gemini_resume:"): value for name, value in db.execute(
                    "SELECT name,value FROM newsdesk_state WHERE name LIKE 'gemini_resume:%'"
                )
            }

    def pause(self, model, error):
        if error.status == 429:
            delay = error.delay or 65
            if "PerDay" in error.quota:
                zone = ZoneInfo("America/Los_Angeles")
                now = datetime.now(zone)
                midnight = datetime.combine(now.date() + timedelta(days=1), wall_time(), tzinfo=zone)
                delay = max(delay, midnight.timestamp() - now.timestamp() + 5)
        elif error.status in (401, 403, 404):
            delay = 480
        elif error.status in (502, 503, 504):
            delay = min(900, max(90, error.delay))
        else:
            delay = 25
        when = time.time() + min(delay, 90000)
        self.resume_at[model] = when
        if self.db is not None:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO newsdesk_state VALUES (?,?)",
                                ("gemini_resume:" + model, when))
        return int(max(0, when - time.time()))

    def call(self, messages, tokens, limit, stage, images=(), *, models=MODELS):
        if not self.key:
            return None
        request = json.dumps(
            [messages, tokens, limit, [(label, sha256(image).hexdigest()) for label, image in images]],
            ensure_ascii=False, sort_keys=True,
        )
        for model in models:
            fingerprint = sha256((model + "\n" + request).encode("utf-8")).hexdigest()
            if self.db is not None:
                cached = self.db.execute("SELECT result FROM gemini_results WHERE fingerprint=?",
                                         (fingerprint,)).fetchone()
                if cached:
                    print(f"Newsdesk {stage} reused a result from {model}", flush=True)
                    return json.loads(cached[0])
            if self.resume_at.get(model, 0) > time.time():
                continue
            try:
                result = editorial_json(self.curl, self.gate, self.key, messages, tokens, limit, images, model)
            except ProxyBlocked:
                raise
            except GeminiError as error:
                retry_in = self.pause(model, error)
                detail = f" ({error.quota})" if error.quota else ""
                print(f"Newsdesk {stage} {model} HTTP {error.status}{detail}, retry in {retry_in}s", flush=True)
            except (OSError, subprocess.TimeoutExpired):
                self.gate.check(recover=True)
                self.pause(model, GeminiError(503))
                print(f"Newsdesk {stage} {model} transport failed", flush=True)
            except ValueError:
                if model == PRIMARY_TEXT_MODEL:
                    self.pause(model, GeminiError(503))
                print(f"Newsdesk {stage} {model} returned no usable result", flush=True)
            else:
                if self.db is not None:
                    with self.db:
                        self.db.execute("INSERT OR REPLACE INTO gemini_results VALUES (?,?,?)",
                                        (fingerprint, json.dumps(result, ensure_ascii=False), time.time()))
                print(f"Newsdesk {stage} completed with {model}", flush=True)
                return result
        return None
