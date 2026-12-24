# -*- coding: utf-8 -*-
"""Экспорт результатов в Excel и CSV."""

from __future__ import annotations

import csv
import os
import re
from pathlib import Path

import xlsxwriter

from muzlead_data import APP_NAME, CLIENT_COLUMNS, SECTORS, SECTOR_ORDER
from muzlead_engine import SearchResult
from muzlead_leads import Lead, sorted_leads
from muzlead_social import label_for_platform, parse_social_url
from muzlead_utils import (
    file_stamp, format_date_ru, host_of, nice_phone_from_url, nice_website, now_stamp,
)


def _first(values: list[str]) -> str:
    return values[0] if values else ""


SOCIAL_FIELD_LABELS = {
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "vk": "ВКонтакте",
    "instagram": "Instagram",
    "other_social": "Соцсеть",
}


def _source_short(source: str) -> str:
    value = (source or "").strip()
    if value.startswith("2ГИС"):
        return "2ГИС (карточка)"
    if value.startswith("OpenStreetMap"):
        return "OpenStreetMap"
    if value.startswith("Сайт:"):
        url = value.split(":", 1)[1].strip()
        host = host_of(url) if url else ""
        return f"Сайт: {host}" if host else "Сайт"
    if ":" in value:
        label, url = value.split(":", 1)
        host = host_of(url.strip()) if url.strip() else ""
        return f"{label.strip()}: {host}" if host else label.strip()
    return value


def _company_sources(lead: Lead) -> list[str]:
    sources = list(getattr(lead, "company_sources", []) or [])
    if sources:
        return sources
    return [f"2ГИС: {lead.url}" if lead.url else "2ГИС"]


def _company_source_text(lead: Lead) -> str:
    labels = []
    for source in _company_sources(lead):
        label = _source_short(source)
        if label and label not in labels:
            labels.append(label)
    return ", ".join(labels) or "2ГИС (карточка)"


def _source_parts(source: str, fallback: str) -> tuple[str, str]:
    value = (source or "").strip()
    if value.startswith("2ГИС:"):
        return "2ГИС (карточка)", value.split(":", 1)[1].strip() or fallback
    if value.startswith("Сайт:"):
        return "Сайт компании", value.split(":", 1)[1].strip() or fallback
    if ":" in value:
        label, rest = value.split(":", 1)
        label = label.strip() or "Источник"
        if label == "2ГИС":
            label = "2ГИС (карточка)"
        elif label == "Сайт":
            label = "Сайт компании"
        return label, rest.strip() or fallback
    return value or "Источник не указан", fallback


def _source_texts(lead: Lead) -> tuple[str, str, str]:
    """Три текстовых блока: источники телефонов, e-mail и соцсетей."""
    fallback = f"2ГИС: {lead.url}" if lead.url else "2ГИС"
    phone_lines: list[str] = []
    for norm, phone in zip(lead.phones_norm, lead.phones):
        srcs = lead.phone_sources.get(norm) or [fallback]
        phone_lines.append(f"{phone} — " + ", ".join(_source_short(s) for s in srcs))
    email_lines: list[str] = []
    for email in lead.emails:
        srcs = lead.email_sources.get(email.lower()) or [fallback]
        email_lines.append(f"{email} — " + ", ".join(_source_short(s) for s in srcs))
    social_lines: list[str] = []
    for field, field_label in SOCIAL_FIELD_LABELS.items():
        for url in getattr(lead, field, []) or []:
            link = parse_social_url(url)
            label = label_for_platform(link.platform) if link else field_label
            srcs = lead.social_sources.get(url) or [fallback]
            social_lines.append(f"{label} — " + ", ".join(_source_short(s) for s in srcs))
    return "\n".join(phone_lines), "\n".join(email_lines), "\n".join(social_lines)


