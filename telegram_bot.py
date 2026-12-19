"""Telegram Bot API for operator commands and approved group posts."""
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from contextlib import nullcontext
from urllib.parse import urlsplit

from proxy_gate import normalize_proxy


class TelegramError(Exception):
    def __init__(self, message, code=0, retry_after=0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _windows_data(value, protect):
    if os.name != "nt":
        raise ValueError("Для этого хранилища нужен тот же пользователь Windows.")

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source = DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = DataBlob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    convert = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    ok = convert(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target))
    if not ok:
        raise ValueError("Не удалось обработать защищённые данные Windows.")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.memset(target.data, 0, target.size)
        kernel.LocalFree(target.data)


def decrypt_windows(value):
    return _windows_data(bytes.fromhex(value), protect=False).decode("utf-16-le") if value else ""


def encrypt_windows(value):
    return _windows_data(value.encode("utf-16-le"), protect=True).hex()


def _secret_cipher():
    from cryptography.fernet import Fernet

    key_path = os.environ.get("OUTREACH_SEAL_KEY_FILE")
    if not key_path and os.environ.get("CREDENTIALS_DIRECTORY"):
        key_path = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "seal.key"
    if not key_path:
        raise ValueError("Не настроен ключ хранилища панели.")
    return Fernet(Path(key_path).read_bytes().strip())


def protect_secret(value):
    if os.name == "nt":
        return encrypt_windows(value)
    return "fernet:" + _secret_cipher().encrypt(value.encode("utf-8")).decode("ascii")


def reveal_secret(value):
    if not value:
        return ""
    if not value.startswith("fernet:"):
        return decrypt_windows(value)
    from cryptography.fernet import InvalidToken

    try:
        return _secret_cipher().decrypt(value.removeprefix("fernet:").encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise ValueError("Не удалось открыть защищённые данные панели.") from None


def credentials(data_dir):
    path = Path(data_dir) / "secrets.json"
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    token = os.environ.get("OUTREACH_BOT_TOKEN")
    proxy = os.environ.get("OUTREACH_PROXY_URL")
    if token is None:
        token = reveal_secret(data.get("bot_token"))
    if proxy is None:
        proxy = reveal_secret(data.get("proxy_url"))
    return token.strip(), proxy.strip()


def proxy_curl(curl, proxy, url, timeout, options, gate=None, *, check_on_timeout=False):
    proxy = normalize_proxy(proxy)
    target = urlsplit(url).hostname
    # The proxy and API credentials go to curl through stdin.
    config = "\n".join([
        "silent",
        "url = " + json.dumps(url),
        "proxy = " + json.dumps(proxy),
        'noproxy = ""',
        f"max-time = {timeout}",
        "connect-timeout = 8",
        *options,
    ])
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    def start():
        return subprocess.Popen([curl, "--disable", "--config", "-"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                errors="replace", creationflags=flags)

    operation = gate.track(start, lambda process: process.kill()) if gate else nullcontext()
    with operation as guarded:
        with (guarded if gate else start()) as process:
            try:
                stdout, stderr = process.communicate(config, timeout=timeout + 3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                if gate:
                    gate.trip(source=f"curl {target}: process timed out")
                raise
            if process.returncode and gate:
                stage = {
                    7: "connect", 28: "timeout", 35: "TLS handshake", 52: "empty response",
                    55: "send", 56: "receive", 67: "authentication", 97: "SOCKS handshake",
                }.get(process.returncode, "curl exit")
                if check_on_timeout and process.returncode == 28:
                    # A slow upstream need not mean the SOCKS connection is down.
                    gate.check()
                    gate.require()
                else:
                    gate.trip(source=f"curl {target}: {stage} ({process.returncode})")
            return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


class Telegram:
    def __init__(self, token, proxy, gate=None):
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise ValueError("Токен Telegram отсутствует или записан неверно.")
        self.token = token
        self.proxy = normalize_proxy(gate.url if gate else proxy)
        self.gate = gate
        self.curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
        if not self.curl:
            raise ValueError("Для связи с Telegram установи curl.")

    def call(self, method, params=None, timeout=12):
        options = ['header = "Content-Type: application/json"',
                   "data = " + json.dumps(json.dumps(params or {}, ensure_ascii=True))]
        try:
            result = proxy_curl(self.curl, self.proxy, f"https://api.telegram.org/bot{self.token}/{method}",
                                timeout, options, self.gate)
        except (subprocess.TimeoutExpired, OSError) as error:
            if self.gate:
                self.gate.trip(source=f"Telegram Bot API {method}: {type(error).__name__}")
            raise TelegramError("Соединение с Telegram через прокси прервалось.") from error
        if result.returncode:
            reason = {
                5: "Не удалось определить адрес прокси.", 6: "Не удалось определить адрес Telegram.",
                7: "Соединение с Telegram или прокси не открылось.", 28: "Истекло время ожидания Telegram.",
                35: "Не удалось установить защищённое соединение.", 67: "Прокси отклонил авторизацию.",
                97: "Прокси не смог открыть соединение с Telegram.",
            }.get(result.returncode, f"Ошибка соединения с Telegram ({result.returncode}).")
            raise TelegramError(reason)
        try:
            reply = json.loads(result.stdout)
        except ValueError as error:
            raise TelegramError("Telegram вернул неожиданный ответ.") from error
        if not isinstance(reply, dict):
            raise TelegramError("Telegram вернул неожиданный ответ.")
        if not reply.get("ok"):
            code = int(reply.get("error_code") or 0)
            wait = int((reply.get("parameters") or {}).get("retry_after") or 0)
            detail = {
                400: "Telegram отклонил запрос. Проверь адрес чата и права бота.",
                401: "Telegram отклонил токен бота.",
                403: "Telegram запретил действие в этом чате.",
                409: "У бота уже работает другой приёмник обновлений.",
                429: f"Telegram запросил паузу на {wait} сек.",
            }.get(code, f"Ошибка Bot API ({code}).")
            raise TelegramError(detail, code, wait)
        return reply.get("result")

    def chat_access(self, chat, bot_id):
        info = self.call("getChat", {"chat_id": chat})
        if info.get("type") not in ("group", "supergroup", "channel"):
            raise ValueError("Размещения доступны в группах и каналах.")
        member = self.call("getChatMember", {"chat_id": info["id"], "user_id": bot_id})
        role = member.get("status")
        if info["type"] == "channel":
            ready = role == "creator" or (role == "administrator" and member.get("can_post_messages") is True)
        elif role in ("creator", "administrator"):
            ready = True
        elif role == "restricted":
            ready = bool(member.get("is_member") and member.get("can_send_messages"))
        else:
            ready = role == "member" and (info.get("permissions") or {}).get("can_send_messages") is True
        return info["id"], "ready" if ready else "waiting"

    def publish(self, chat_id, body, *, bold=()):
        # Publications target a group or channel.
        if type(chat_id) is not int or chat_id >= 0:
            raise ValueError("Для публикации нужен Telegram ID группы или канала.")
        params = {"chat_id": chat_id, "text": body, "link_preview_options": {"is_disabled": True}}
        if bold:
            params["entities"] = [{"type": "bold", "offset": start, "length": end - start} for start, end in bold]
        result = self.call("sendMessage", params)
        return result["message_id"]
