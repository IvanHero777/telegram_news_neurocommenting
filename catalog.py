"""Read catalog records from an Excel workbook without executing formulas."""
from io import BytesIO
import re
from urllib.parse import urlsplit
from zipfile import ZipFile

from openpyxl import load_workbook


def telegram_link(value):
    text = str(value or "").strip()
    if text.startswith("@"):
        text = "https://t.me/" + text[1:]
    if "://" not in text:
        text = "https://" + text
    try:
        url = urlsplit(text)
        if url.scheme not in {"http", "https"} or url.netloc.lower() not in {"t.me", "telegram.me", "www.t.me"}:
            return None
    except ValueError:
        return None
    parts = [part for part in url.path.split("/") if part]
    if not parts:
        return None
    if parts[0] == "joinchat" and len(parts) == 2:
        invite = parts[1]
    elif parts[0].startswith("+") and len(parts) == 1:
        invite = parts[0][1:]
    else:
        invite = None
    if invite is not None:
        if re.fullmatch(r"[A-Za-z0-9_-]{6,128}", invite):
            return "invite:" + invite, "https://t.me/+" + invite
        return None
    if parts[0] == "s":
        parts = parts[1:]
    if not parts or parts[0].lower() in {"c", "share", "addstickers", "proxy", "socks", "login", "iv"}:
        return None
    if len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_]{3,64}", parts[0]):
        return None
    return "public:" + parts[0].lower(), "https://t.me/" + parts[0].lower()


def count(value):
    try:
        return max(0, int(float(str(value).replace("\u00a0", "").replace(" ", "").replace(",", "."))))
    except (ValueError, TypeError, OverflowError):
        return None


def flag(value):
    value = str(value or "").strip().casefold()
    if value in {"да", "true", "yes", "1"}:
        return 1
    if value in {"нет", "false", "no", "0"}:
        return 0
    return None


def read_catalog(data, source_name):
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("Файл больше 16 МБ.")
    with ZipFile(BytesIO(data)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 128 * 1024 * 1024:
            raise ValueError("Распакованная книга слишком большая.")
    workbook = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    result = {}
    stats = {"rows": 0, "invalid": 0, "duplicates": 0, "sheets": 0}
    try:
        for sheet in workbook:
            rows = sheet.iter_rows(max_col=min(sheet.max_column or 40, 80), values_only=True)
            columns = None
            for row_number, row in enumerate(rows, 1):
                keys = {str(value or "").strip().casefold(): index for index, value in enumerate(row)}
                if "ссылка" in keys and "название" in keys:
                    columns = keys
                    break
                if row_number >= 20:
                    break
            if columns is None:
                continue
            stats["sheets"] += 1
            for number, row in enumerate(rows, row_number + 1):
                if not any(value is not None for value in row):
                    continue
                stats["rows"] += 1
                if stats["rows"] > 80_000:
                    raise ValueError("В одной загрузке допустимо до 80 000 строк.")

                def cell(name):
                    index = columns.get(name)
                    return row[index] if index is not None and index < len(row) else None

                link = telegram_link(cell("ссылка"))
                if link is None:
                    stats["invalid"] += 1
                    continue
                key, url = link
                if key in result:
                    stats["duplicates"] += 1
                    continue
                result[key] = {
                    "key": key, "url": url,
                    "title": str(cell("название") or url).strip()[:200],
                    "members": count(cell("участники")),
                    "daily": count(cell("сообщений в сутки")),
                    "spam": str(cell("спам") or "")[:24],
                    "writable": flag(cell("можно писать")),
                    "requires_join": flag(cell("заявка на вступление")),
                    "description": str(cell("описание") or "").strip()[:3000],
                    "source": source_name[:200],
                    "sheet": sheet.title,
                    "row_number": number,
                }
        if not stats["sheets"]:
            raise ValueError("Не найдены столбцы «Название» и «Ссылка».")
        if not result:
            raise ValueError("В книге нет подходящих ссылок Telegram.")
    finally:
        workbook.close()
    stats["unique"] = len(result)
    return list(result.values()), stats
