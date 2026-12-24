# -*- coding: utf-8 -*-
"""Модель компании-клиента, разбор карточки 2ГИС и объединение дублей."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from muzlead_data import (
    EXCLUDE_NAME_CONTAINS, EXCLUDE_RUBRIC_CONTAINS, SECTOR_BY_KEY,
)
from muzlead_utils import (
    brand_key, classify_from_rubrics, clean_url, extract_city_from_adm,
    extract_country_from_adm, extract_features, format_phone, format_schedule,
    host_of, is_generic_brand, is_identity_domain, norm_text, normalize_phone,
    nice_website, parse_created_date, format_date_ru,
)
from muzlead_social import (
    extract_social_target, field_for_platform, parse_social_url,
)


def _dedupe_append(target: list, values, key_func=None) -> None:
    seen = {key_func(v) for v in target} if key_func else set(target)
    for v in values:
        if v is None:
            continue
        k = key_func(v) if key_func else v
        if k in seen:
            continue
        seen.add(k)
        target.append(v)


@dataclass
class Lead:
    uid: int = 0
    brand: str = ""
    full_name: str = ""
    key: str = ""
    generic: bool = False
    sector_key: str = "food"
    rubric: str = ""
    city: str = ""
    address: str = ""
    phones: list[str] = field(default_factory=list)
    phones_norm: list[str] = field(default_factory=list)
    websites: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    whatsapp: list[str] = field(default_factory=list)
    telegram: list[str] = field(default_factory=list)
    vk: list[str] = field(default_factory=list)
    instagram: list[str] = field(default_factory=list)
    other_social: list[str] = field(default_factory=list)
    rating: float | None = None
    reviews: int = 0
    branch_count: int = 1
    found_points: int = 1
    cities: list[str] = field(default_factory=list)
    addresses: list[str] = field(default_factory=list)
    features: list[str] = field(default_factory=list)
    schedule: str = ""
    url: str = ""
    org_ids: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    chain: bool = False
    opened_date: str = ""
    social_proof: list[str] = field(default_factory=list)
    contact_proof: list[str] = field(default_factory=list)
    source_name: str = "2ГИС"
    company_sources: list[str] = field(default_factory=list)
    phone_sources: dict[str, list[str]] = field(default_factory=dict)
    email_sources: dict[str, list[str]] = field(default_factory=dict)
    website_sources: dict[str, list[str]] = field(default_factory=dict)
    social_sources: dict[str, list[str]] = field(default_factory=dict)

    @property
    def points(self) -> int:
        return max(int(self.branch_count or 1), int(self.found_points or 1), len(self.org_ids) or 1)

    @property
    def sector(self) -> dict:
        return SECTOR_BY_KEY.get(self.sector_key, SECTOR_BY_KEY["food"])

    @property
    def priority_text(self) -> str:
        return "★ Высокий" if self.sector.get("star") else "Средний"

    def display(self) -> dict:
        return {
            "uid": self.uid,
            "brand": self.brand,
            "sector": self.sector["short"],
            "sector_title": self.sector["title"],
            "city": self.city,
            "phone": self.phones[0] if self.phones else "",
            "site": nice_website(self.websites[0]) if self.websites else "",
            "points": self.points,
            "priority": self.priority_text,
            "url": self.url,
            "opened": format_date_ru(self.opened_date) or "—",
            "opened_iso": self.opened_date,
        }


def _first(value: Any) -> str:
    return str(value or "").strip()


def parse_contacts(profile: dict) -> dict:
    phones: list[str] = []
    phones_norm: list[str] = []
    websites: list[str] = []
    emails: list[str] = []
    whatsapp: list[str] = []
    telegram: list[str] = []
    vk: list[str] = []
    instagram: list[str] = []
    other: list[str] = []
    social_lists = {
        "whatsapp": whatsapp, "telegram": telegram, "vk": vk,
        "instagram": instagram, "other_social": other,
    }

    def add_phone(raw: str) -> None:
        norm = normalize_phone(raw)
        if norm and norm not in phones_norm:
            phones_norm.append(norm)
            phones.append(format_phone(norm))

    def add_social(link) -> None:
        field = field_for_platform(link.platform)
        target = social_lists[field]
        if link.canonical not in target:
            target.append(link.canonical)

    def add_url(kind: str, url: str) -> None:
        u = clean_url(url)
        if not u:
            return
        # 2ГИС иногда прячет соцсеть в прокси-ссылку сайта (tilda.ws/proxy...?target=...)
        target = extract_social_target(u)
        link = parse_social_url(target) if target else parse_social_url(u)
        if link:
            add_social(link)
            return
        if kind == "website" and u not in websites:
            websites.append(u)

    for group in profile.get("contact_groups") or []:
        for contact in group.get("contacts") or []:
            ctype = str(contact.get("type", "")).lower().strip()
            text = _first(contact.get("print_text") or contact.get("text") or contact.get("value"))
            url = _first(contact.get("url") or contact.get("value") or contact.get("text"))
            if ctype == "phone":
                add_phone(text or url)
            elif ctype == "website":
                add_url("website", url or text)
            elif ctype in ("email", "e-mail", "mail"):
                email = text or url
                if email and "@" in email and email not in emails:
                    emails.append(email)
            elif ctype in ("whatsapp", "whats_app", "wa"):
                if url:
                    add_url("whatsapp", url)
                elif text:
                    add_phone(text)
                    norm = normalize_phone(text)
                    if norm:
                        link = parse_social_url(f"https://wa.me/{norm.lstrip('+')}")
                        if link:
                            add_social(link)
            elif ctype in ("telegram", "tg"):
                add_url("telegram", url or text)
            elif ctype in ("vkontakte", "vk", "вконтакте"):
                add_url("vk", url or text)
            elif ctype in ("instagram", "inst"):
                add_url("instagram", url or text)
            elif ctype in ("facebook", "youtube", "ok", "odnoklassniki", "twitter", "x", "tiktok",
                            "viber", "skype", "threads", "dzen", "rutube", "pinterest", "linkedin"):
                add_url("other", url or text)
            else:
                # Неизвестный тип: принимаем только если это ссылка на известную соцсеть.
                if url and (url.startswith("http") or "." in url):
                    add_url("other", url)

    domains: list[str] = []
    for site in websites:
        host = host_of(site)
        if is_identity_domain(host) and host not in domains:
            domains.append(host)
    return {
        "phones": phones, "phones_norm": phones_norm, "websites": websites,
        "emails": emails, "whatsapp": whatsapp, "telegram": telegram,
        "vk": vk, "instagram": instagram, "other_social": other, "domains": domains,
    }


def lead_from_profile(profile: dict, city_alias: str, city_name: str,
                      query_sector: str, branch_id: str = "",
                      found_points: int = 1, url_city_alias: str | None = None) -> Lead | None:
    if not isinstance(profile, dict):
        return None
    full_name = _first(profile.get("name"))
    rubrics = profile.get("rubrics") or []
    rubric_names = [str(r.get("name", "")) for r in rubrics if r.get("name")]
    norm_full = norm_text(full_name)
    if any(x in norm_full for x in EXCLUDE_NAME_CONTAINS):
        return None
    if any(x in norm_text(rn) for rn in rubric_names for x in EXCLUDE_RUBRIC_CONTAINS):
        return None
    country = extract_country_from_adm(profile)
    if country and "россия" not in country.lower():
        return None

    name_ex = profile.get("name_ex") or {}
    org = profile.get("org") or {}
    brand = _first(name_ex.get("primary") or org.get("primary") or full_name)
    brand = brand.strip().strip(",").strip()
    if not brand:
        brand = full_name
    key = brand_key(brand)
    if not key:
        return None
    generic = is_generic_brand(key)

    primary_rubric = ""
    for r in rubrics:
        if r.get("kind") == "primary":
            primary_rubric = str(r.get("name", ""))
            break
    if not primary_rubric and rubrics:
        primary_rubric = str(rubrics[0].get("name", ""))
    if not primary_rubric:
        primary_rubric = profile.get("rubric_name") or ""
    sector_key = classify_from_rubrics(rubrics, query_sector)
    if sector_key not in SECTOR_BY_KEY:
        sector_key = query_sector if query_sector in SECTOR_BY_KEY else "food"

    address_name = _first(profile.get("address_name"))
    address_comment = _first(profile.get("address_comment"))
    address = address_name
    if address_comment:
        address = f"{address_name}, {address_comment}" if address_name else address_comment
    actual_city = extract_city_from_adm(profile, city_name or "")
    if actual_city and country:
        # На случай, если карточка открылась в другом городе
        city_for_display = actual_city
    else:
        city_for_display = actual_city or city_name

    contacts = parse_contacts(profile)
    reviews_data = profile.get("reviews") or {}
    try:
        rating = float(reviews_data.get("general_rating")) if reviews_data.get("general_rating") is not None else None
    except (TypeError, ValueError):
        rating = None
    try:
        review_count = int(reviews_data.get("general_review_count") or 0)
    except (TypeError, ValueError):
        review_count = 0
    try:
        branch_count = int(org.get("branch_count") or 1)
    except (TypeError, ValueError):
        branch_count = 1
    org_id = str(org.get("id") or "")
    bid = str(profile.get("id") or branch_id or "")
    alias = url_city_alias or city_alias
    dates = profile.get("dates") or {}
    opened_date = parse_created_date(dates.get("created_at")) if isinstance(dates, dict) else ""

    lead = Lead(
        brand=brand,
        full_name=full_name or brand,
        key=key,
        generic=generic,
        sector_key=sector_key,
        rubric=primary_rubric,
        city=city_for_display,
        address=address,
        phones=contacts["phones"],
        phones_norm=contacts["phones_norm"],
        websites=contacts["websites"],
        emails=contacts["emails"],
        whatsapp=contacts["whatsapp"],
        telegram=contacts["telegram"],
        vk=contacts["vk"],
        instagram=contacts["instagram"],
        other_social=contacts["other_social"],
        rating=rating,
        reviews=review_count,
        branch_count=max(1, branch_count),
        found_points=max(1, int(found_points or 1)),
        features=extract_features(profile),
        schedule=format_schedule(profile.get("schedule")),
        url=f"https://2gis.ru/{alias}/firm/{bid}" if bid else "",
        org_ids=[org_id] if org_id else [],
        domains=contacts["domains"],
        opened_date=opened_date,
    )
    lead.cities = [lead.city] if lead.city else []
    card_source = f"2ГИС: {lead.url}" if lead.url else "2ГИС"
    lead.source_name = "2ГИС"
    lead.company_sources = [card_source]
    lead.phone_sources = {norm: [card_source] for norm in lead.phones_norm}
    lead.email_sources = {email.lower(): [card_source] for email in lead.emails}
    lead.website_sources = {site: [card_source] for site in lead.websites}
    social_urls: list[str] = []
    for url in lead.whatsapp + lead.telegram + lead.vk + lead.instagram + lead.other_social:
        if url not in social_urls:
            social_urls.append(url)
    lead.social_sources = {url: [card_source] for url in social_urls}
    if lead.address:
        lead.addresses = [f"{lead.city}, {lead.address}" if lead.city else lead.address]
    elif lead.city:
        lead.addresses = [lead.city]
    lead.chain = lead.branch_count >= 2 or lead.found_points >= 2
    return lead


class LeadRegistry:
    """Хранит уникальные компании и объединяет филиалы/точки в одну строку."""

    def __init__(self) -> None:
        self.leads: list[Lead] = []
        self.by_org: dict[str, Lead] = {}
        self.by_phone: dict[str, Lead] = {}
        self.by_domain: dict[str, Lead] = {}
        self.by_brand: dict[str, list[Lead]] = defaultdict(list)
        self.by_addr: dict[tuple[str, str, str], Lead] = {}
        self.merged_count = 0

    def _addr_key(self, lead: Lead) -> tuple[str, str, str]:
        return (lead.key, norm_text(lead.city), norm_text(lead.address))

    def load_existing(self, leads: list[Lead]) -> None:
        """Загружает ранее накопленные компании, сохраняя индексы дедупликации."""
        for idx, lead in enumerate(leads, 1):
            lead.uid = idx
            self.leads.append(lead)
            self._index(lead)

    def _index(self, lead: Lead) -> None:
        for oid in lead.org_ids:
            self.by_org[oid] = lead
        for phone in lead.phones_norm:
            self.by_phone.setdefault(phone, lead)
        for domain in lead.domains:
            self.by_domain.setdefault(domain, lead)
        if lead.address:
            self.by_addr.setdefault(self._addr_key(lead), lead)
        if not lead.generic and lead.key:
            lst = self.by_brand[lead.key]
            if lead not in lst:
                lst.append(lead)

    def _find_match(self, new: Lead) -> Lead | None:
        # 1. ID организации в 2ГИС
        for oid in new.org_ids:
            found = self.by_org.get(oid)
            if found:
                return found
        # 2. Телефон
        for phone in new.phones_norm:
            found = self.by_phone.get(phone)
            if found:
                return found
        # 3. Сайт
        for domain in new.domains:
            found = self.by_domain.get(domain)
            if found:
                return found
        # 4. Точный адрес + название
        if new.address:
            found = self.by_addr.get(self._addr_key(new))
            if found:
                return found
        # 5. Название бренда
        if not new.generic and new.key:
            for old in self.by_brand.get(new.key, []):
                if norm_text(old.city) == norm_text(new.city):
                    return old
                if old.chain or new.chain:
                    return old
                if set(old.phones_norm) & set(new.phones_norm):
                    return old
                if set(old.domains) & set(new.domains):
                    return old
        return None

    def brand_known_skip(self, key: str, generic: bool, city: str) -> bool:
        """Можно ли не открывать карточку: бренд уже есть в этом городе или это сеть."""
        if generic or not key:
            return False
        for old in self.by_brand.get(key, []):
            if norm_text(old.city) == norm_text(city) or old.chain:
                return True
        return False

    def add(self, new: Lead) -> tuple[str, Lead]:
        existing = self._find_match(new)
        if existing is None:
            new.uid = len(self.leads) + 1
            self.leads.append(new)
            self._index(new)
            return "new", new
        self._merge(existing, new)
        self.merged_count += 1
        return "merged", existing

    def _merge(self, old: Lead, new: Lead) -> None:
        _dedupe_append(old.org_ids, new.org_ids)
        for norm, formatted in zip(new.phones_norm, new.phones):
            if norm not in old.phones_norm:
                old.phones_norm.append(norm)
                old.phones.append(formatted)
        for site in new.websites:
            if site not in old.websites:
                old.websites.append(site)
        _dedupe_append(old.emails, new.emails, lambda s: s.lower())
        _dedupe_append(old.whatsapp, new.whatsapp, str.lower)
        _dedupe_append(old.telegram, new.telegram, str.lower)
        _dedupe_append(old.vk, new.vk, str.lower)
        _dedupe_append(old.instagram, new.instagram, str.lower)
        _dedupe_append(old.other_social, new.other_social, str.lower)
        _dedupe_append(old.cities, new.cities)
        _dedupe_append(old.addresses, new.addresses)
        _dedupe_append(old.features, new.features, norm_text)
        _dedupe_append(old.social_proof, new.social_proof, str.lower)
        _dedupe_append(old.contact_proof, new.contact_proof, str.lower)
        _dedupe_append(old.company_sources, new.company_sources)
        for attr in ("phone_sources", "email_sources", "website_sources", "social_sources"):
            old_map = getattr(old, attr, None) or {}
            new_map = getattr(new, attr, None) or {}
            for key, sources in new_map.items():
                dest = old_map.setdefault(key, [])
                for source in sources or []:
                    if source not in dest:
                        dest.append(source)
            setattr(old, attr, old_map)
        if len(old.features) > 12:
            old.features = old.features[:12]
        old.domains = []
        for site in old.websites:
            host = host_of(site)
            if is_identity_domain(host) and host not in old.domains:
                old.domains.append(host)
        old.found_points = max(old.found_points, new.found_points)
        old.branch_count = max(old.branch_count, new.branch_count, old.found_points)
        old.chain = old.chain or new.chain or old.branch_count >= 2 or len(old.cities) > 1
        if old.rating is None and new.rating is not None:
            old.rating = new.rating
        if new.reviews > old.reviews:
            old.reviews = new.reviews
        if not old.sector.get("star") and new.sector.get("star"):
            old.sector_key = new.sector_key
            old.rubric = new.rubric or old.rubric
        # Если у основной записи не было контактов, добираем их из филиала
        if not old.address and new.address:
            old.address = new.address
        if not old.city and new.city:
            old.city = new.city
        if not old.schedule and new.schedule:
            old.schedule = new.schedule
        if not old.url and new.url:
            old.url = new.url
        if new.opened_date and new.opened_date > old.opened_date:
            old.opened_date = new.opened_date
        self._index(old)

    @property
    def count_with_phone(self) -> int:
        return sum(1 for l in self.leads if l.phones)


def sorted_leads(leads: list[Lead], by_newest: bool = False) -> list[Lead]:
    from muzlead_data import SECTOR_ORDER
    result = sorted(
        leads,
        key=lambda l: (
            0 if l.sector.get("star") else 1,
            SECTOR_ORDER.get(l.sector_key, 99),
            norm_text(l.city),
            norm_text(l.brand),
        ),
    )
    if by_newest:
        # Сначала самые свежие; при равной дате сохраняется обычный порядок.
        result.sort(key=lambda l: l.opened_date or "", reverse=True)
    return result
