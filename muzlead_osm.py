# -*- coding: utf-8 -*-
"""Дополнительный источник: открытые данные OpenStreetMap (Overpass API)."""

from __future__ import annotations

import re
import time

import httpx

from muzlead_data import SECTOR_BY_KEY
from muzlead_leads import Lead
from muzlead_social import (
    EMAIL_RE, SOCIAL_FIELDS, _clean_email, _is_acceptable_website,
    field_for_platform, parse_social_url,
)
from muzlead_utils import (
    brand_key, clean_url, format_phone, host_of, is_generic_brand, is_identity_domain,
    norm_text, normalize_phone,
)


OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.osm.ch/api/interpreter",
)
OVERPASS_HEADERS = {
    "User-Agent": "MuzLead/1.0 (Russia B2B contact parser)",
    "Accept": "application/json",
}
CONTACT_TAGS_RE = (
    "^(phone|contact:phone|mobile|contact:mobile|website|contact:website|url|contact:url|"
    "email|contact:email|vk|contact:vk|telegram|contact:telegram|instagram|contact:instagram|"
    "facebook|contact:facebook|ok|contact:ok|youtube|contact:youtube|whatsapp|contact:whatsapp|"
    "max|contact:max|tiktok|contact:tiktok)$"
)
CONTACT_FILTER = f'[~"{CONTACT_TAGS_RE}"~"."]'


SECTOR_FILTERS: dict[str, list[str]] = {
    "food": [
        'nwr["name"]["amenity"~"^(cafe|restaurant|bar|pub|fast_food|ice_cream|food_court|biergarten)$"]',
        'nwr["name"]["shop"~"^(bakery|confectionery|pastry|coffee)$"]',
    ],
    "beauty": [
        'nwr["name"]["shop"~"^(beauty|hairdresser|nail_salon|tattoo|massage|cosmetics|perfumery)$"]',
        'nwr["name"]["leisure"~"^(spa|sauna)$"]',
        'nwr["name"]["amenity"~"^(spa|sauna)$"]',
    ],
    "fitness": [
        'nwr["name"]["leisure"~"^(fitness_centre|sports_centre|swimming_pool|dance|yoga|pilates)$"]',
        'nwr["name"]["amenity"~"^(gym|fitness_centre)$"]',
    ],
    "hotels": [
        'nwr["name"]["tourism"~"^(hotel|hostel|guest_house|motel|apartment|camp_site|chalet|resort)$"]',
    ],
    "retail": [
        'nwr["name"]["shop"]',
        'nwr["name"]["amenity"="marketplace"]',
    ],
    "entertainment": [
        'nwr["name"]["amenity"~"^(nightclub|cinema|theatre|planetarium|bowling_alley|casino|community_centre|events_venue|conference_centre)$"]',
        'nwr["name"]["leisure"~"^(bowling_alley|amusement_arcade|water_park|ice_rink|trampoline_park|miniature_golf|escape_game|sports_centre)$"]',
        'nwr["name"]["tourism"~"^(museum|zoo|aquarium|theme_park)$"]',
    ],
    "medical": [
        'nwr["name"]["amenity"~"^(clinic|hospital|dentist|doctors|pharmacy|veterinary)$"]',
        'nwr["name"]["healthcare"]',
        'nwr["name"]["shop"~"^(optician|medical_supply)$"]',
    ],
    "education": [
        'nwr["name"]["amenity"~"^(school|kindergarten|college|university|language_school|music_school|driving_school|childcare|training)$"]',
    ],
    "office": [
        'nwr["name"]["office"]',
    ],
    "auto": [
        'nwr["name"]["shop"~"^(car|car_repair|car_parts|tyres|car_wash|car_rental|motorcycle|motorcycle_repair|truck)$"]',
        'nwr["name"]["amenity"~"^(car_wash|car_repair|driving_school)$"]',
    ],
    "event": [
        'nwr["name"]["amenity"~"^(events_venue|conference_centre|community_centre)$"]',
        'nwr["name"]["shop"~"^(wedding|event_agency|party)$"]',
        'nwr["name"]["office"~"^(event_agency|entertainment)$"]',
    ],
    "bath": [
        'nwr["name"]["amenity"~"^(sauna|public_bath|spa)$"]',
        'nwr["name"]["leisure"~"^(sauna|spa)$"]',
    ],
    "pets": [
        'nwr["name"]["shop"~"^(pet|pet_grooming)$"]',
        'nwr["name"]["amenity"~"^(veterinary|animal_boarding|animal_shelter)$"]',
        'nwr["name"]["healthcare"="veterinary"]',
    ],
    "tourism": [
        'nwr["name"]["shop"="travel_agency"]',
        'nwr["name"]["office"="travel_agent"]',
        'nwr["name"]["tourism"~"^(information|attraction)$"]',
    ],
    "photo": [
        'nwr["name"]["shop"~"^(photo|photography)$"]',
        'nwr["name"]["office"="photographer"]',
        'nwr["name"]["craft"="photographer"]',
    ],
}


