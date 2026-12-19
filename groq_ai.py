"""Draft and revise campaign copy through the guarded Groq connection."""
import json
import os
import shutil
import subprocess

from telegram_bot import proxy_curl, reveal_secret


MODEL = "openai/gpt-oss-20b"
MAX_DRAFT = 4096
SYSTEM_PROMPT = (
    "Ты редактор черновиков для публикаций в Telegram. Пиши на языке, выбранном пользователем, "
    "или на языке исходного текста, по умолчанию на русском. Сохраняй факты, ссылки и условия из задачи. "
    "Не придумывай цены, ссылки, гарантии и характеристики. Предложи один готовый текст до 4096 символов, "
    "без вступления от редактора и без Markdown-ограждения."
)


def _key(data):
    token = os.environ.get("GROQ_API_KEY")
    if token is None:
        path = data / "groq-token.dat"
        token = reveal_secret(path.read_text(encoding="ascii").strip()) if path.is_file() else ""
    if not token or any(char.isspace() for char in token):
        raise ValueError("Ключ Groq не настроен.")
    return token


def draft_text(data, gate, fields):
    mode = fields.get("mode")
    instruction = fields.get("instruction", "")
    draft = fields.get("draft", "")
    if mode not in ("suggest", "revise"):
        raise ValueError("Выбери действие для текста.")
    if not isinstance(instruction, str) or len(instruction) > 1500:
        raise ValueError("Задача может содержать до 1500 символов.")
    if not isinstance(draft, str) or len(draft) > MAX_DRAFT:
        raise ValueError("Исходный текст может содержать до 4096 символов.")
    instruction, draft = instruction.strip(), draft.strip()
    if mode == "suggest" and not (instruction or draft):
        raise ValueError("Опиши, о чём публикация и для кого она.")
    if mode == "revise" and not draft:
        raise ValueError("Добавь текст в поле сообщения, чтобы отредактировать его.")
    action = (
        "Предложи новый черновик публикации по задаче и используй исходник как справку."
        if mode == "suggest"
        else "Отредактируй исходник. Если задача пустая, сделай текст яснее и убери повторы, сохранив смысл."
    )
    return complete_text(data, gate, [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"{action}\n\nЗадача:\n{instruction}\n\nИсходный текст:\n{draft}"},
    ], 2000)


def complete_text(data, gate, messages, max_tokens, *, max_output=MAX_DRAFT, json_output=False,
                  model=MODEL, reasoning_effort="low"):
    payload = {"model": model, "reasoning_effort": reasoning_effort,
               "max_completion_tokens": max_tokens, "messages": messages}
    if json_output:
        payload["response_format"] = {"type": "json_object"}
    gate.require()
    token = _key(data)
    curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
    if not curl:
        raise ValueError("Для связи с Groq через прокси нужен curl.")
    options = [
        'header = "Content-Type: application/json"',
        "header = " + json.dumps(f"Authorization: Bearer {token}"),
        "data = " + json.dumps(json.dumps(payload, ensure_ascii=True)),
        'write-out = "\\n%{http_code}"',
    ]
    try:
        response = proxy_curl(curl, gate.url, "https://api.groq.com/openai/v1/chat/completions", 40, options, gate)
    except (OSError, subprocess.TimeoutExpired):
        gate.trip()
        raise ValueError(gate.fault or "Не удалось подключиться к Groq через SOCKS5.") from None
    if response.returncode:
        raise ValueError(gate.fault or "Не удалось подключиться к Groq через SOCKS5.")
    body, _, status = response.stdout.rpartition("\n")
    if status in ("401", "403"):
        raise ValueError("Groq отклонил ключ или доступ к модели.")
    if status == "429":
        raise ValueError("Достигнут лимит Groq. Попробуй позже.")
    if status != "200":
        raise ValueError("Groq временно не смог подготовить текст.")
    try:
        choice = json.loads(body)["choices"][0]
        text = choice["message"]["content"].strip()
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise ValueError("Groq вернул неожиданный ответ.") from None
    if not text or len(text) > max_output or choice.get("finish_reason") == "length":
        raise ValueError("Groq не вернул готовый текст. Попробуй попросить более короткий вариант.")
    return text
