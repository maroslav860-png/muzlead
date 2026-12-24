# -*- coding: utf-8 -*-
"""Распознавание и строгая проверка ссылок на соцсети.

В результат попадают только подтверждённые ссылки. Способы подтверждения:
- номер телефона в ссылке совпадает с телефоном компании;
- публичная страница соцсети содержит название бренда или телефон компании;
- ссылка найдена на официальном сайте компании.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import threading
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx

from muzlead_data import GENERIC_WORDS
from muzlead_utils import clean_url, format_phone, host_of, normalize_phone


SOCIAL_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

PLATFORM_LABELS = {
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "vk": "ВКонтакте",
    "instagram": "Instagram",
    "youtube": "YouTube",
    "max": "MAX",
    "ok": "Одноклассники",
    "facebook": "Facebook",
    "tiktok": "TikTok",
    "other": "Соцсеть",
}

SOCIAL_FIELDS = ("whatsapp", "telegram", "vk", "instagram", "other_social")

SKIP_SITE_HOSTS = {
    "yclients.com", "dikidi.net", "dikidi.ru", "2gis.ru", "link.2gis.ru",
    "tilda.ws", "wa.me", "t.me", "telegram.me", "vk.com", "vk.ru",
    "instagram.com", "facebook.com", "youtube.com", "max.ru", "ok.ru",
    "tiktok.com", "whatsapp.com", "yandex.ru", "avito.ru", "wildberries.ru",
    "ozon.ru", "sber.me", "dzen.ru", "rutube.ru",
}

SHORTENER_HOSTS = {
    "clck.ru", "bit.ly", "goo.gl", "tinyurl.com", "vk.cc", "ya.cc", "t.co",
    "is.gd", "cutt.ly", "shorturl.at", "u.to", "qps.ru",
}

YOUTUBE_COOKIES = {
    "CONSENT": "YES+cb.20210328-17-p0.en+FX+123",
    "SOCS": "CAI",
}


@dataclass
class SocialLink:
    platform: str
    canonical: str
    handle: str = ""
    phone: str = ""
    kind: str = "profile"


@dataclass
class PageData:
    ok: bool
    status: int
    final_url: str
    identity: str
    tokens: set[str] = field(default_factory=set)
    phones: set[str] = field(default_factory=set)
    emails: set[str] = field(default_factory=set)
    websites: set[str] = field(default_factory=set)
    socials: set[str] = field(default_factory=set)


@dataclass
class SiteData:
    links: set[str] = field(default_factory=set)
    phones: set[str] = field(default_factory=set)
    emails: set[str] = field(default_factory=set)
    link_origin: dict[str, str] = field(default_factory=dict)
    phone_origin: dict[str, str] = field(default_factory=dict)
    email_origin: dict[str, str] = field(default_factory=dict)


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\d)(?:\+7|8)[\s\-\(\)]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")
URL_RE = re.compile(r'https?://[^\s<>"\']+', re.I)


def _clean_email(raw: str) -> str:
    e = (raw or "").strip().strip(".,;:()[]<>").lower()
    if not e or e.count("@") != 1:
        return ""
    local, domain = e.split("@", 1)
    if not local or "." not in domain:
        return ""
    if domain.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js", ".woff", ".woff2")):
        return ""
    if domain in ("example.com", "example.ru", "example.org", "yourcompany.com", "your-domain.com", "domain.com", "site.com", "sentry.io", "wixpress.com") or "sentry" in domain:
        return ""
    if local.startswith("u002f") or len(e) > 100:
        return ""
    return e


def _is_acceptable_website(url: str) -> bool:
    host = host_of(clean_url(url))
    if not host or "." not in host:
        return False
    if any(host == h or host.endswith("." + h) for h in SKIP_SITE_HOSTS):
        return False
    if any(host == h or host.endswith("." + h) for h in SHORTENER_HOSTS):
        return False
    return True


def _meta_description(html: str) -> str:
    parts: list[str] = []
    for m in re.finditer(r"<meta\b[^>]*>", html or "", re.I):
        attrs = _tag_attrs(m.group(0))
        name = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        if name in ("og:description", "description", "twitter:description"):
            content = attrs.get("content") or ""
            if content:
                parts.append(_strip_tags(html_lib.unescape(content)))
    return " ".join(parts)


def _extract_contacts_from_text(text: str, result: dict) -> dict:
    plain = _strip_tags(html_lib.unescape(text or ""))
    for m in PHONE_RE.finditer(plain):
        norm = normalize_phone(m.group(0))
        if norm:
            result["phones"].add(norm)
    for m in EMAIL_RE.finditer(plain):
        email = _clean_email(m.group(0))
        if email:
            result["emails"].add(email)
    for m in URL_RE.finditer(plain):
        url = clean_url(m.group(0).rstrip(".,;:!?)]}»\"'"))
        link = parse_social_url(url)
        if link:
            result["socials"].add(link.canonical)
        elif _is_acceptable_website(url):
            result["websites"].add(url)
    return result


def _extract_page_contacts(html: str, platform: str) -> dict:
    result = {"phones": set(), "emails": set(), "websites": set(), "socials": set()}
    html = html or ""
    if platform == "vk":
        for m in re.finditer(r'"phone"\s*:\s*"([^"]{5,50})"', html):
            norm = normalize_phone(html_lib.unescape(m.group(1)))
            if norm:
                result["phones"].add(norm)
        for m in re.finditer(r'"email"\s*:\s*"([^"]{5,150})"', html):
            email = _clean_email(html_lib.unescape(m.group(1)))
            if email and "vk-portal" not in email and "stacks.vk" not in email:
                result["emails"].add(email)
        for m in re.finditer(r'"site"\s*:\s*"((?:\\.|[^"\\]){3,300})"', html):
            raw = m.group(1)
            try:
                value = json.loads('"' + raw + '"')
            except Exception:
                value = raw.replace("\\/", "/")
            value = html_lib.unescape(str(value)).strip()
            if not value:
                continue
            link = parse_social_url(value)
            if link:
                result["socials"].add(link.canonical)
            else:
                url = clean_url(value)
                if _is_acceptable_website(url):
                    result["websites"].add(url)
    else:
        desc = _meta_description(html)
        if desc:
            _extract_contacts_from_text(desc, result)
    return result


def label_for_platform(platform: str) -> str:
    return PLATFORM_LABELS.get(platform, "Соцсеть")


def field_for_platform(platform: str) -> str:
    if platform in ("whatsapp", "telegram", "vk", "instagram"):
        return platform
    return "other_social"


def _digits(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


def _base_domain(host: str) -> str:
    parts = [p for p in (host or "").lower().strip(".").split(".") if p]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return parts[0] if parts else ""


def _phone_from_text(raw: str) -> str:
    norm = normalize_phone(_digits(raw))
    return norm


def parse_social_url(url: str) -> SocialLink | None:
    """Возвращает каноническую ссылку соцсети или None, если это не соцсеть."""
    u = clean_url(url or "")
    if not u or not re.match(r"^https?://", u, re.I):
        return None
    try:
        p = urlparse(u)
    except Exception:
        return None
    host = (p.hostname or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    segments = [unquote(s) for s in p.path.split("/") if s]
    query = parse_qs(p.query)
    first = segments[0] if segments else ""

    # ------------------------------------------------------------ WhatsApp
    if host in ("wa.me",):
        if not first:
            return None
        if first == "message" and len(segments) > 1:
            return SocialLink("whatsapp", f"https://wa.me/message/{segments[1]}", handle=segments[1], kind="invite")
        norm = _phone_from_text(first)
        if not norm:
            return None
        digits = norm.lstrip("+")
        return SocialLink("whatsapp", f"https://wa.me/{digits}", phone=norm, kind="phone")
    if host in ("api.whatsapp.com", "whatsapp.com", "web.whatsapp.com"):
        if first == "send":
            raw = (query.get("phone") or [""])[0]
            norm = _phone_from_text(raw)
            if not norm:
                return None
            return SocialLink("whatsapp", f"https://wa.me/{norm.lstrip('+')}", phone=norm, kind="phone")
        if host == "whatsapp.com" and first == "channel" and len(segments) > 1:
            return SocialLink("whatsapp", f"https://whatsapp.com/channel/{segments[1]}", handle=segments[1], kind="profile")
        return None
    if host == "chat.whatsapp.com" and first:
        return SocialLink("whatsapp", f"https://chat.whatsapp.com/{first}", handle=first, kind="invite")

    # ------------------------------------------------------------ Telegram
    if host in ("t.me", "telegram.me", "telegram.dog"):
        if first == "s" and len(segments) > 1:
            segments = segments[1:]
            first = segments[0]
        if not first:
            return None
        if first.startswith("+"):
            raw = first[1:]
            if raw.isdigit() or re.fullmatch(r"[\d\-\s()]+", raw):
                norm = _phone_from_text(raw)
                if norm:
                    return SocialLink("telegram", f"https://t.me/+{norm.lstrip('+')}", phone=norm, kind="phone")
            if re.fullmatch(r"[A-Za-z0-9_-]{8,}", raw):
                return SocialLink("telegram", f"https://t.me/+{raw}", handle=raw, kind="invite")
            return None
        if first == "joinchat" and len(segments) > 1:
            code = segments[1]
            return SocialLink("telegram", f"https://t.me/joinchat/{code}", handle=code, kind="invite")
        if first == "c" or first in ("share", "addstickers", "proxy", "invoice"):
            return None
        if re.fullmatch(r"[A-Za-z0-9_]{3,64}", first):
            return SocialLink("telegram", f"https://t.me/{first.lower()}", handle=first.lower(), kind="profile")
        return None

    # ------------------------------------------------------------ ВКонтакте
    if host in ("vk.com", "vk.ru", "m.vk.com", "m.vk.ru", "vkontakte.ru"):
        if not first:
            return None
        blocked = {
            "feed", "im", "search", "video", "audio", "market", "photos", "wall",
            "topic", "doc", "app", "share", "away.php", "login", "settings", "friends",
            "groups", "stories", "clips", "music", "podcasts", "articles", "notes",
            "places", "services", "support", "help", "about", "terms", "privacy",
        }
        if first.lower() in blocked:
            return None
        if re.fullmatch(r"[A-Za-z0-9_.]{2,64}", first):
            return SocialLink("vk", f"https://vk.com/{first.lower()}", handle=first.lower())
        return None

    # ------------------------------------------------------------ Instagram
    if host in ("instagram.com", "instagr.am"):
        if not first:
            return None
        blocked = {
            "p", "reel", "reels", "explore", "stories", "tv", "accounts", "direct",
            "ar", "developer", "about", "legal", "privacy", "terms", "challenge",
            "emails", "session", "web", "oauth", "api",
        }
        if first.lower() in blocked:
            return None
        if re.fullmatch(r"[A-Za-z0-9_.]{1,64}", first):
            return SocialLink("instagram", f"https://www.instagram.com/{first.lower()}", handle=first.lower())
        return None

    # ------------------------------------------------------------ Facebook
    if host in ("facebook.com", "m.facebook.com", "web.facebook.com", "fb.com"):
        if not first:
            return None
        if first == "profile.php":
            fid = (query.get("id") or [""])[0]
            if fid.isdigit():
                return SocialLink("facebook", f"https://www.facebook.com/profile.php?id={fid}", handle=fid)
            return None
        if first.lower() in ("login", "sharer", "share", "groups", "events", "watch", "marketplace", "gaming", "help", "privacy", "policies", "settings", "messages", "reel", "reels", "story.php", "permalink.php"):
            return None
        if first == "pages" and len(segments) > 1:
            slug = segments[1]
            return SocialLink("facebook", f"https://www.facebook.com/pages/{slug}", handle=slug.lower())
        if re.fullmatch(r"[A-Za-z0-9_.]{2,64}", first):
            return SocialLink("facebook", f"https://www.facebook.com/{first.lower()}", handle=first.lower())
        return None

    # ------------------------------------------------------------ YouTube
    if host in ("youtube.com", "m.youtube.com", "music.youtube.com"):
        if not first:
            return None
        if first.startswith("@") and len(first) > 2:
            handle = first[1:]
            if re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", handle):
                return SocialLink("youtube", f"https://www.youtube.com/@{handle.lower()}", handle=handle.lower())
            return None
        if first in ("channel", "c", "user") and len(segments) > 1:
            ident = segments[1]
            if re.fullmatch(r"[A-Za-z0-9_.\-]{2,80}", ident):
                return SocialLink("youtube", f"https://www.youtube.com/{first}/{ident}", handle=ident.lower())
            return None
        if first.lower() in ("watch", "playlist", "feed", "results", "shorts", "live", "embed", "account", "signin", "premium", "gaming", "music", "movie"):
            return None
        if re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", first):
            return SocialLink("youtube", f"https://www.youtube.com/{first}", handle=first.lower())
        return None

    # ------------------------------------------------------------ Одноклассники
    if host in ("ok.ru", "m.ok.ru", "odnoklassniki.ru"):
        if not first:
            return None
        if first == "group" and len(segments) > 1 and re.fullmatch(r"\d+", segments[1]):
            return SocialLink("ok", f"https://ok.ru/group/{segments[1]}", handle=segments[1])
        if first.lower() in ("video", "music", "games", "help", "settings", "live", "feed", "search", "app", "showcase"):
            return None
        if re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", first):
            return SocialLink("ok", f"https://ok.ru/{first.lower()}", handle=first.lower())
        return None

    # ------------------------------------------------------------ MAX
    if host in ("max.ru", "web.max.ru", "m.max.ru"):
        if not first:
            return None
        low_first = first.lower()
        if low_first in ("download", "help", "support", "terms", "privacy", "about", "login", "app"):
            return None
        path = "/".join(segments)
        # path может быть чувствителен к регистру (идентификаторы MAX)
        return SocialLink("max", f"https://max.ru/{path}", handle=path, kind="profile")

    # ------------------------------------------------------------ TikTok
    if host in ("tiktok.com", "m.tiktok.com"):
        if not first.startswith("@") or len(first) < 3:
            return None
        handle = first[1:]
        if re.fullmatch(r"[A-Za-z0-9_.]{2,64}", handle):
            return SocialLink("tiktok", f"https://www.tiktok.com/@{handle.lower()}", handle=handle.lower())
        return None

    # ------------------------------------------------------------ прочие
    if host in ("threads.net", "threads.com"):
        if first.startswith("@") and len(first) > 2 and re.fullmatch(r"[A-Za-z0-9_.]{2,64}", first[1:]):
            handle = first[1:].lower()
            return SocialLink("other", f"https://www.threads.net/@{handle}", handle=handle)
        return None
    if host in ("dzen.ru", "zen.yandex.ru"):
        if first and re.fullmatch(r"[A-Za-z0-9_.\-]{2,80}", first):
            return SocialLink("other", f"https://dzen.ru/{first}", handle=first)
        return None
    if host in ("rutube.ru", "m.rutube.ru"):
        if first == "channel" and len(segments) > 1:
            return SocialLink("other", f"https://rutube.ru/channel/{segments[1]}/", handle=segments[1])
        if first and re.fullmatch(r"[A-Za-z0-9_.\-]{2,80}", first) and first.lower() not in ("video", "play", "shorts", "live", "tags", "search"):
            return SocialLink("other", f"https://rutube.ru/{first}/", handle=first)
        return None
    if host in ("twitter.com", "x.com"):
        if first and first.lower() not in ("home", "search", "explore", "i", "intent", "share", "login", "settings", "messages", "notifications") and re.fullmatch(r"[A-Za-z0-9_]{2,32}", first):
            return SocialLink("other", f"https://x.com/{first.lower()}", handle=first.lower())
        return None
    if host in ("linkedin.com", "www.linkedin.com"):
        if first == "company" and len(segments) > 1 and re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", segments[1]):
            return SocialLink("other", f"https://www.linkedin.com/company/{segments[1].lower()}", handle=segments[1].lower())
        return None
    if host in ("pinterest.com", "ru.pinterest.com"):
        if first and re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", first) and first.lower() not in ("pin", "search", "ideas"):
            return SocialLink("other", f"https://www.pinterest.com/{first.lower()}/", handle=first.lower())
        return None
    return None


def extract_social_target(url: str) -> str | None:
    """Достаёт соцсеть из прокси-ссылки 2ГИС/Tilda вида ...?target=https://t.me/..."""
    u = clean_url(url or "")
    if not u:
        return None
    try:
        p = urlparse(u)
    except Exception:
        return None
    host = (p.hostname or "").lower()
    if not (host.endswith("tilda.ws") or host.endswith("tilda.ws")):
        return None
    target = (parse_qs(p.query).get("target") or [""])[0]
    if target and parse_social_url(target):
        return target
    return None


