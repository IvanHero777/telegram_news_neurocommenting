"""Validate the Telegram owner on the public Mini App routes."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


def owner_from_init_data(raw, token, owners):
    if not raw or not token or len(raw) > 8192:
        return None
    try:
        pairs = parse_qsl(raw, strict_parsing=True, max_num_fields=32)
        values = dict(pairs)
        if len(values) != len(pairs):
            return None
        received = values.pop("hash")
        if len(received) != 64 or not received.isascii():
            return None
        text = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        key = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
        expected = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            return None
        if not -60 <= time.time() - int(values["auth_date"]) <= 3600:
            return None
        user_id = json.loads(values["user"])["id"]
        return user_id if type(user_id) is int and user_id in owners else None
    except (KeyError, TypeError, ValueError):
        return None
