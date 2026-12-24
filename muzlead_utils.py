# -*- coding: utf-8 -*-
"""Общие утилиты: нормализация, разбор данных 2ГИС, работа с городами."""

from __future__ import annotations

import json
import os
import re
import sys
import calendar
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from muzlead_data import CLASSIFY_ORDER, SECTOR_BY_KEY, GENERIC_WORDS


APP_DIR_NAME = "MuzLead"


def resource_path(*parts: str) -> Path:
    """Путь к ресурсу как в исходниках, так и в собранном PyInstaller exe."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base).joinpath(*parts)
    return Path(__file__).resolve().parent.joinpath(*parts)


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    path = Path(base) / APP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def documents_dir() -> Path:
    """Папка для результатов. В Windows — «Документы», иначе домашняя."""
    base = os.environ.get("USERPROFILE")
    if base:
        docs = Path(base) / "Documents"
        if docs.exists():
            return docs
    return Path.home()


def results_dir() -> Path:
    path = documents_dir() / APP_DIR_NAME / "Результаты"
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_path() -> Path:
    path = documents_dir() / APP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path / "muzlead.log"


def load_cities() -> list[dict]:
    path = resource_path("muzlead_data", "cities_ru.json")
    if not path.exists():
        alt = Path(__file__).resolve().parent / "muzlead_data" / "cities_ru.json"
        if alt.exists():
            path = alt
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data


def now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def file_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def parse_created_date(raw) -> str:
    """Дата создания карточки в 2ГИС → ISO «ГГГГ-ММ-ДД» или пустая строка."""
    if not raw:
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(raw).strip())
    if not m:
        return ""
    try:
        dt = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return ""
    # отсекаем явный мусор, но оставляем ближайшие анонсированные открытия
    if dt.year < 1990 or dt.year > date.today().year + 2:
        return ""
    return dt.isoformat()


def format_date_ru(iso_date: str) -> str:
    if not iso_date:
        return ""
    try:
        return datetime.strptime(iso_date[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso_date


def months_ago(today: date, months: int) -> date:
    year = today.year
    month = today.month - months
    while month <= 0:
        month += 12
        year -= 1
    day = min(today.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def new_period_cutoff(period: str | None) -> str:
    """Возвращает нижнюю границу даты для фильтра «новые открытия»."""
    if period == "6m":
        return months_ago(date.today(), 6).isoformat()
    if period == "1y":
        return months_ago(date.today(), 12).isoformat()
    return ""


_NON_WORD_RE = re.compile(r"[^0-9a-zа-я]+")


def norm_text(value: str) -> str:
    """Нижний регистр, ё→е, только буквы/цифры, одиночные пробелы."""
    if not value:
        return ""
    s = str(value).lower().replace("ё", "е").replace("&", " и ")
    s = _NON_WORD_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


LEGAL_TOKENS = {"ооо", "ип", "ао", "пао", "зао", "оао", "нко", "ано", "сеть", "франшиза"}


def brand_key(value: str) -> str:
    tokens = norm_text(value).split()
    while tokens and tokens[0] in LEGAL_TOKENS:
        tokens.pop(0)
    while tokens and tokens[-1] in LEGAL_TOKENS:
        tokens.pop()
    return " ".join(tokens)


def is_generic_brand(key: str) -> bool:
    if not key:
        return True
    tokens = key.split()
    if not tokens:
        return True
    for t in tokens:
        if t in GENERIC_WORDS:
            continue
        if t.isdigit():
            continue
        if len(t) <= 1:
            continue
        return False
    return True


_AMBIGUOUS_WORDS = {"бар", "спа", "банк", "тц", "паб", "кафе", "офис", "бокс"}


def classify_sector(rubric_name: str) -> str | None:
    """Определяет сферу по названию рубрики 2ГИС."""
    if not rubric_name:
        return None
    name = " " + norm_text(rubric_name) + " "
    for key in CLASSIFY_ORDER:
        sector = SECTOR_BY_KEY[key]
        for kw in sector["keywords"]:
            k = norm_text(kw)
            if not k:
                continue
            if k in _AMBIGUOUS_WORDS:
                if re.search(r"(?<![а-яa-z])" + re.escape(k) + r"(?![а-яa-z])", name):
                    return key
            elif k in name:
                return key
    return None


def classify_from_rubrics(rubrics: list[dict], fallback: str) -> str:
    primary = [r for r in rubrics if r.get("kind") == "primary"]
    for r in primary + [r for r in rubrics if r.get("kind") != "primary"]:
        key = classify_sector(r.get("name", ""))
        if key:
            return key
    return fallback


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return ""
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    elif len(digits) > 11:
        # добавочный номер или несколько чисел в одной строке — берём первый
        for candidate in re.findall(r"\d[\d\s\-()]{9,}", raw or ""):
            norm = normalize_phone(candidate)
            if norm:
                return norm
    if 10 <= len(digits) <= 15:
        return "+" + digits
    return ""


def format_phone(norm: str) -> str:
    if not norm:
        return ""
    digits = re.sub(r"\D", "", norm)
    if len(digits) == 11 and digits.startswith("7"):
        return f"+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
    return "+" + digits


def clean_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    # у wa.me убираем длинный предзаполненный текст
    if "wa.me/" in url:
        url = url.split("?", 1)[0]
    return url.rstrip("/")


def host_of(url: str) -> str:
    try:
        u = urlparse(clean_url(url))
        host = (u.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


NON_IDENTITY_HOSTS = {
    "vk.com", "m.vk.com", "t.me", "telegram.me", "wa.me", "whatsapp.com",
    "instagram.com", "facebook.com", "youtube.com", "ok.ru", "tiktok.com",
    "twitter.com", "x.com", "2gis.ru", "link.2gis.ru", "yandex.ru",
    "youtube.com", "rutube.ru", "dzen.ru", "viber.com", "skype.com",
}


def is_identity_domain(host: str) -> bool:
    if not host or "." not in host:
        return False
    if host in NON_IDENTITY_HOSTS:
        return False
    if any(host.endswith("." + h) for h in NON_IDENTITY_HOSTS):
        return False
    # бесплатные конструкторы и соцсети не считаем уникальным сайтом
    if any(h in host for h in ("tilda.ws", "wixsite.com", "vk.com", "instagram.com")):
        return False
    return True


def nice_website(url: str) -> str:
    """Короткое отображаемое имя сайта (без схемы и www)."""
    u = clean_url(url)
    host = host_of(u)
    return host or u


def format_schedule(schedule: dict | None) -> str:
    if not isinstance(schedule, dict) or not schedule:
        return ""
    days = [("Mon", "Пн"), ("Tue", "Вт"), ("Wed", "Ср"), ("Thu", "Чт"),
            ("Fri", "Пт"), ("Sat", "Сб"), ("Sun", "Вс")]

    def day_value(day: str) -> str:
        info = schedule.get(day)
        if not isinstance(info, dict):
            return ""
        hours = info.get("working_hours") or []
        if not hours:
            return "выходной"
        parts = []
        for h in hours:
            frm = str(h.get("from", "")).strip()
            to = str(h.get("to", "")).strip()
            if frm and to:
                if frm == "00:00" and to == "00:00":
                    parts.append("круглосуточно")
                else:
                    parts.append(f"{frm}–{to}")
        return ", ".join(parts)

    values = [(label, day_value(day)) for day, label in days]
    if all(v == "" for _, v in values):
        return ""
    if all(v == values[0][1] for _, v in values):
        return f"Ежедневно {values[0][1]}" if values[0][1] != "выходной" else ""
    groups: list[tuple[str, str, str]] = []
    start_label = prev_label = values[0][0]
    current = values[0][1]
    for label, value in values[1:]:
        if value == current:
            prev_label = label
        else:
            groups.append((start_label, prev_label, current))
            start_label = prev_label = label
            current = value
    groups.append((start_label, prev_label, current))
    parts = []
    for a, b, val in groups:
        if not val:
            continue
        label = a if a == b else f"{a}–{b}"
        parts.append(f"{label} {val}")
    return "; ".join(parts)


_FEATURE_RE = re.compile(
    r"(банкет|живая музыка|караоке|танцпол|wi-fi|веранд|террас|парковк|до \d+ мест|"
    r"чек|детск|конференц|мероприят|кейтеринг|сцен|звук|\bdj\b|диджей|кальян|"
    r"бассейн|сауна|\bspa\b|примерочн|доставк|бизнес-ланч|завтрак|круглосуточн|"
    r"анимац|игров|кухня|хостел|кондиционер|летн|площад|зал|прокат|мастер-класс|"
    r"фотозон|балкон|камин|парк|сад|веранд)",
    re.IGNORECASE,
)


def extract_features(profile: dict, limit: int = 8) -> list[str]:
    skip_groups = {"меню", "напитки", "актуальность данных", "рейтинг", "способы оплаты", "кухня"}
    result: list[str] = []
    seen: set[str] = set()
    for group in profile.get("attribute_groups") or []:
        gname = norm_text(group.get("name", ""))
        if gname in skip_groups:
            continue
        for attr in group.get("attributes") or []:
            raw = str(attr.get("name", "")).replace("\xa0", " ").strip()
            if not raw:
                continue
            if not _FEATURE_RE.search(raw):
                continue
            key = norm_text(raw)
            if key in seen:
                continue
            seen.add(key)
            result.append(raw)
            if len(result) >= limit:
                return result
    return result


def _decode_js_string(raw: str) -> str:
    """Декодирует содержимое JS-строки в одинарных кавычках."""
    out: list[str] = []
    i = 0
    n = len(raw)
    simple = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append("\\")
            break
        nxt = raw[i + 1]
        if nxt == "u" and i + 6 <= n:
            hexval = raw[i + 2:i + 6]
            try:
                code = int(hexval, 16)
            except ValueError:
                out.append(nxt)
                i += 2
                continue
            i += 6
            if 0xD800 <= code <= 0xDBFF and i + 6 <= n and raw[i:i + 2] == "\\u":
                try:
                    low = int(raw[i + 2:i + 6], 16)
                except ValueError:
                    low = 0
                if 0xDC00 <= low <= 0xDFFF:
                    code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                    i += 6
            try:
                out.append(chr(code))
            except ValueError:
                out.append("")
        elif nxt == "x" and i + 4 <= n:
            try:
                out.append(chr(int(raw[i + 2:i + 4], 16)))
                i += 4
            except ValueError:
                out.append(nxt)
                i += 2
        elif nxt in simple:
            out.append(simple[nxt])
            i += 2
        elif nxt == "'":
            out.append("'")
            i += 2
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


_STATE_RE = re.compile(r"var initialState = JSON\.parse\('(.*?)'\);", re.S)


def parse_initial_state(html: str) -> dict | None:
    m = _STATE_RE.search(html or "")
    if not m:
        return None
    try:
        decoded = _decode_js_string(m.group(1))
        return json.loads(decoded)
    except Exception:
        return None


def parse_firm_profile(html: str) -> dict | None:
    state = parse_initial_state(html)
    if not state:
        return None
    try:
        profiles = state["data"]["entity"]["profile"]
        if not isinstance(profiles, dict) or not profiles:
            return None
        first = next(iter(profiles.values()))
        data = first.get("data") if isinstance(first, dict) else None
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def extract_city_from_adm(profile: dict, fallback: str = "") -> str:
    for item in profile.get("adm_div") or []:
        if item.get("type") == "city" and item.get("name"):
            return str(item["name"])
    # Иногда 2ГИС не помечает город отдельно и в поселении лежит название
    # региона («Республика Татарстан»). В таком случае показываем город,
    # по которому его нашли.
    for item in profile.get("adm_div") or []:
        if item.get("type") == "settlement" and item.get("name"):
            name = str(item["name"])
            low = name.lower()
            if not any(x in low for x in ("республика", "область", "край", "округ", "автоном")):
                return name
    if fallback:
        return fallback
    for item in profile.get("adm_div") or []:
        if item.get("type") == "region" and item.get("name"):
            return str(item["name"])
    return fallback


def extract_country_from_adm(profile: dict) -> str:
    for item in profile.get("adm_div") or []:
        if item.get("type") == "country" and item.get("name"):
            return str(item["name"])
    return ""


def nice_phone_from_url(url: str) -> str:
    """Достаёт телефон из wa.me/telegram-ссылки для красивого отображения."""
    digits = re.sub(r"\D", "", url or "")
    if len(digits) >= 11:
        norm = normalize_phone(digits[:11])
        if norm:
            return format_phone(norm)
    return clean_url(url)