def _compact(text: str) -> str:
    return re.sub(r"[^0-9a-zа-я]+", "", (text or "").lower().replace("ё", "е"))


def _strip_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", html_lib.unescape(text or ""))


def _tag_attrs(tag: str) -> dict:
    attrs: dict[str, str] = {}
    for m in re.finditer(r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*("([^"]*)"|\'([^\']*)\'|([^\s>]+))', tag):
        attrs[m.group(1).lower()] = m.group(3) or m.group(4) or m.group(5) or ""
    return attrs


def _identity_text(html: str, platform: str) -> tuple[str, set[str]]:
    """Текст, по которому проверяем принадлежность страницы компании."""
    html = (html or "")[:2_000_000]
    parts: list[str] = []
    for m in re.finditer(r"<title[^>]*>(.*?)</title>", html, re.S | re.I):
        parts.append(_strip_tags(m.group(1)))
    wanted = {"og:title", "og:description", "twitter:title", "twitter:description", "description"}
    for m in re.finditer(r"<meta\b[^>]*>", html, re.I):
        attrs = _tag_attrs(m.group(0))
        name = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        if name in wanted:
            parts.append(_strip_tags(attrs.get("content") or ""))
    if platform in ("vk", "ok"):
        # ВКонтакте и ОК отдают название сообщества в JS-данных, а не в og:title
        for m in re.finditer(r'"title"\s*:\s*"((?:[^"\\]|\\.){1,250})"', html):
            raw = m.group(1)
            try:
                parts.append(json.loads('"' + raw + '"'))
            except Exception:
                parts.append(raw)
    joined = " ".join(parts)
    compact = _compact(joined)
    tokens = {t for t in re.findall(r"[0-9a-zа-я]+", joined.lower().replace("ё", "е")) if len(t) >= 3}
    return compact, tokens


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _translit(text: str) -> str:
    return "".join(_TRANSLIT.get(ch, ch) for ch in (text or ""))


