"""Read timed Apple Music / AMLL TTML as lines for the existing lyrics feed."""
from __future__ import annotations

import re
from typing import Any
from xml.etree import ElementTree as ET

_CLOCK = re.compile(r"(?:(?:(\d{1,2}):)?(\d{1,3}):)?(\d{1,5}(?:\.\d{1,3})?)(ms|s)?")


def _seconds(value: str) -> float | None:
    match = _CLOCK.fullmatch(value.strip())
    if not match:
        return None
    hours, minutes, seconds, unit = match.groups()
    if minutes and (unit or float(seconds) >= 60 or (hours and int(minutes) >= 60)):
        return None
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds) / (1000 if unit == "ms" else 1)


def _attr(node: ET.Element, key: str) -> str:
    return next((v for k, v in node.attrib.items() if k.rsplit("}", 1)[-1] == key), "")


class _LyricsTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("TTML must not declare a DTD")


def parse_ttml(text: str, *, max_lines: int = 400, max_chars: int = 240) -> list[dict[str, Any]]:
    """Keep whitespace between words, without inserting spaces between CJK syllables."""
    try:
        root = ET.fromstring(text, parser=ET.XMLParser(target=_LyricsTree()))
    except (ET.ParseError, ValueError, LookupError):
        return []
    body = root.find("{*}body")
    if body is None:
        return []

    def clean(value: str) -> str:
        return " ".join(value.split())[:max_chars]

    # Apple localizations can attach translations to a line key in the document head.
    translations: dict[str, str] = {}
    for group in root.findall("./{*}head//{*}translation"):
        for item in group.findall(".//{*}text"):
            if (key := item.get("for")) and (key not in translations or _attr(group, "lang").startswith("zh")):
                translations[key] = clean("".join(item.itertext()))

    lines = []
    for line in body.iterfind(".//{*}p"):
        start = _seconds(line.get("begin", ""))
        parts = [line.text or ""]
        trans = translations.get(_attr(line, "key"), "")
        for span in line:
            role = _attr(span, "role")
            if role == "x-translation":
                trans = clean("".join(span.itertext()))
            elif role not in {"x-roman", "x-romanization", "x-bg"}:
                if start is None:
                    start = _seconds(span.get("begin", ""))
                parts.append("".join(span.itertext()))
            parts.append(span.tail or "")
        lyric = clean("".join(parts))
        if start is not None and lyric:
            lines.append({"t": round(start, 3), "text": lyric, "trans": trans if trans != lyric else ""})
        if len(lines) >= max_lines:
            break
    return sorted(lines, key=lambda row: row["t"])
