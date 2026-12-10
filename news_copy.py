"""Normalize reader-facing news text without changing its factual claims."""

import re
from difflib import SequenceMatcher


MAX_POST_UNITS = 850
ENGLISH_ASIDE = re.compile(r"\((?:[a-z][a-z-]+[ \t]+){2,}[a-z][a-z-]+\)")
DOLLARS = re.compile(
    r"\$\s*(\d+(?:[.,]\d+)?)\s*(billion|million|bn|mn|[BM])\b", re.I
)
RUN_RATE = re.compile(r"\bannualized revenue run rate\b", re.I)


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def clean_text(text):
    text = re.sub(r"(?<=\d)\s*\*\s*(?=\d)", " × ", text)
    text = text.translate(str.maketrans("", "", "*`"))
    text = text.replace("__", "").replace("~~", "")
    text = re.sub(r"(?m)^[ \t]*#{1,6}[ \t]+", "", text)
    text = DOLLARS.sub(lambda m: (
        m[1].replace(".", ",") + (" млрд долларов" if m[2].casefold().startswith("b") else " млн долларов")
    ), text)
    if RUN_RATE.search(text):
        text = re.sub(r"\bгодовая выручка\b", "выручка в пересчёте на год", text, flags=re.I)
        if re.search(r"в пересч[её]те на год", text, re.I):
            text = re.sub(r"[ \t]*\(annualized revenue run rate\)", "", text, flags=re.I)
        text = RUN_RATE.sub("выручка в пересчёте на год", text)
    text = re.sub(r"\bannual recurring revenue\b", "регулярная годовая выручка", text, flags=re.I)
    text = re.sub(r"[ \t]+([,.!?])", r"\1", text)
    return text.strip()


def clean_telegram_entities(text, entities):
    clean = clean_text(text)
    if clean == text:
        return clean, entities

    def offsets(value):
        positions = [0]
        for char in value:
            positions.append(positions[-1] + (2 if ord(char) > 0xffff else 1))
        return positions

    before, after = offsets(text), offsets(clean)
    start_map, end_map = {}, {}
    for action, i, j, k, end in SequenceMatcher(a=text, b=clean, autojunk=False).get_opcodes():
        if action == "equal":
            for delta in range(j - i + 1):
                position, destination = before[i + delta], after[k + delta]
                start_map[position] = destination
                end_map.setdefault(position, destination)
        else:
            start_map[before[i]] = after[k]
            start_map[before[j]] = after[end]
            end_map.setdefault(before[i], after[k])
            end_map.setdefault(before[j], after[end])

    formatted = []
    for entity in entities:
        start = start_map.get(entity["offset"])
        end = end_map.get(entity["offset"] + entity["length"])
        if start is not None and end is not None and start < end:
            formatted.append({**entity, "offset": start, "length": end - start})
    return clean, formatted