def _brand_variants(lead) -> list[str]:
    """Компактные варианты бренда для поиска на странице (кириллица и транслит)."""
    all_tokens = str(getattr(lead, "key", "") or "").split()
    significant = [t for t in all_tokens if len(t) >= 3 and not t.isdigit() and t not in GENERIC_WORDS]
    variants: list[str] = []
    if len("".join(significant)) >= 4:
        variants.append("".join(significant))
        variants.append(_compact(_translit(" ".join(significant))))
    else:
        # Например, «A.X. Студия»: значимых слов нет, но сочетание инициалов
        # и слова «студия» достаточно уникально. «Кафе №1» сюда не попадёт.
        non_generic_letters = [t for t in all_tokens if t not in GENERIC_WORDS and any(c.isalpha() for c in t)]
        full = "".join(all_tokens)
        if len(non_generic_letters) >= 2 and len(full) >= 5:
            variants.append(full)
            variants.append(_compact(_translit(" ".join(all_tokens))))
    # убираем пустые и короткие варианты
    result = []
    for v in variants:
        if v and len(v) >= 4 and v not in result:
            result.append(v)
    return result


def _brand_tokens(lead) -> set[str]:
    tokens: set[str] = set()
    for token in str(getattr(lead, "key", "") or "").split():
        if len(token) < 5 or token.isdigit() or token in GENERIC_WORDS:
            continue
        tokens.add(token)
        tokens.add(_compact(_translit(token)))
    return tokens