def city_bbox(city: dict) -> tuple[float, float, float, float]:
    """Приблизительные границы города вокруг его центра (юг, запад, север, восток)."""
    lat = float(city.get("lat") or 0.0)
    lon = float(city.get("lon") or 0.0)
    major = bool(city.get("major"))
    lat_span = 0.22 if major else 0.11
    lon_span = 0.34 if major else 0.16
    return lat - lat_span, lon - lon_span, lat + lat_span, lon + lon_span


def build_query(sector_keys: list[str], bbox: tuple[float, float, float, float]) -> str:
    south, west, north, east = bbox
    bbox_text = f"{south:.5f},{west:.5f},{north:.5f},{east:.5f}"
    clauses: list[str] = []
    for key in sector_keys:
        for clause in SECTOR_FILTERS.get(key, []):
            full = f"{clause}{CONTACT_FILTER}({bbox_text});"
            if full not in clauses:
                clauses.append(full)
    if not clauses:
        return ""
    return "[out:json][timeout:60];(" + "".join(clauses) + ");out center tags;"


class OsmClient:
    def __init__(self, stop_event=None, log=None):
        self.stop_event = stop_event
        self.log = log
        self.client = httpx.Client(
            headers=OVERPASS_HEADERS,
            timeout=httpx.Timeout(90.0, connect=12.0),
            follow_redirects=True,
        )

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass

    def _stopped(self) -> bool:
        return bool(self.stop_event is not None and self.stop_event.is_set())

    def fetch(self, query: str) -> tuple[list[dict], str]:
        if not query:
            return [], "нет запроса"
        last_error = ""
        for endpoint in OVERPASS_ENDPOINTS:
            for attempt in range(2):
                if self._stopped():
                    return [], "остановлено"
                try:
                    resp = self.client.post(endpoint, data={"data": query})
                    if resp.status_code == 200:
                        data = resp.json()
                        elements = data.get("elements") or []
                        if isinstance(elements, list):
                            if elements:
                                return elements, ""
                            last_error = "пустой ответ"
                            break
                    last_error = f"HTTP {resp.status_code}"
                except Exception as exc:
                    last_error = f"{type(exc).__name__}"
                if self._stopped():
                    return [], "остановлено"
                if attempt == 0:
                    time.sleep(2)
        return [], last_error or "нет ответа"


def _split_values(raw: str) -> list[str]:
    return [part.strip() for part in re.split(r";", raw or "") if part.strip()]