def build_source_rows(leads: list[Lead]) -> list[list]:
    """Строки листа «Источники контактов»: по строке на каждый контакт и источник."""
    rows: list[list] = []

    def add(idx: int, lead: Lead, ctype: str, value: str, source: str) -> None:
        label, url = _source_parts(source, lead.url)
        rows.append([idx, lead.brand, lead.city, ctype, value, label, url])

    for idx, lead in enumerate(leads, 1):
        fallback = f"2ГИС: {lead.url}" if lead.url else "2ГИС"
        for source in _company_sources(lead):
            label, url = _source_parts(source, lead.url)
            if label == "2ГИС (карточка)":
                ctype = "Карточка компании"
                value = "Название, адрес, рейтинг, отзывы, часы работы, особенности"
            elif label == "OpenStreetMap":
                ctype = "Профиль OpenStreetMap"
                value = "Название, адрес, телефон, сайт, соцсети, часы работы"
            else:
                ctype = "Профиль компании"
                value = "Название, адрес, контакты"
            rows.append([idx, lead.brand, lead.city, ctype, value, label, url])
        for site in lead.websites:
            for source in lead.website_sources.get(site) or [fallback]:
                add(idx, lead, "Сайт", site, source)
        for norm, phone in zip(lead.phones_norm, lead.phones):
            for source in lead.phone_sources.get(norm) or [fallback]:
                add(idx, lead, "Телефон", phone, source)
        for email in lead.emails:
            for source in lead.email_sources.get(email.lower()) or [fallback]:
                add(idx, lead, "E-mail", email, source)
        for field, field_label in SOCIAL_FIELD_LABELS.items():
            for url in getattr(lead, field, []) or []:
                link = parse_social_url(url)
                ctype = label_for_platform(link.platform) if link else field_label
                for source in lead.social_sources.get(url) or [fallback]:
                    add(idx, lead, ctype, url, source)
    return rows


def lead_values(lead: Lead, number: int, multiline: bool = True) -> list:
    """Значения строки в порядке CLIENT_COLUMNS."""
    sep = "\n" if multiline else " | "
    extra_phones = "; ".join(lead.phones[1:])
    phone_src, email_src, social_src = _source_texts(lead)
    if not multiline:
        phone_src = phone_src.replace("\n", sep)
        email_src = email_src.replace("\n", sep)
        social_src = social_src.replace("\n", sep)
    return [
        number,
        lead.priority_text,
        lead.brand,
        _company_source_text(lead),
        lead.full_name,
        lead.sector["title"],
        lead.rubric,
        format_date_ru(lead.opened_date),
        lead.city,
        lead.address,
        _first(lead.phones),
        extra_phones,
        _first(lead.websites),
        "; ".join(lead.emails),
        sep.join(lead.whatsapp),
        sep.join(lead.telegram),
        sep.join(lead.vk),
        sep.join(lead.instagram),
        sep.join(lead.other_social),
        "; ".join(lead.social_proof),
        "; ".join(lead.contact_proof),
        phone_src,
        email_src,
        social_src,
        lead.rating if lead.rating is not None else "",
        lead.reviews,
        lead.points,
        len(lead.cities),
        ", ".join(lead.cities),
        len(lead.addresses),
        "; ".join(lead.features),
        lead.schedule,
        lead.sector["trigger"],
        lead.url,
    ]


def _unique_path(folder: Path, stem: str, ext: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}{ext}"
    counter = 2
    while path.exists():
        path = folder / f"{stem}_{counter}{ext}"
        counter += 1
    return path


def _csv_value(value) -> str:
    if value is None:
        return ""
    return str(value)


def write_csv(leads: list[Lead], path: str | Path) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=";", lineterminator="\r\n")
        writer.writerow([c[0] for c in CLIENT_COLUMNS])
        for i, lead in enumerate(leads, 1):
            values = lead_values(lead, i, multiline=False)
            writer.writerow([_csv_value(v) for v in values])


SOURCE_COLUMNS = ["№", "Компания", "Город", "Тип контакта", "Значение", "Источник", "Ссылка на источник"]


def write_sources_csv(leads: list[Lead], path: str | Path) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=";", lineterminator="\r\n")
        writer.writerow(SOURCE_COLUMNS)
        for row in build_source_rows(leads):
            writer.writerow([_csv_value(v) for v in row])