def _within_one_edit(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) <= 1
    if len(a) > len(b):
        a, b = b, a
    i = j = 0
    diff = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        diff += 1
        if diff > 1:
            return False
        j += 1
    return True


def _phone_suffixes(lead) -> set[str]:
    result: set[str] = set()
    for phone in getattr(lead, "phones_norm", []) or []:
        digits = _digits(phone)
        if len(digits) >= 10:
            result.add(digits[-10:])
    return result


class SocialVerifier:
    def __init__(self, timeout: float = 6.0):
        self.client = httpx.Client(
            headers={"User-Agent": SOCIAL_UA, "Accept-Language": "ru-RU,ru;q=0.9"},
            timeout=httpx.Timeout(timeout, connect=4.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        self._page_cache: dict[str, PageData] = {}
        self._site_cache: dict[str, SiteData] = {}
        self._cache_lock = threading.Lock()

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass

    def _fetch_page(self, url: str, platform: str) -> PageData:
        with self._cache_lock:
            cached = self._page_cache.get(url)
        if cached is not None:
            return cached
        page = PageData(False, 0, url, "")
        try:
            cookies = YOUTUBE_COOKIES if platform == "youtube" else None
            resp = self.client.get(url, cookies=cookies)
            identity, tokens = _identity_text(resp.text, platform) if resp.status_code == 200 else ("", set())
            extra = _extract_page_contacts(resp.text, platform) if resp.status_code == 200 else {
                "phones": set(), "emails": set(), "websites": set(), "socials": set(),
            }
            page = PageData(
                ok=(resp.status_code == 200),
                status=resp.status_code,
                final_url=str(resp.url),
                identity=identity,
                tokens=tokens,
                phones=extra["phones"],
                emails=extra["emails"],
                websites=extra["websites"],
                socials=extra["socials"],
            )
        except Exception:
            page = PageData(False, 0, url, "")
        with self._cache_lock:
            self._page_cache[url] = page
        return page

    def _page_matches(self, lead, page: PageData) -> bool:
        if not page.ok:
            return False
        for brand in _brand_variants(lead):
            if brand in page.identity:
                return True
        # Допускаем одно расхождение в транслитерации (Топган / TopGun)
        for brand_token in _brand_tokens(lead):
            if len(brand_token) < 5:
                continue
            for page_token in page.tokens:
                if len(page_token) >= 5 and _within_one_edit(brand_token, page_token):
                    return True
        for suffix in _phone_suffixes(lead):
            if suffix in page.identity:
                return True
        return False

    def _site_candidates(self, lead) -> list[str]:
        result: list[str] = []
        for site in getattr(lead, "websites", []) or []:
            host = host_of(site)
            if not host:
                continue
            if any(host == h or host.endswith("." + h) for h in SKIP_SITE_HOSTS):
                continue
            if site not in result:
                result.append(site)
            if len(result) >= 2:
                break
        return result

    def _parse_site_page(self, html: str, base_url: str, data: SiteData) -> None:
        if not html:
            return
        hrefs: list[str] = []
        for m in re.finditer(r'''href\s*=\s*["']([^"']+)["']''', html, re.I):
            href = html_lib.unescape(m.group(1).strip())
            if not href or href.startswith(("#", "javascript:")):
                continue
            hrefs.append(href)
        for href in hrefs:
            low = href.lower()
            if low.startswith("mailto:"):
                email = _clean_email(href[7:].split("?", 1)[0])
                if email:
                    data.emails.add(email)
                    data.email_origin.setdefault(email, base_url)
                continue
            if low.startswith("tel:"):
                norm = normalize_phone(href[4:])
                if norm:
                    data.phones.add(norm)
                    data.phone_origin.setdefault(norm, base_url)
                continue
            try:
                absolute = urljoin(base_url, href)
            except Exception:
                continue
            link = parse_social_url(absolute)
            if link:
                data.links.add(link.canonical)
                data.link_origin.setdefault(link.canonical, base_url)

        for m in EMAIL_RE.finditer(html):
            email = _clean_email(m.group(0))
            if email:
                data.emails.add(email)
                data.email_origin.setdefault(email, base_url)
        # телефоны ищем в видимом тексте, чтобы не ловить случайные числа из скриптов
        visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        visible = re.sub(r"<[^>]+>", " ", visible)
        for m in PHONE_RE.finditer(html_lib.unescape(visible)):
            norm = normalize_phone(m.group(0))
            if norm:
                data.phones.add(norm)
                data.phone_origin.setdefault(norm, base_url)

    def _fetch_site_data(self, url: str) -> SiteData:
        with self._cache_lock:
            cached = self._site_cache.get(url)
        if cached is not None:
            return cached
        data = SiteData()
        try:
            resp = self.client.get(url)
            if resp.status_code == 200 and "html" in (resp.headers.get("content-type", "").lower()):
                base = str(resp.url)
                self._parse_site_page(resp.text, base, data)
                # Ищем страницы контактов/о компании на том же домене и забираем их.
                base_host = host_of(base)
                contact_urls: list[str] = []
                about_urls: list[str] = []
                for m in re.finditer(r'''href\s*=\s*["']([^"']+)["']''', resp.text, re.I):
                    href = html_lib.unescape(m.group(1).strip())
                    if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                        continue
                    try:
                        absolute = urljoin(base, href)
                    except Exception:
                        continue
                    if host_of(absolute) != base_host:
                        continue
                    path = urlparse(absolute).path.lower()
                    clean = absolute.split("#", 1)[0]
                    if clean.rstrip("/") == base.rstrip("/"):
                        continue
                    if any(x in path for x in ("contact", "kontakt", "kontakti", "contacts", "kontakty", "svyaz", "feedback")):
                        if clean not in contact_urls:
                            contact_urls.append(clean)
                    elif any(x in path for x in ("about", "o-kompanii", "o_kompanii", "company", "o-nas", "o_nas")):
                        if clean not in about_urls:
                            about_urls.append(clean)
                # Если ссылки на контакты нет, пробуем типовые адреса.
                if not contact_urls:
                    for suffix in ("contacts", "kontakty", "contact"):
                        contact_urls.append(urljoin(base, "/" + suffix))
                for cu in (contact_urls + about_urls)[:3]:
                    try:
                        r2 = self.client.get(cu)
                        if r2.status_code == 200 and "html" in (r2.headers.get("content-type", "").lower()):
                            self._parse_site_page(r2.text, str(r2.url), data)
                    except Exception:
                        continue
        except Exception:
            pass
        with self._cache_lock:
            self._site_cache[url] = data
        return data

    def _site_data(self, lead) -> SiteData:
        out = SiteData()
        for site in self._site_candidates(lead):
            data = self._fetch_site_data(site)
            out.links |= data.links
            out.phones |= data.phones
            out.emails |= data.emails
            for link in data.links:
                out.link_origin.setdefault(link, data.link_origin.get(link, site))
            for phone in data.phones:
                out.phone_origin.setdefault(phone, data.phone_origin.get(phone, site))
            for email in data.emails:
                out.email_origin.setdefault(email, data.email_origin.get(email, site))
        return out

    def verify_lead(self, lead) -> dict:
        """Проверяет соцсети и добирает контакты с официального сайта компании."""
        site = self._site_data(lead)
        raw_items: list[tuple[str, str, SocialLink]] = []
        for field in SOCIAL_FIELDS:
            for raw in getattr(lead, field, []) or []:
                link = parse_social_url(raw)
                if link:
                    raw_items.append((field, raw, link))

        unique: list[SocialLink] = []
        seen: set[str] = set()
        for _, _, link in raw_items:
            if link.canonical in seen:
                continue
            seen.add(link.canonical)
            unique.append(link)

        new_lists: dict[str, list[str]] = {f: [] for f in SOCIAL_FIELDS}
        proof: list[str] = []
        checked = verified = rejected = 0
        lead_phones = set(getattr(lead, "phones_norm", []) or [])

        def add_source(attr: str, key: str, source: str) -> None:
            mapping = getattr(lead, attr, None)
            if mapping is None:
                mapping = {}
                setattr(lead, attr, mapping)
            values = mapping.setdefault(key, [])
            if source and source not in values:
                values.append(source)

        verified_pages: list[tuple[SocialLink, PageData]] = []
        site_bases = {_base_domain(host_of(s)) for s in self._site_candidates(lead) if host_of(s)}
        brand_needles = set(_brand_tokens(lead)) | set(_brand_variants(lead))

        def email_relevant(email: str) -> bool:
            local, _, domain = email.partition("@")
            if _base_domain(domain) in site_bases:
                return True
            local_compact = re.sub(r"[^0-9a-zа-я]+", "", local.lower().replace("ё", "е"))
            return any(len(n) >= 4 and (n in local_compact or n in domain) for n in brand_needles)

        for link in unique:
            checked += 1
            method = ""
            if link.phone:
                phone_norm = normalize_phone(link.phone)
                if phone_norm and phone_norm in lead_phones:
                    method = "телефон"
                elif phone_norm and phone_norm in site.phones:
                    method = "сайт компании"
            if not method and link.kind == "profile" and link.platform not in ("instagram", "facebook", "tiktok", "whatsapp"):
                page = self._fetch_page(link.canonical, link.platform)
                if self._page_matches(lead, page):
                    method = "страница компании"
                    verified_pages.append((link, page))
            if not method and link.canonical in site.links:
                method = "сайт компании"
            if method:
                field = field_for_platform(link.platform)
                if link.canonical not in new_lists[field]:
                    new_lists[field].append(link.canonical)
                proof.append(f"{label_for_platform(link.platform)}: {method}")
                verified += 1
            else:
                rejected += 1

        # Соцсети, которых не было в 2ГИС, но которые стоят на официальном сайте.
        processed = {link.canonical for link in unique}
        socials_added = 0
        for canonical in sorted(site.links):
            if canonical in processed:
                continue
            link = parse_social_url(canonical)
            if not link:
                continue
            field = field_for_platform(link.platform)
            if canonical not in new_lists[field]:
                new_lists[field].append(canonical)
                proof.append(f"{label_for_platform(link.platform)}: сайт компании")
                checked += 1
                verified += 1
                socials_added += 1

        # Источник для каждой соцсети: карточка 2ГИС и/или сайт компании.
        for canonical in site.links:
            site_url = site.link_origin.get(canonical, "")
            add_source("social_sources", canonical, f"Сайт: {site_url}" if site_url else "Сайт")

        def add_contact_proof(text: str) -> None:
            current = list(getattr(lead, "contact_proof", []) or [])
            if text not in current:
                current.append(text)
            lead.contact_proof = current

        phones_added = 0
        for norm in sorted(site.phones):
            site_url = site.phone_origin.get(norm, "")
            source = f"Сайт: {site_url}" if site_url else "Сайт"
            if norm not in lead.phones_norm:
                if len(lead.phones_norm) >= 8:
                    continue
                lead.phones_norm.append(norm)
                lead.phones.append(format_phone(norm))
                phones_added += 1
            add_source("phone_sources", norm, source)
        if phones_added:
            add_contact_proof("Телефон: сайт компании")

        emails_added = 0
        known_emails = {e.lower() for e in getattr(lead, "emails", [])}
        for email in sorted(site.emails):
            site_url = site.email_origin.get(email, "")
            source = f"Сайт: {site_url}" if site_url else "Сайт"
            if email in known_emails:
                add_source("email_sources", email, source)
                continue
            if len(getattr(lead, "emails", [])) >= 6:
                continue
            if not email_relevant(email):
                continue
            lead.emails.append(email)
            known_emails.add(email)
            add_source("email_sources", email, source)
            emails_added += 1
        if emails_added:
            add_contact_proof("E-mail: сайт компании")

        # Контакты из проверенных публичных профилей (ВКонтакте, Telegram, MAX, ОК).
        page_phones_added = 0
        page_emails_added = 0
        websites_added = 0
        for link, page in verified_pages:
            source = f"{label_for_platform(link.platform)}: {link.canonical}"
            for norm in sorted(page.phones):
                if norm not in lead.phones_norm:
                    if len(lead.phones_norm) >= 10:
                        continue
                    lead.phones_norm.append(norm)
                    lead.phones.append(format_phone(norm))
                    phones_added += 1
                    page_phones_added += 1
                add_source("phone_sources", norm, source)
            for email in sorted(page.emails):
                if email in known_emails:
                    add_source("email_sources", email, source)
                    continue
                if len(getattr(lead, "emails", [])) >= 6 or not email_relevant(email):
                    continue
                lead.emails.append(email)
                known_emails.add(email)
                add_source("email_sources", email, source)
                emails_added += 1
                page_emails_added += 1
            for site_url in sorted(page.websites):
                if site_url not in lead.websites:
                    if len(lead.websites) >= 5:
                        continue
                    lead.websites.append(site_url)
                    websites_added += 1
                add_source("website_sources", site_url, source)
            for canonical in sorted(page.socials):
                soc = parse_social_url(canonical)
                if not soc:
                    continue
                field = field_for_platform(soc.platform)
                if canonical not in new_lists[field]:
                    new_lists[field].append(canonical)
                    proof.append(f"{label_for_platform(soc.platform)}: профиль {label_for_platform(link.platform)}")
                    checked += 1
                    verified += 1
                    socials_added += 1
                add_source("social_sources", canonical, source)

        if page_phones_added:
            add_contact_proof("Телефон: профиль компании")
        if page_emails_added:
            add_contact_proof("E-mail: профиль компании")
        if websites_added:
            add_contact_proof("Сайт: профиль компании")

        for field in SOCIAL_FIELDS:
            setattr(lead, field, new_lists[field])
        lead.social_proof = proof
        allowed_socials = {url for f in SOCIAL_FIELDS for url in new_lists[f]}
        social_sources = getattr(lead, "social_sources", None) or {}
        lead.social_sources = {k: v for k, v in social_sources.items() if k in allowed_socials}

        return {
            "checked": checked, "verified": verified, "rejected": rejected,
            "phones_added": phones_added, "emails_added": emails_added,
            "socials_added": socials_added, "websites_added": websites_added,
        }
