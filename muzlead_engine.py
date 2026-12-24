# -*- coding: utf-8 -*-
"""Движок поиска: 2ГИС → карточки компаний → дедупликация → результаты."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable

import httpx

from muzlead_browser import (
    BrowserError, BrowserSession, BrowserUnavailable, CaptchaError, StoppedError,
    USER_AGENT, search_url,
)
from muzlead_data import SECTORS, SECTOR_BY_KEY
from muzlead_leads import Lead, LeadRegistry, lead_from_profile, parse_contacts, sorted_leads
from muzlead_social import SocialVerifier
from muzlead_storage import LeadStore
from muzlead_osm import OsmClient, build_query, city_bbox, elements_to_leads
from muzlead_utils import (
    brand_key, is_generic_brand, new_period_cutoff, parse_created_date,
    norm_text, parse_initial_state, parse_firm_profile,
)


@dataclass
class Candidate:
    branch_id: str
    brand: str
    full_name: str
    key: str
    generic: bool
    query: str
    sector: str
    points_est: int = 1
    markers_count: int = 1
    opened_hint: str = ""


@dataclass
class SearchResult:
    leads: list[Lead] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    stopped: bool = False
    error: str = ""
    city_labels: list[str] = field(default_factory=list)
    sector_titles: list[str] = field(default_factory=list)
    limit: int = 100
    only_phone: bool = True
    local_only: bool = False
    duration_sec: float = 0.0
    fallback_used: bool = False
    started_at: str = ""
    new_period: str | None = None
    cutoff_date: str = ""


def build_query_plan(sector_keys: list[str]) -> list[tuple[str, str]]:
    """Равномерно чередует сферы: сначала по одному запросу из каждой, затем глубже."""
    lists = []
    for key in sector_keys:
        sector = SECTOR_BY_KEY.get(key)
        if not sector:
            continue
        lists.append((key, list(sector.get("queries") or [])))
    plan: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    seen_queries: set[str] = set()
    depth = 0
    while True:
        added = False
        for key, queries in lists:
            if depth < len(queries):
                q = queries[depth]
                item = (q, key)
                if item not in seen and q not in seen_queries:
                    seen.add(item)
                    seen_queries.add(q)
                    plan.append(item)
                added = True
        if not added:
            break
        depth += 1
    return plan


class SearchEngine:
    BATCH_SIZE = 10
    MAX_WORKERS = 10
    VERIFY_WORKERS = 8

    def __init__(self, cities: list[dict], sector_keys: list[str], limit: int = 100,
                 only_phone: bool = True, local_only: bool = False,
                 new_period: str | None = None,
                 store: LeadStore | None = None,
                 osm_enabled: bool = False,
                 stop_event: threading.Event | None = None,
                 emit: Callable[[str, dict], None] | None = None,
                 prefer_browser: bool = True):
        self.cities = list(cities)
        self.sector_keys = list(sector_keys)
        self.limit = max(1, int(limit))
        self.only_phone = bool(only_phone)
        self.local_only = bool(local_only)
        self.new_period = new_period if new_period in ("6m", "1y") else None
        self.store = store
        self.osm_enabled = bool(osm_enabled)
        self.osm_client: OsmClient | None = None
        self.cutoff_date = new_period_cutoff(self.new_period)
        self.stop_event = stop_event or threading.Event()
        self.emit = emit or (lambda *_: None)
        self.prefer_browser = prefer_browser
        self.registry = LeadRegistry()
        self.browser: BrowserSession | None = None
        self.http: httpx.Client | None = None
        self.social_verifier: SocialVerifier | None = None
        self.verify_executor: ThreadPoolExecutor | None = None
        self._last_store_save = 0.0
        self.stats = {
            "queries": 0, "markers": 0, "brands": 0, "cards_checked": 0,
            "cards_failed": 0, "duplicates_removed": 0, "skipped_known": 0,
            "filtered_phone": 0, "filtered_chain": 0, "empty_queries": 0,
            "fallback_queries": 0, "browser_queries": 0, "new_leads": 0,
            "filtered_old": 0, "new_sorted_queries": 0,
            "social_checked": 0, "social_verified": 0, "social_rejected": 0,
            "site_phones_added": 0, "site_emails_added": 0, "site_socials_added": 0,
            "site_websites_added": 0,
            "base_loaded": 0,
            "osm_queries": 0, "osm_elements": 0, "osm_new": 0, "osm_merged": 0,
            "osm_failed": 0, "osm_skipped": 0,
        }
        self._log = logging.getLogger("muzlead.engine")

    # ------------------------------------------------------------------ utils
    def _status(self, text: str, progress: float | None = None, city: str = "", query: str = "") -> None:
        self.emit("status", {"text": text, "progress": progress, "city": city, "query": query})

    def _logline(self, text: str) -> None:
        self._log.info(text)
        self.emit("log", {"text": text})

    def _stopped(self) -> bool:
        return self.stop_event.is_set()

    def _make_http(self) -> httpx.Client:
        return httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"},
            timeout=httpx.Timeout(12.0, connect=5.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )

    def _save_store(self, force: bool = False) -> None:
        if self.store is None:
            return
        now = time.time()
        if not force and now - self._last_store_save < 8.0:
            return
        try:
            self.store.save_leads(self.registry.leads)
            self._last_store_save = now
        except Exception as exc:
            self._log.warning("Не удалось сохранить накопленную базу: %s", exc)

    def _apply_verify_stats(self, sv: dict) -> None:
        self.stats["social_checked"] += sv.get("checked", 0)
        self.stats["social_verified"] += sv.get("verified", 0)
        self.stats["social_rejected"] += sv.get("rejected", 0)
        self.stats["site_phones_added"] += sv.get("phones_added", 0)
        self.stats["site_emails_added"] += sv.get("emails_added", 0)
        self.stats["site_socials_added"] += sv.get("socials_added", 0)
        self.stats["site_websites_added"] += sv.get("websites_added", 0)

    def _city_existing(self, city_name: str) -> int:
        target = norm_text(city_name)
        count = 0
        for lead in self.registry.leads:
            if norm_text(lead.city) == target or any(norm_text(c) == target for c in (lead.cities or [])):
                count += 1
        return count

    def _import_osm_city(self, city: dict, city_name: str, city_label: str) -> None:
        if not self.osm_enabled or self.osm_client is None or self._stopped():
            return
        if self.new_period:
            if self.stats.get("osm_skipped", 0) == 0:
                self._logline(
                    "OpenStreetMap пропущен: у его организаций нет даты открытия 2ГИС, "
                    "поэтому фильтр «Новые открытия» к нему неприменим."
                )
            self.stats["osm_skipped"] += 1
            return
        bbox = city_bbox(city)
        elements: list[dict] = []
        for start in range(0, len(self.sector_keys), 4):
            if self._stopped():
                return
            chunk = self.sector_keys[start:start + 4]
            query = build_query(chunk, bbox)
            if not query:
                continue
            self._logline(f"OpenStreetMap: запрашиваю {city_label} ({', '.join(chunk)})…")
            found, err = self.osm_client.fetch(query)
            self.stats["osm_queries"] += 1
            if err:
                self.stats["osm_failed"] += 1
                if err == "остановлено":
                    return
                self._logline(f"OpenStreetMap: запрос не удался ({err}).")
                continue
            elements.extend(found)
        if not elements:
            if self.stats.get("osm_failed"):
                self._logline(
                    "OpenStreetMap сейчас недоступен или не вернул данные — продолжаю поиск без него."
                )
            else:
                self._logline("OpenStreetMap: организаций с контактами не найдено (0).")
            return
        self.stats["osm_elements"] += len(elements)
        leads = elements_to_leads(elements, city, self.sector_keys, self.only_phone)
        leads.sort(key=lambda l: (0 if l.phones else 1, norm_text(l.brand)))
        cap = max(5, min(self.limit // 2, 1000))
        added = merged = 0

        def process_lead(lead: Lead) -> None:
            nonlocal added, merged
            if self.only_phone and not lead.phones:
                return
            if not (lead.phones or lead.emails or lead.websites or lead.whatsapp
                    or lead.telegram or lead.vk or lead.instagram or lead.other_social):
                return
            try:
                action, saved = self.registry.add(lead)
            except Exception:
                return
            if action == "new":
                added += 1
                self.stats["new_leads"] += 1
                self.stats["osm_new"] += 1
                self.emit("lead_new", {"lead": saved.display(), "stats": self._stats_view()})
            elif action == "merged":
                merged += 1
                self.stats["osm_merged"] += 1
                self.emit("lead_update", {"lead": saved.display(), "stats": self._stats_view()})

        index = 0
        while index < len(leads) and added < cap and not self._stopped():
            chunk = leads[index:index + 20]
            index += 20
            if self.social_verifier is not None and self.verify_executor is not None:
                futures = {
                    self.verify_executor.submit(self.social_verifier.verify_lead, lead): lead
                    for lead in chunk
                }
                for fut in as_completed(futures):
                    if self._stopped() or added >= cap:
                        break
                    lead = futures[fut]
                    try:
                        sv = fut.result()
                    except Exception:
                        self._log.exception("Ошибка проверки контактов OpenStreetMap")
                        continue
                    self._apply_verify_stats(sv)
                    process_lead(lead)
            else:
                for lead in chunk:
                    if self._stopped() or added >= cap:
                        break
                    if self.social_verifier is not None:
                        try:
                            self._apply_verify_stats(self.social_verifier.verify_lead(lead))
                        except Exception:
                            self._log.exception("Ошибка проверки контактов OpenStreetMap")
                    process_lead(lead)
        self._logline(
            f"OpenStreetMap · {city_label}: организаций с контактами {len(leads)}, "
            f"новых +{added}, объединено с базой {merged}."
        )
        self._save_store()

    # ----------------------------------------------------------- marker layer
    def _markers_to_candidates(self, items: list[dict], query: str, sector: str) -> list[Candidate]:
        """Группирует маркеры по бренду: одна карточка на компанию в городе."""
        grouped: dict[str, dict] = {}
        for it in items or []:
            if not isinstance(it, dict):
                continue
            if it.get("type") and it.get("type") != "branch":
                continue
            raw_id = str(it.get("id") or "")
            branch_id = raw_id.split("_", 1)[0] if "_" in raw_id else raw_id
            if not branch_id.isdigit():
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            name_ex = it.get("name_ex") or {}
            brand = str(name_ex.get("primary") or name).strip() or name
            key = brand_key(brand)
            if not key:
                continue
            generic = is_generic_brand(key)
            dates = it.get("dates") or {}
            hint = parse_created_date(dates.get("created_at")) if isinstance(dates, dict) else ""
            gkey = ("branch:" + branch_id) if generic else ("brand:" + key)
            entry = grouped.get(gkey)
            if entry is None:
                grouped[gkey] = {
                    "branch_id": branch_id, "brand": brand, "full_name": name,
                    "key": key, "generic": generic, "markers": 1, "hint": hint,
                }
            else:
                entry["markers"] += 1
                # Если у бренда несколько карточек, для фильтра новизны берём самую свежую.
                if hint and hint > (entry.get("hint") or ""):
                    entry["hint"] = hint
                    entry["branch_id"] = branch_id
        result: list[Candidate] = []
        for e in grouped.values():
            result.append(Candidate(
                branch_id=e["branch_id"], brand=e["brand"], full_name=e["full_name"],
                key=e["key"], generic=e["generic"], query=query, sector=sector,
                # cluster.count в 2ГИС — размер географического кластера, а не число
                # точек сети, поэтому оценкой сети считаем число отдельных маркеров бренда.
                points_est=e["markers"], markers_count=e["markers"],
                opened_hint=e.get("hint") or "",
            ))
        if self.new_period:
            # В режиме новых открытий сначала самые свежие карточки.
            result.sort(key=lambda c: (c.opened_hint or "", c.points_est), reverse=True)
        else:
            # Сначала бренды, у которых больше точек: они интереснее и чаще сети.
            result.sort(key=lambda c: (-c.points_est, c.brand.lower()))
        return result

    def _fetch_html_search(self, city_alias: str, query: str) -> list[dict]:
        """Резервный способ без браузера: первые 12 организаций со страницы поиска."""
        url = search_url(city_alias, query)
        resp = self.http.get(url)
        if resp.status_code != 200:
            return []
        if "captcha.2gis.ru" in str(resp.url):
            raise CaptchaError("2ГИС запросил проверку браузера")
        state = parse_initial_state(resp.text)
        if not state:
            return []
        profiles = state.get("data", {}).get("entity", {}).get("profile", {}) or {}
        items: list[dict] = []
        for pid, wrapper in profiles.items():
            try:
                data = wrapper.get("data") if isinstance(wrapper, dict) else None
                if not isinstance(data, dict):
                    continue
                items.append({
                    "id": str(data.get("id") or pid),
                    "name": data.get("name") or "",
                    "name_ex": data.get("name_ex") or {},
                    "type": data.get("type") or "branch",
                    "dates": data.get("dates") or {},
                })
            except Exception:
                continue
        return items

    def _fetch_sorted_search(self, city_alias: str, query: str) -> list[dict]:
        """Самые новые карточки 2ГИС: страница с сортировкой «По новизне».

        2ГИС отдаёт до 12 свежих организаций на запрос вместе с датой создания
        карточки. Для фильтра «Новые открытия» это даёт лучшую выборку, чем
        обычная сортировка по релевантности.
        """
        url = (f"https://2gis.ru/{city_alias}/search/{urllib.parse.quote(query, safe='')}"
               f"/filters/sort=opened_time")
        resp = self.http.get(url)
        if resp.status_code != 200:
            return []
        if "captcha.2gis.ru" in str(resp.url):
            raise CaptchaError("2ГИС запросил проверку браузера")
        state = parse_initial_state(resp.text)
        if not state:
            return []
        profiles = state.get("data", {}).get("entity", {}).get("profile", {}) or {}
        items: list[dict] = []
        for pid, wrapper in profiles.items():
            try:
                data = wrapper.get("data") if isinstance(wrapper, dict) else None
                if not isinstance(data, dict):
                    continue
                items.append({
                    "id": str(data.get("id") or pid),
                    "name": data.get("name") or "",
                    "name_ex": data.get("name_ex") or {},
                    "type": data.get("type") or "branch",
                    "dates": data.get("dates") or {},
                })
            except Exception:
                continue
        return items

    def _discover(self, city: dict, query: str, sector: str) -> tuple[list[dict], str]:
        """Возвращает (маркеры, режим: new_sort / browser / fallback)."""
        alias = city["alias"]
        if self.new_period:
            try:
                items = self._fetch_sorted_search(alias, query)
                self.stats["new_sorted_queries"] += 1
                return items, "new_sort"
            except StoppedError:
                raise
            except CaptchaError as exc:
                self._logline(f"Сортировка по новизне: {exc}. Пробую обычную выдачу.")
            except Exception as exc:
                self._logline(f"Сортировка по новизне недоступна ({exc}). Пробую обычную выдачу.")
        if self.browser is not None:
            try:
                res = self.browser.fetch_markers_for_query(alias, query)
                self.stats["browser_queries"] += 1
                return list(res.get("items") or []), "browser"
            except StoppedError:
                raise
            except CaptchaError as exc:
                self._logline(f"Браузер: {exc}. Переключаюсь на облегчённый режим.")
                self._close_browser()
            except BrowserError as exc:
                self._logline(f"Браузер не отдал выдачу ({exc}). Пробую облегчённый режим.")
                self._close_browser()
        # fallback
        try:
            items = self._fetch_html_search(alias, query)
            self.stats["fallback_queries"] += 1
            return items, "fallback"
        except CaptchaError as exc:
            self._logline(f"Облегчённый режим: {exc}")
            return [], "fallback"
        except Exception as exc:
            self._logline(f"Ошибка запроса «{query}»: {exc}")
            return [], "fallback"

    def _close_browser(self) -> None:
        if self.browser is not None:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None

    # --------------------------------------------------------------- firm card
    def _fetch_firm(self, city: dict, cand: Candidate) -> tuple[Lead | None, str]:
        if self._stopped():
            return None, "stopped"
        alias = city["alias"]
        url = f"https://2gis.ru/{alias}/firm/{cand.branch_id}"
        last_error = ""
        for attempt in range(2):
            if self._stopped():
                return None, "stopped"
            try:
                resp = self.http.get(url)
                if resp.status_code == 404:
                    return None, "failed"
                if resp.status_code != 200:
                    last_error = f"HTTP {resp.status_code}"
                elif "captcha.2gis.ru" in str(resp.url):
                    last_error = "captcha"
                else:
                    profile = parse_firm_profile(resp.text)
                    if not profile:
                        last_error = "пустая карточка"
                    else:
                        lead = lead_from_profile(
                            profile, city_alias=alias, city_name=city.get("name", ""),
                            query_sector=cand.sector, branch_id=cand.branch_id,
                            found_points=cand.points_est,
                        )
                        if lead is None:
                            return None, "excluded"
                        return lead, "ok"
            except Exception as exc:
                last_error = str(exc)
            if attempt == 0:
                time.sleep(0.6)
        self._log.debug("Не удалось получить карточку %s: %s", url, last_error)
        return None, "failed"

    # -------------------------------------------------------------------- run
    def run(self) -> SearchResult:
        from datetime import datetime
        started_wall = datetime.now().strftime("%Y-%m-%d %H:%M")
        t0 = time.time()
        result = SearchResult(
            city_labels=[c.get("label") or c.get("name", "") for c in self.cities],
            sector_titles=[SECTOR_BY_KEY[k]["title"] for k in self.sector_keys if k in SECTOR_BY_KEY],
            limit=self.limit, only_phone=self.only_phone, local_only=self.local_only,
            started_at=started_wall, new_period=self.new_period, cutoff_date=self.cutoff_date,
        )
        executor: ThreadPoolExecutor | None = None
        verify_executor: ThreadPoolExecutor | None = None
        error = ""
        stopped = False
        try:
            self.http = self._make_http()
            self.social_verifier = SocialVerifier()
            if self.osm_enabled:
                self.osm_client = OsmClient(stop_event=self.stop_event, log=self._log)
            if self.store is not None:
                try:
                    existing = self.store.load_leads()
                except Exception as exc:
                    existing = []
                    self._logline(f"Не удалось загрузить накопленную базу: {exc}")
                if existing:
                    self.registry.load_existing(existing)
                    self.stats["base_loaded"] = len(existing)
                    self._logline(f"Загружена накопленная база: {len(existing)} компаний.")
                    ordered_existing = sorted_leads(existing)
                    ui_leads = ordered_existing[:2000]
                    self.emit(
                        "base_loaded",
                        {"leads": [l.display() for l in ui_leads], "stats": self._stats_view(), "total": len(existing)},
                    )
                    if len(existing) > len(ui_leads):
                        self._logline(
                            f"В таблице показаны первые {len(ui_leads)} из {len(existing)} компаний базы; "
                            "в Excel попадут все."
                        )
            if self.new_period:
                period_text = "за последние 6 месяцев" if self.new_period == "6m" else "за последний год"
                self._logline(
                    f"Фильтр «Новые открытия»: {period_text} (дата в 2ГИС не раньше {self.cutoff_date}). "
                    "2ГИС сортирует выдачу по новизне, сначала проверяю самые свежие карточки."
                )
            elif self.prefer_browser:
                try:
                    self.browser = BrowserSession(log=self._log.debug, stop_event=self.stop_event)
                    self.browser.start()
                    self._logline("Браузер запущен: сбор полной выдачи 2ГИС.")
                except BrowserUnavailable as exc:
                    self.browser = None
                    self._logline(f"Браузер недоступен ({exc}). Включён облегчённый режим: меньше результатов на запрос.")
                except Exception as exc:
                    self.browser = None
                    self._logline(f"Не удалось запустить браузер ({exc}). Включён облегчённый режим.")
            elif not self.new_period:
                self._logline("Облегчённый режим без браузера.")
            executor = ThreadPoolExecutor(max_workers=self.MAX_WORKERS, thread_name_prefix="muzlead-http")
            verify_executor = ThreadPoolExecutor(max_workers=self.VERIFY_WORKERS, thread_name_prefix="muzlead-verify")
            self.verify_executor = verify_executor
            plan = build_query_plan(self.sector_keys)
            if not plan:
                raise RuntimeError("Не выбрано ни одной сферы поиска")
            active_sectors = len({sec for _, sec in plan})
            total_cities = len(self.cities)
            for city_index, city in enumerate(self.cities):
                if self._stopped():
                    stopped = True
                    break
                alias = city["alias"]
                city_name = city.get("name") or alias
                city_label = city.get("label") or city_name
                city_added = 0
                city_existing = self._city_existing(city_name)
                if city_existing >= self.limit:
                    self._logline(
                        f"{city_label}: в накопленной базе уже {city_existing} компаний "
                        f"(лимит {self.limit}) — перехожу к следующему городу."
                    )
                    self._status(
                        f"{city_name}: в базе уже {city_existing} из {self.limit} — пропускаю",
                        progress=(city_index + 1) / total_cities * 100, city=city_name,
                    )
                    continue
                city_total = city_existing
                city_remaining = max(1, self.limit - city_existing)
                # Чтобы выбранные сферы были представлены равномерно, один запрос
                # не может занять весь оставшийся лимит города.
                city_per_query_cap = max(1, math.ceil(city_remaining / max(1, active_sectors)))
                city_seen: set[str] = set()
                fetched_branches: set[str] = set()
                city_queries = 0
                self._logline(f"Город: {city_label}. Начинаю поиск.")
                for q_index, (query, sector_key) in enumerate(plan):
                    if self._stopped():
                        stopped = True
                        break
                    if city_total >= self.limit:
                        break
                    base_progress = (city_index + min(city_total / max(1, self.limit), 0.99)) / total_cities * 100
                    self._status(
                        f"{city_name} · «{query}» · компаний в городе: {city_total} из {self.limit}",
                        progress=base_progress, city=city_name, query=query,
                    )
                    try:
                        markers, mode = self._discover(city, query, sector_key)
                    except StoppedError:
                        stopped = True
                        break
                    city_queries += 1
                    self.stats["queries"] += 1
                    self.stats["markers"] += len(markers)
                    if not markers:
                        self.stats["empty_queries"] += 1
                        self._logline(f"{city_name} · «{query}»: выдача пуста или недоступна.")
                        continue
                    all_candidates = self._markers_to_candidates(markers, query, sector_key)
                    self.stats["brands"] += len(all_candidates)
                    candidates: list[Candidate] = []
                    for cand in all_candidates:
                        if cand.branch_id in fetched_branches:
                            continue
                        if self.new_period and cand.opened_hint and cand.opened_hint < self.cutoff_date:
                            self.stats["filtered_old"] += 1
                            continue
                        if not cand.generic:
                            if not self.new_period:
                                if self.registry.brand_known_skip(cand.key, cand.generic, city_name):
                                    self.stats["skipped_known"] += 1
                                    continue
                                if cand.key in city_seen:
                                    continue
                        # Для безликих названий ограничиваем число карточек одного названия
                        candidates.append(cand)
                        fetched_branches.add(cand.branch_id)
                        if not cand.generic and not self.new_period:
                            city_seen.add(cand.key)

                    added_this_query = 0
                    merged_this_query = 0

                    def register_lead(lead: Lead) -> None:
                        nonlocal added_this_query, merged_this_query, city_added, city_total
                        action, stored = self.registry.add(lead)
                        if action == "new":
                            city_added += 1
                            city_total += 1
                            added_this_query += 1
                            self.stats["new_leads"] += 1
                            self.emit("lead_new", {"lead": stored.display(), "stats": self._stats_view()})
                        else:
                            merged_this_query += 1
                            self.stats["duplicates_removed"] += 1
                            self.emit("lead_update", {"lead": stored.display(), "stats": self._stats_view()})

                    for start in range(0, len(candidates), self.BATCH_SIZE):
                        if self._stopped():
                            stopped = True
                            break
                        if city_total >= self.limit or added_this_query >= city_per_query_cap:
                            break
                        batch = candidates[start:start + self.BATCH_SIZE]
                        futures = {executor.submit(self._fetch_firm, city, cand): cand for cand in batch}
                        batch_leads: list[Lead] = []
                        for fut in as_completed(futures):
                            cand = futures[fut]
                            if self._stopped():
                                stopped = True
                                break
                            if city_total >= self.limit:
                                # Лимит уже достигнут; остальные карточки этой пачки
                                # не добавляем, чтобы не превышать запрошенное число.
                                break
                            if added_this_query >= city_per_query_cap:
                                break
                            try:
                                lead, status = fut.result()
                            except Exception as exc:
                                self._log.debug("Ошибка карточки: %s", exc)
                                lead, status = None, "failed"
                            if status == "failed":
                                self.stats["cards_failed"] += 1
                                if not cand.generic:
                                    city_seen.discard(cand.key)
                                continue
                            if status != "ok" or lead is None:
                                continue
                            self.stats["cards_checked"] += 1
                            if self.new_period and (not lead.opened_date or lead.opened_date < self.cutoff_date):
                                self.stats["filtered_old"] += 1
                                continue
                            if self.only_phone and not lead.phones:
                                self.stats["filtered_phone"] += 1
                                continue
                            if self.local_only and lead.points > 5:
                                self.stats["filtered_chain"] += 1
                                continue
                            batch_leads.append(lead)
                        if stopped:
                            break
                        if not batch_leads:
                            continue
                        slots = min(
                            len(batch_leads),
                            max(0, self.limit - city_total),
                            max(0, city_per_query_cap - added_this_query),
                        )
                        if slots <= 0:
                            continue
                        verify_batch = batch_leads[:slots]
                        if self.social_verifier is not None and verify_executor is not None:
                            vfutures = {
                                verify_executor.submit(self.social_verifier.verify_lead, lead): lead
                                for lead in verify_batch
                            }
                            for vf in as_completed(vfutures):
                                if self._stopped():
                                    stopped = True
                                    break
                                if city_total >= self.limit or added_this_query >= city_per_query_cap:
                                    break
                                lead = vfutures[vf]
                                try:
                                    sv = vf.result()
                                except Exception as exc:
                                    self._log.debug("Ошибка проверки контактов: %s", exc)
                                    continue
                                self._apply_verify_stats(sv)
                                register_lead(lead)
                        else:
                            for lead in verify_batch:
                                if self._stopped():
                                    stopped = True
                                    break
                                if city_total >= self.limit or added_this_query >= city_per_query_cap:
                                    break
                                register_lead(lead)
                    if self._stopped():
                        stopped = True
                        break
                    mode_label = {
                        "new_sort": "сортировка по новизне",
                        "browser": "браузер",
                        "fallback": "облегч.",
                    }.get(mode, mode)
                    self._logline(
                        f"{city_name} · «{query}» ({mode_label}): карточек/маркеров {len(markers)}, "
                        f"новых компаний +{added_this_query}, объединено дублей {merged_this_query}."
                    )
                    self._save_store()
                    progress = (city_index + min(city_total / max(1, self.limit), 1.0)) / total_cities * 100
                    self._status(
                        f"{city_name} · «{query}» · компаний в городе: {city_total} из {self.limit}",
                        progress=progress, city=city_name, query=query,
                    )
                    if city_total >= self.limit:
                        break
                if not stopped:
                    if city_total < self.limit:
                        self._logline(f"{city_label}: запросы закончились, в городе {city_total} компаний (лимит {self.limit}), новых за запуск +{city_added}.")
                    else:
                        self._logline(f"{city_label}: лимит {self.limit} компаний достигнут, новых за запуск +{city_added}.")
                if not stopped and self.osm_enabled:
                    self._import_osm_city(city, city_name, city_label)
                if not stopped:
                    self._save_store(force=True)
                if stopped:
                    break
                self._status(
                    f"Готово: {city_label} · всего уникальных: {len(self.registry.leads)}",
                    progress=(city_index + 1) / total_cities * 100, city=city_name,
                )
            if self.stats.get("social_checked"):
                self._logline(
                    f"Проверка соцсетей: проверено ссылок {self.stats['social_checked']}, "
                    f"подтверждено {self.stats['social_verified']}, "
                    f"отклонено {self.stats['social_rejected']}."
                )
            if (self.stats.get("site_phones_added") or self.stats.get("site_emails_added")
                    or self.stats.get("site_socials_added") or self.stats.get("site_websites_added")):
                self._logline(
                    "Из сайтов и публичных профилей добавлено: "
                    f"телефонов {self.stats['site_phones_added']}, "
                    f"e-mail {self.stats['site_emails_added']}, "
                    f"соцсетей {self.stats['site_socials_added']}, "
                    f"сайтов {self.stats['site_websites_added']}."
                )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            self._log.exception("Критическая ошибка поиска")
            self._logline(f"Ошибка: {error}")
        finally:
            if executor is not None:
                try:
                    executor.shutdown(wait=not stopped, cancel_futures=True)
                except Exception:
                    pass
            if verify_executor is not None:
                try:
                    verify_executor.shutdown(wait=True, cancel_futures=True)
                except Exception:
                    pass
            self.verify_executor = None
            self._close_browser()
            if self.social_verifier is not None:
                self.social_verifier.close()
            if self.http is not None:
                try:
                    self.http.close()
                except Exception:
                    pass
            if self.osm_client is not None:
                self.osm_client.close()
                self.osm_client = None
        result.leads = list(self.registry.leads)
        result.stats = dict(self.stats)
        result.stopped = stopped
        result.error = error
        result.duration_sec = time.time() - t0
        result.fallback_used = self.stats.get("fallback_queries", 0) > 0
        self._save_store(force=True)
        return result

    def _stats_view(self) -> dict:
        return {
            "unique": len(self.registry.leads),
            "with_phone": self.registry.count_with_phone,
            "cards_checked": self.stats["cards_checked"],
            "duplicates": self.stats["duplicates_removed"],
            "queries": self.stats["queries"],
        }