def _social_from_value(platform: str, raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    if value.startswith("http://") or value.startswith("https://"):
        link = parse_social_url(value)
        return link.canonical if link else None
    handle = value.lstrip("@").strip("/")
    if not handle:
        return None
    if platform == "vk":
        url = f"https://vk.com/{handle}"
    elif platform == "telegram":
        url = f"https://t.me/{handle}"
    elif platform == "instagram":
        url = f"https://instagram.com/{handle}"
    elif platform == "facebook":
        url = f"https://facebook.com/{handle}"
    elif platform == "ok":
        url = f"https://ok.ru/{handle}"
    elif platform == "youtube":
        url = f"https://youtube.com/@{handle}"
    else:
        return None
    link = parse_social_url(url)
    return link.canonical if link else None


def _classify_sector(tags: dict, selected: list[str]) -> str:
    selected_set = set(selected)
    amenity = tags.get("amenity") or ""
    shop = tags.get("shop") or ""
    leisure = tags.get("leisure") or ""
    tourism = tags.get("tourism") or ""
    healthcare = tags.get("healthcare") or ""
    office = tags.get("office") or ""
    craft = tags.get("craft") or ""

    def pick(key: str, condition: bool) -> str | None:
        return key if condition and key in selected_set else None

    rules = [
        pick("bath", amenity in {"sauna", "public_bath", "spa"} or leisure in {"sauna", "spa"}),
        pick("pets", shop in {"pet", "pet_grooming"} or amenity in {"veterinary", "animal_boarding", "animal_shelter"} or healthcare == "veterinary"),
        pick("food", amenity in {"cafe", "restaurant", "bar", "pub", "fast_food", "ice_cream", "food_court", "biergarten"} or shop in {"bakery", "confectionery", "pastry", "coffee"}),
        pick("hotels", tourism in {"hotel", "hostel", "guest_house", "motel", "apartment", "camp_site", "chalet", "resort"}),
        pick("fitness", leisure in {"fitness_centre", "sports_centre", "swimming_pool", "dance", "yoga", "pilates"} or amenity in {"gym", "fitness_centre"}),
        pick("beauty", shop in {"beauty", "hairdresser", "nail_salon", "tattoo", "massage", "cosmetics", "perfumery"}),
        pick("auto", shop in {"car", "car_repair", "car_parts", "tyres", "car_wash", "car_rental", "motorcycle", "motorcycle_repair", "truck"} or amenity in {"car_wash", "car_repair"}),
        pick("medical", amenity in {"clinic", "hospital", "dentist", "doctors", "pharmacy", "veterinary"} or bool(healthcare) or shop in {"optician", "medical_supply"}),
        pick("education", amenity in {"school", "kindergarten", "college", "university", "language_school", "music_school", "driving_school", "childcare", "training"}),
        pick("event", amenity in {"events_venue", "conference_centre", "community_centre"} or shop in {"wedding", "event_agency", "party"} or office in {"event_agency", "entertainment"}),
        pick("tourism", shop == "travel_agency" or office == "travel_agent" or tourism in {"information", "attraction"}),
        pick("photo", shop in {"photo", "photography"} or office == "photographer" or craft == "photographer"),
        pick("entertainment", amenity in {"nightclub", "cinema", "theatre", "planetarium", "bowling_alley", "casino"} or leisure in {"bowling_alley", "amusement_arcade", "water_park", "ice_rink", "trampoline_park", "miniature_golf", "escape_game"} or tourism in {"museum", "zoo", "aquarium", "theme_park"}),
        pick("office", bool(office)),
        pick("retail", bool(shop) or amenity == "marketplace"),
    ]
    for result in rules:
        if result:
            return result
    return selected[0] if selected else "food"


def _clean_city_name(raw: str) -> str:
    value = re.sub(r"^\s*(?:г\.?|город)\s*", "", (raw or "").strip(), flags=re.I)
    return value.strip()


def elements_to_leads(elements: list[dict], city: dict, sector_keys: list[str], only_phone: bool) -> list[Lead]:
    city_name = city.get("name") or city.get("alias") or ""
    leads: list[Lead] = []
    seen_ids: set[str] = set()
    for element in elements or []:
        try:
            etype = str(element.get("type") or "node")
            eid = str(element.get("id") or "")
            if not eid:
                continue
            osm_id = f"{etype}/{eid}"
            if osm_id in seen_ids:
                continue
            seen_ids.add(osm_id)
            tags = element.get("tags") or {}
            name = (tags.get("name:ru") or tags.get("name") or tags.get("brand") or "").strip()
            if not name:
                continue
            country = (tags.get("addr:country") or "").strip().lower()
            if country and country not in {"ru", "rus", "russia", "россия", "рф"}:
                continue

            osm_url = f"https://www.openstreetmap.org/{etype}/{eid}"
            source = f"OpenStreetMap: {osm_url}"
            phone_norms: list[str] = []
            phones: list[str] = []
            for key in ("phone", "contact:phone", "mobile", "contact:mobile", "phone:mobile"):
                for raw in _split_values(tags.get(key) or ""):
                    norm = normalize_phone(raw)
                    if norm and norm not in phone_norms:
                        phone_norms.append(norm)
                        phones.append(format_phone(norm))
            emails: list[str] = []
            for key in ("email", "contact:email"):
                for raw in _split_values(tags.get(key) or ""):
                    email = _clean_email(raw)
                    if email and email not in emails:
                        emails.append(email)
            websites: list[str] = []
            social_lists: dict[str, list[str]] = {f: [] for f in SOCIAL_FIELDS}
            social_platforms = {
                "vk": "vk", "contact:vk": "vk",
                "telegram": "telegram", "contact:telegram": "telegram",
                "instagram": "instagram", "contact:instagram": "instagram",
                "facebook": "facebook", "contact:facebook": "facebook",
                "ok": "ok", "contact:ok": "ok",
                "youtube": "youtube", "contact:youtube": "youtube",
                "tiktok": "tiktok", "contact:tiktok": "tiktok",
            }
            for key in ("website", "contact:website", "url", "contact:url"):
                for raw in _split_values(tags.get(key) or ""):
                    url = clean_url(raw)
                    if not url:
                        continue
                    link = parse_social_url(url)
                    if link:
                        field = field_for_platform(link.platform)
                        if link.canonical not in social_lists[field]:
                            social_lists[field].append(link.canonical)
                    elif _is_acceptable_website(url) and url not in websites:
                        websites.append(url)
            for key, platform in social_platforms.items():
                for raw in _split_values(tags.get(key) or ""):
                    canonical = _social_from_value(platform, raw)
                    if not canonical:
                        continue
                    link = parse_social_url(canonical)
                    if not link:
                        continue
                    field = field_for_platform(link.platform)
                    if canonical not in social_lists[field]:
                        social_lists[field].append(canonical)

            if only_phone and not phones:
                continue
            if not (phones or emails or websites or any(social_lists.values())):
                continue

            raw_city = _clean_city_name(tags.get("addr:city") or "")
            city_value = raw_city if raw_city and re.search(r"[А-Яа-яЁё]", raw_city) else city_name
            street = (tags.get("addr:street") or "").strip()
            house = (tags.get("addr:housenumber") or "").strip()
            if street and house:
                address = f"{street}, {house}"
            elif street:
                address = street
            else:
                address = (tags.get("addr:full") or tags.get("addr:place") or "").strip()

            sector_key = _classify_sector(tags, sector_keys)
            sector = SECTOR_BY_KEY.get(sector_key) or SECTOR_BY_KEY["food"]
            features: list[str] = []
            if tags.get("cuisine"):
                features.append(f"Кухня: {tags['cuisine'].replace(';', ', ')}")
            for key, label in (
                ("outdoor_seating", "Летняя веранда"), ("takeaway", "Навынос"),
                ("delivery", "Доставка"), ("wheelchair", "Доступно для маломобильных"),
            ):
                value = (tags.get(key) or "").strip().lower()
                if value in {"yes", "true", "1", "designated", "limited"}:
                    features.append(label)

            lead = Lead(
                brand=name,
                full_name=name,
                key=brand_key(name),
                generic=is_generic_brand(name),
                sector_key=sector_key,
                rubric=sector.get("short") or sector.get("title") or "",
                city=city_value,
                address=address,
                phones=phones,
                phones_norm=phone_norms,
                websites=websites,
                emails=emails,
                whatsapp=social_lists["whatsapp"],
                telegram=social_lists["telegram"],
                vk=social_lists["vk"],
                instagram=social_lists["instagram"],
                other_social=social_lists["other_social"],
                cities=[city_value] if city_value else [],
                addresses=[address] if address else [],
                features=features,
                schedule=(tags.get("opening_hours") or "").strip(),
                url=osm_url,
                org_ids=[f"osm:{etype}:{eid}"],
                domains=[],
                source_name="OpenStreetMap",
                company_sources=[source],
                phone_sources={norm: [source] for norm in phone_norms},
                email_sources={email.lower(): [source] for email in emails},
                website_sources={site: [source] for site in websites},
                social_sources={
                    url: [source] for values in social_lists.values() for url in values
                },
            )
            for site in websites:
                host = host_of(site)
                if is_identity_domain(host) and host not in lead.domains:
                    lead.domains.append(host)
            leads.append(lead)
        except Exception:
            continue
    return leads
