"""Use Workers AI when the primary news providers cannot complete a text request."""

from datetime import datetime, time as wall_time, timedelta, timezone
import json
import re
import subprocess
import time

MODELS = ("@cf/openai/gpt-oss-120b", "@cf/google/gemma-4-26b-a4b-it", "@cf/zai-org/glm-4.7-flash")
ACCOUNT = re.compile(r"[a-fA-F0-9]{32}")
TOKEN = re.compile(r"[A-Za-z0-9_.-]{30,200}")


def valid_access(account_id, token):
    return bool(isinstance(account_id, str) and ACCOUNT.fullmatch(account_id)
                and isinstance(token, str) and TOKEN.fullmatch(token))


class WorkersAI:
    def __init__(self, curl, gate, credential, db=None):
        self.curl, self.gate, self.db = curl, gate, db
        self.account_id = self.token = ""
        self.resume_at = {}
        if credential.is_file():
            try:
                config = json.loads(credential.read_text(encoding="utf-8"))
                account_id, token = config.get("account_id"), config.get("token")
                if valid_access(account_id, token):
                    self.account_id, self.token = account_id, token
                elif config:
                    print("Newsdesk Cloudflare configuration is incomplete", flush=True)
            except (OSError, ValueError, AttributeError):
                print("Newsdesk Cloudflare credential could not be read", flush=True)
        if db is not None:
            self.resume_at.update({name.removeprefix("cloudflare_resume:"): value for name, value in db.execute(
                "SELECT name,value FROM newsdesk_state WHERE name LIKE 'cloudflare_resume:%'"
            )})

    def pause(self, model, when):
        self.resume_at[model] = when
        if self.db is not None:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO newsdesk_state VALUES (?,?)",
                                ("cloudflare_resume:" + model, when))

    def call(self, messages, tokens, limit, stage, *, models=MODELS):
        if not self.token or self.resume_at.get("account", 0) > time.time():
            return None
        from proxy_gate import ProxyBlocked
        from telegram_bot import proxy_curl

        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/v1/chat/completions"
        for model in models:
            if self.resume_at.get(model, 0) > time.time():
                continue
            payload = {"model": model, "messages": messages, "max_completion_tokens": tokens,
                       "response_format": {"type": "json_object"}, "options": {"rejectIfBusy": True}}
            options = [
                "header = " + json.dumps("Authorization: Bearer " + self.token),
                'header = "Content-Type: application/json"',
                "data = " + json.dumps(json.dumps(payload, ensure_ascii=True)),
                'max-filesize = 180000',
                'write-out = "\\n%{http_code}"',
            ]
            try:
                response = proxy_curl(self.curl, self.gate.url, url, 25, options, self.gate)
                if response.returncode:
                    raise OSError("Cloudflare transport failed")
                raw, _, status = response.stdout.rpartition("\n")
                result = json.loads(raw)
                if status != "200":
                    errors = result.get("errors", []) if isinstance(result, dict) else []
                    codes = {str(error.get("code")) for error in errors if isinstance(error, dict)}
                    chat_error = result.get("error") if isinstance(result, dict) else None
                    if isinstance(chat_error, dict):
                        codes.add(str(chat_error.get("code", "")))
                    numeric_codes = sorted(code for code in codes if code.isdecimal())
                    detail = f" codes={','.join(numeric_codes)}" if numeric_codes else ""
                    print(f"Newsdesk {stage} Cloudflare {model} HTTP {status if status.isdecimal() else 'unknown'}",
                          detail, flush=True)
                    daily_limit = "3036" in codes or (
                        "4006" in codes and "daily free allocation" in json.dumps(result).casefold()
                    )
                    if daily_limit:
                        tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
                        reset = datetime.combine(tomorrow, wall_time(), tzinfo=timezone.utc).timestamp() + 5
                        self.pause("account", reset)
                        print("Newsdesk Cloudflare daily account quota exhausted; paused until 00:00 UTC", flush=True)
                        return None
                    if status in {"401", "402"} or "3023" in codes:
                        self.pause("account", time.time() + 480)
                        return None
                    self.pause(model, time.time() + (480 if status in {"403", "404", "410"} else 45))
                    continue
                choice = result["choices"][0]
                content = choice["message"]["content"].strip()
                content = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", content, flags=re.I)
                if not content or len(content) > limit or choice.get("finish_reason") == "length":
                    raise ValueError("Incomplete Cloudflare response")
                parsed = json.loads(content)
                if not isinstance(parsed, dict):
                    raise ValueError("Expected Cloudflare JSON object")
            except ProxyBlocked:
                raise
            except (OSError, subprocess.TimeoutExpired):
                self.gate.check(recover=True)
                self.pause(model, time.time() + 60)
                print(f"Newsdesk {stage} Cloudflare {model} transport failed", flush=True)
                continue
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                print(f"Newsdesk {stage} Cloudflare {model} returned no usable result", flush=True)
                self.pause(model, time.time() + 25)
                continue
            print(f"Newsdesk {stage} completed with Cloudflare {model}", flush=True)
            return parsed
        return None