def _estimate_lines(value, width: int) -> int:
    if value is None:
        return 1
    text = str(value)
    if not text:
        return 1
    chars_per_line = max(6, int(width * 1.15))
    lines = 0
    for part in text.splitlines() or [""]:
        lines += max(1, (len(part) + chars_per_line - 1) // chars_per_line)
    return lines


def write_xlsx(result: SearchResult, path: str | Path) -> None:
    leads = sorted_leads(result.leads, by_newest=bool(getattr(result, "new_period", None)))
    wb = xlsxwriter.Workbook(str(path))
    wb.set_properties({
        "title": "Клиенты для музыкального сопровождения бизнеса",
        "subject": "База организаций из 2ГИС (Россия)",
        "author": APP_NAME,
        "comments": "Собрано MuzLead. Только публичные контакты организаций.",
    })
    base_font = "Segoe UI"
    navy = "#163A5F"
    green = "#1E6B4F"
    light = "#F6F3EC"
    border = "#DDD7CA"
    fmt_cache: dict = {}

    def fmt(kind: str = "text", zebra: bool = False, wrap: bool = True, bold: bool = False,
            color: str | None = None, size: int = 10):
        key = (kind, zebra, wrap, bold, color, size)
        if key in fmt_cache:
            return fmt_cache[key]
        f = {
            "font_name": base_font, "font_size": size, "valign": "top",
            "border": 1, "border_color": border,
            "bg_color": light if zebra else "#FFFFFF",
            "text_wrap": wrap,
        }
        if bold:
            f["bold"] = True
        if color:
            f["font_color"] = color
        if kind == "center":
            f["align"] = "center"
        elif kind == "link":
            f["font_color"] = "#1A5FB4"
            f["underline"] = 1
            f["align"] = "left"
        else:
            f["align"] = "left"
        if kind == "number":
            f["align"] = "center"
            f["num_format"] = "0.0"
        elif kind == "int":
            f["align"] = "center"
            f["num_format"] = "0"
        result_fmt = wb.add_format(f)
        fmt_cache[key] = result_fmt
        return result_fmt

    # ------------------------------------------------------------ «Клиенты»
    ws = wb.add_worksheet("Клиенты")
    ws.set_tab_color(green)
    headers = [c[0] for c in CLIENT_COLUMNS]
    header_fmt = wb.add_format({
        "font_name": base_font, "font_size": 10, "bold": True,
        "font_color": "#FFFFFF", "bg_color": navy, "align": "center",
        "valign": "vcenter", "text_wrap": True, "border": 1, "border_color": navy,
    })
    for col, (title, width, _) in enumerate(CLIENT_COLUMNS):
        ws.set_column(col, col, width)
        ws.write(0, col, title, header_fmt)
    ws.set_row(0, 38)
    ws.freeze_panes(1, 3)
    last_row = max(1, len(leads))
    ws.autofilter(0, 0, last_row, len(headers) - 1)
    ws.set_landscape()
    ws.set_paper(9)
    ws.fit_to_pages(1, 0)
    ws.repeat_rows(0)

    wrap_cols = {c[0]: c[2] for c in CLIENT_COLUMNS}
    widths = [c[1] for c in CLIENT_COLUMNS]
    hyperlink_cols = {"Сайт", "WhatsApp", "Telegram", "ВКонтакте", "Instagram", "Ссылка на источник", "Другие соцсети"}

    for idx, lead in enumerate(leads):
        row = idx + 1
        values = lead_values(lead, idx + 1, multiline=True)
        zebra = (idx % 2 == 1)
        max_lines = 1
        for col, (title, width, _) in enumerate(CLIENT_COLUMNS):
            value = values[col]
            if title == "Приоритет":
                ws.write_string(row, col, str(value),
                                fmt("center", zebra, True, True,
                                    green if lead.sector.get("star") else "#7A6A53", 9))
            elif title == "Телефон":
                ws.write_string(row, col, str(value), fmt("text", zebra, True))
            elif title == "Дата открытия (2ГИС)":
                ws.write_string(row, col, str(value), fmt("center", zebra, False))
            elif title in ("Рейтинг 2ГИС", "Отзывов", "Точек в сети (оценка)", "Городов найдено", "Адресов найдено"):
                if isinstance(value, (int, float)):
                    if title == "Рейтинг 2ГИС":
                        ws.write_number(row, col, float(value), fmt("number", zebra, False))
                    else:
                        ws.write_number(row, col, int(value), fmt("int", zebra, False))
                else:
                    ws.write_string(row, col, "", fmt("center", zebra, False))
            elif title == "№":
                ws.write_number(row, col, int(value), fmt("int", zebra, False))
            elif title in hyperlink_cols and isinstance(value, str) and value:
                # Ссылки: одна ссылка — кликабельная; несколько — текстом.
                lines = [x.strip() for x in value.splitlines() if x.strip()]
                if len(lines) == 1 and lines[0].startswith("http"):
                    url = lines[0]
                    if title == "Сайт":
                        display = nice_website(url)
                    elif title in ("WhatsApp", "Telegram"):
                        display = nice_phone_from_url(url)
                    elif title == "Ссылка на источник":
                        display = "Открыть профиль OpenStreetMap" if "openstreetmap.org" in url else "Открыть карточку в 2ГИС"
                    else:
                        display = url.replace("https://", "").replace("http://", "").rstrip("/")
                    ws.write_url(row, col, url, fmt("link", zebra, True), string=display, tip=url)
                    max_lines = max(max_lines, _estimate_lines(display, widths[col]))
                else:
                    # Несколько ссылок: каждая с новой строки, первая — гиперссылка
                    parts = []
                    for j, u in enumerate(lines):
                        if u.startswith("http"):
                            parts.append(u)
                        else:
                            parts.append(u)
                    text = "\n".join(parts)
                    ws.write_string(row, col, text, fmt("text", zebra, True, color="#1A5FB4"))
                    max_lines = max(max_lines, _estimate_lines(text, widths[col]))
            else:
                ws.write_string(row, col, str(value) if value is not None else "", fmt("text", zebra, True))
                if wrap_cols[title]:
                    max_lines = max(max_lines, _estimate_lines(value, widths[col]))
        ws.set_row(row, min(105, max(22, max_lines * 14 + 5)))

    ws.set_default_row(22)

    # ------------------------------------------------- «Источники контактов»
    src_ws = wb.add_worksheet("Источники контактов")
    src_ws.set_tab_color("#7A5C9E")
    src_widths = [5, 28, 17, 20, 42, 18, 62]
    for c_idx, (title, width) in enumerate(zip(SOURCE_COLUMNS, src_widths)):
        src_ws.set_column(c_idx, c_idx, width)
        src_ws.write(0, c_idx, title, header_fmt)
    src_ws.set_row(0, 32)
    src_ws.freeze_panes(1, 3)
    src_rows = build_source_rows(leads)
    src_ws.autofilter(0, 0, max(1, len(src_rows)), len(SOURCE_COLUMNS) - 1)
    src_ws.set_landscape()
    src_ws.fit_to_pages(1, 0)
    src_ws.repeat_rows(0)
    for r_idx, row in enumerate(src_rows, 1):
        zebra = (r_idx % 2 == 0)
        for c_idx, val in enumerate(row):
            if c_idx == 0:
                src_ws.write_number(r_idx, c_idx, int(val), fmt("int", zebra, False))
            else:
                src_ws.write_string(r_idx, c_idx, str(val), fmt("text", zebra, True))
        lines = max(_estimate_lines(row[4], src_widths[4]), _estimate_lines(row[6], src_widths[6]))
        src_ws.set_row(r_idx, min(60, max(20, lines * 14 + 4)))

    # --------------------------------------------------------- «Кому продавать»
    gs = wb.add_worksheet("Кому продавать")
    gs.set_tab_color("#C98B2E")
    title_fmt = wb.add_format({
        "font_name": base_font, "font_size": 16, "bold": True, "font_color": "#FFFFFF",
        "bg_color": navy, "align": "left", "valign": "vcenter", "indent": 1,
    })
    sub_fmt = wb.add_format({
        "font_name": base_font, "font_size": 10, "font_color": "#4B5563",
        "italic": True, "text_wrap": True, "valign": "vcenter",
    })
    cell_fmt = wb.add_format({
        "font_name": base_font, "font_size": 10, "valign": "top", "text_wrap": True,
        "border": 1, "border_color": border, "bg_color": "#FFFFFF",
    })
    cell_alt = wb.add_format({
        "font_name": base_font, "font_size": 10, "valign": "top", "text_wrap": True,
        "border": 1, "border_color": border, "bg_color": light,
    })
    prio_fmt = wb.add_format({
        "font_name": base_font, "font_size": 10, "bold": True, "valign": "top",
        "text_wrap": True, "align": "center", "border": 1, "border_color": border,
        "font_color": green, "bg_color": "#EEF6F0",
    })
    prio_med = wb.add_format({
        "font_name": base_font, "font_size": 10, "bold": True, "valign": "top",
        "text_wrap": True, "align": "center", "border": 1, "border_color": border,
        "font_color": "#7A6A53", "bg_color": "#F7F4EE",
    })
    gs.merge_range(0, 0, 0, 4, "Кому предлагать музыку: приоритеты и аргументы", title_fmt)
    gs.set_row(0, 32)
    gs.merge_range(1, 0, 1, 4,
                   "Сначала обзвоните сферы со звёздочкой: там музыка влияет на атмосферу, длительность визита и средний чек. "
                   "Остальные сферы — хороший второй эшелон: спокойный фон в зоне ожидания и для сотрудников.", sub_fmt)
    gs.set_row(1, 36)
    gheaders = ["Приоритет", "Сфера", "Почему музыка актуальна", "Что предложить", "Пример первого сообщения"]
    for c, title in enumerate(gheaders):
        gs.write(3, c, title, header_fmt)
    gs.set_row(3, 32)
    gwidths = [14, 28, 58, 58, 62]
    for c, width in enumerate(gwidths):
        gs.set_column(c, c, width)
    row = 4
    for sector in SECTORS:
        alt = row % 2 == 0
        ws_fmt = cell_alt if alt else cell_fmt
        gs.write_string(row, 0, "★ Высокий" if sector["star"] else "Средний", prio_fmt if sector["star"] else prio_med)
        gs.write_string(row, 1, sector["title"], ws_fmt)
        gs.write_string(row, 2, sector["why"], ws_fmt)
        gs.write_string(row, 3, sector["offer"], ws_fmt)
        gs.write_string(row, 4, sector["pitch"], ws_fmt)
        lines = max(_estimate_lines(sector["why"], gwidths[2]),
                    _estimate_lines(sector["offer"], gwidths[3]),
                    _estimate_lines(sector["pitch"], gwidths[4]))
        gs.set_row(row, max(48, lines * 14 + 10))
        row += 1
    gs.merge_range(row + 1, 0, row + 1, 4,
                   "Совет: начните с одной сферы и 2–3 городов — так проще проверить скрипт и получить первые ответы. "
                   "В сообщении называйте конкретный повод: «атмосфера и вечерний поток гостей», «комфорт клиента в зоне ожидания».", sub_fmt)
    gs.set_row(row + 1, 42)

    # ------------------------------------------------------------- «О поиске»
    ins = wb.add_worksheet("О поиске")
    ins.set_tab_color("#6B7C93")
    ins.set_column(0, 0, 34)
    ins.set_column(1, 1, 105)
    ins.merge_range(0, 0, 0, 1, "Параметры и методика поиска", title_fmt)
    ins.set_row(0, 30)
    left_fmt = wb.add_format({
        "font_name": base_font, "font_size": 10, "bold": True, "valign": "top",
        "text_wrap": True, "bg_color": light, "border": 1, "border_color": border,
    })
    right_fmt = wb.add_format({
        "font_name": base_font, "font_size": 10, "valign": "top", "text_wrap": True,
        "border": 1, "border_color": border,
    })
    stats = result.stats or {}
    info = [
        ("Дата формирования", now_stamp()),
        ("Источник данных", "2ГИС (публичные карточки организаций). Поиск выполняется по обычным страницам сайта."),
        ("География", "Только Россия: справочник городов отфильтрован по country_code = ru, в карточках проверяется страна «Россия»."),
        ("Источники данных",
         "Карточка 2ГИС, профиль OpenStreetMap, официальный сайт и публичные профили компании. На листе «Источники контактов» "
         "для каждого телефона, e-mail, сайта и соцсети указано, откуда он взят, со ссылкой на источник. В главном листе "
         "источники кратко указаны в колонках «Источник компании», «Источники: телефоны», «Источники: e-mail», «Источники: соцсети»."),
        ("Города", ", ".join(result.city_labels) or "—"),
        ("Сферы", "; ".join(result.sector_titles) or "—"),
        ("Фильтр «Новые открытия»",
         {"6m": "за последние 6 месяцев", "1y": "за последний год"}.get(getattr(result, "new_period", None), "не включён")),
        ("Дата отсечения", getattr(result, "cutoff_date", "") or "—"),
        ("Лимит компаний на город", str(result.limit)),
        ("Уникальных компаний в файле", str(len(leads))),
        ("Загружено из накопленной базы", str(stats.get("base_loaded", 0))),
        ("Новых за этот запуск", str(stats.get("new_leads", 0))),
        ("С телефоном", str(sum(1 for l in leads if l.phones))),
        ("Объединено дублей (точек/филиалов)", str(stats.get("duplicates_removed", 0))),
        ("Пропущено уже известных брендов", str(stats.get("skipped_known", 0))),
        ("Проверено карточек", str(stats.get("cards_checked", 0))),
        ("Не удалось открыть карточек", str(stats.get("cards_failed", 0))),
        ("Запросов к 2ГИС", str(stats.get("queries", 0))),
        ("Найдено маркеров", str(stats.get("markers", 0))),
        ("Отфильтровано: нет телефона", str(stats.get("filtered_phone", 0))),
        ("Отфильтровано: больше 5 точек", str(stats.get("filtered_chain", 0))),
        ("Отфильтровано: старше периода", str(stats.get("filtered_old", 0))),
        ("Ссылок соцсетей проверено", str(stats.get("social_checked", 0))),
        ("Ссылок соцсетей подтверждено", str(stats.get("social_verified", 0))),
        ("Ссылок соцсетей отклонено", str(stats.get("social_rejected", 0))),
        ("С сайтов/профилей добавлено телефонов", str(stats.get("site_phones_added", 0))),
        ("С сайтов/профилей добавлено e-mail", str(stats.get("site_emails_added", 0))),
        ("С сайтов/профилей добавлено соцсетей", str(stats.get("site_socials_added", 0))),
        ("Из профилей добавлено сайтов", str(stats.get("site_websites_added", 0))),
        ("OpenStreetMap: запросов", str(stats.get("osm_queries", 0))),
        ("OpenStreetMap: организаций с контактами", str(stats.get("osm_elements", 0))),
        ("OpenStreetMap: новых компаний в базе", str(stats.get("osm_new", 0))),
        ("OpenStreetMap: объединено с существующими", str(stats.get("osm_merged", 0))),
        ("OpenStreetMap: ошибок запроса", str(stats.get("osm_failed", 0))),
        ("Время поиска, сек", str(round(result.duration_sec, 1))),
        ("Режим сбора",
         ("сортировка 2ГИС по новизне (без браузера)" if getattr(result, "new_period", None) else
          ("облегчённый (без браузера)" if result.fallback_used and not stats.get("browser_queries") else "полный (через браузер)"))),
        ("Только с телефоном", "да" if result.only_phone else "нет"),
        ("Только локальные (до 5 точек)", "да" if result.local_only else "нет"),
        ("Как объединяются дубли",
         "Одна компания — одна строка. Объединение по ID организации 2ГИС, телефону, сайту, названию бренда в одном городе; "
         "в разных городах одинаковый бренд объединяется, если это сеть (2+ точки) или совпадают контакты. "
         "Безликие названия («Кафе №1») между городами не объединяются."),
        ("Дата открытия",
         "Берётся из поля dates.created_at карточки 2ГИС — это дата появления/создания карточки в 2ГИС. "
         "Она обычно близка к реальному открытию, но может отличаться; у части старых карточек поле отсутствует. "
         "В режиме «Новые открытия» такие карточки не включаются."),
        ("Как проверяются соцсети",
         "В файл попадают только подтверждённые ссылки. WhatsApp и Telegram-номер — по совпадению с телефоном компании; "
         "Telegram, ВКонтакте, YouTube, MAX и другие проверяемые страницы — по названию бренда или телефону на публичной странице; "
         "Instagram, Facebook, TikTok и остальные — только если ссылка есть на официальном сайте компании. "
         "Неподтверждённые ссылки удаляются из результата, их количество видно в статистике выше."),
        ("Контакты с сайтов и публичных профилей",
         "С сайта компании (если он указан в 2ГИС и не является агрегатором/формой записи) и из проверенных публичных профилей "
         "ВКонтакте, Telegram, YouTube, MAX, Одноклассников дополнительно собираются телефоны, e-mail, сайты и ссылки на соцсети. "
         "Они добавляются в общие колонки, а на листе «Источники контактов» указано, что именно и из какого источника взято. "
         "Это увеличивает полноту контактов; при сомнении откройте ссылку на источник."),
        ("Дополнительный источник OpenStreetMap",
         "Независимый от 2ГИС открытый справочник. Через бесплатный Overpass API запрашиваются организации с контактами "
         "по выбранным сферам и городу. Новые компании добавляются сверх лимита 2ГИС, источник указывается как OpenStreetMap "
         "со ссылкой на профиль. При недоступности Overpass поиск продолжается без него. Для фильтра «Новые открытия» "
         "OpenStreetMap не используется."),
        ("Сортировка в фильтре «Новые»", "Самые свежие даты — сверху; внутри одного периода используется обычный порядок по приоритету сфер."),
        ("Что проверить перед звонком",
         "Откройте карточку по ссылке: телефон, график и статус заведения могли измениться. "
         "Колонка «Повод для звонка» — короткая зацепка, «Кому продавать» — аргументы и пример сообщения."),
        ("Персональные данные",
         "Используются только публичные контакты организаций. Соблюдайте законодательство РФ о рекламе и персональных данных; "
         "не отправляйте массовые сообщения без согласия адресата."),
    ]
    r = 2
    for key, value in info:
        ins.write_string(r, 0, key, left_fmt)
        ins.write_string(r, 1, value, right_fmt)
        lines = max(_estimate_lines(key, 34), _estimate_lines(value, 105))
        ins.set_row(r, max(20, min(90, lines * 14 + 5)))
        r += 1

    wb.close()


def export_results(result: SearchResult, folder: str | Path | None = None,
                   base_name: str | None = None, overwrite: bool = False) -> dict:
    """Сохраняет XLSX и CSV. Возвращает пути и количество строк."""
    if folder is None:
        from muzlead_utils import results_dir
        folder = results_dir()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = base_name or f"клиенты_для_музыки_{file_stamp()}"
    stem = re.sub(r'[<>:"/\\|?*]+', "_", str(stem)).strip(" .") or f"клиенты_для_музыки_{file_stamp()}"
    xlsx_path = (folder / f"{stem}.xlsx") if overwrite else _unique_path(folder, stem, ".xlsx")
    csv_path = xlsx_path.with_suffix(".csv")
    leads = sorted_leads(result.leads, by_newest=bool(getattr(result, "new_period", None)))
    write_xlsx(result, xlsx_path)
    write_csv(leads, csv_path)
    sources_csv_path = xlsx_path.with_name(f"{xlsx_path.stem}_источники.csv")
    write_sources_csv(leads, sources_csv_path)
    return {
        "xlsx": str(xlsx_path), "csv": str(csv_path), "sources_csv": str(sources_csv_path),
        "count": len(leads), "folder": str(folder),
    }
