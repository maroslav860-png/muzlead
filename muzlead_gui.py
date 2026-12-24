# -*- coding: utf-8 -*-
"""Графический интерфейс MuzLead (Tkinter)."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from muzlead_data import (
    APP_NAME, APP_TITLE, DEFAULT_LIMIT, DEFAULT_SECTORS, SECTORS, SECTOR_BY_KEY,
)
from muzlead_engine import SearchEngine, SearchResult
from muzlead_export import export_results
from muzlead_storage import LeadStore
from muzlead_utils import (
    app_data_dir, load_cities, resource_path, results_dir,
)


# ---------------------------------------------------------------- палитра
BG = "#F3EFE6"
PANEL = "#FFFFFF"
PANEL_ALT = "#FBF8F2"
INK = "#172A3A"
MUTED = "#6C7480"
LINE = "#E2DBCF"
NAVY = "#132A3E"
NAVY_SOFT = "#24445F"
GOLD = "#E8B04A"
GREEN = "#1E6B4F"
GREEN_HOVER = "#175740"
RED = "#B23A48"
RED_HOVER = "#932D3A"
BLUE_LINK = "#1A5FB4"


def _fmt_int(value) -> str:
    try:
        return f"{int(value):,}".replace(",", " ")
    except Exception:
        return str(value or "")


class MuzLeadApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.log = logging.getLogger("muzlead.ui")
        self.cities = load_cities()
        self.city_by_label = {c["label"]: c for c in self.cities}
        self.city_by_alias = {c["alias"]: c for c in self.cities}
        self.city_labels = [c["label"] for c in self.cities]
        self.selected_cities: dict[str, dict] = {}
        self.city_var = tk.StringVar()
        self.sector_vars: dict[str, tk.BooleanVar] = {}
        self.limit_var = tk.StringVar(value=str(DEFAULT_LIMIT))
        self.only_phone_var = tk.BooleanVar(value=True)
        self.local_only_var = tk.BooleanVar(value=False)
        self.osm_var = tk.BooleanVar(value=False)
        self.deep_var = tk.BooleanVar(value=False)
        self.new_6m_var = tk.BooleanVar(value=False)
        self.new_1y_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Готово к запуску")
        self.progress_var = tk.DoubleVar(value=0.0)
        self.stat_vars = {
            "unique": tk.StringVar(value="0"),
            "with_phone": tk.StringVar(value="0"),
            "cards_checked": tk.StringVar(value="0"),
            "duplicates": tk.StringVar(value="0"),
        }
        self.export_hint_var = tk.StringVar(value="")
        self.q: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.leads_by_uid: dict[int, dict] = {}
        self.lead_order: list[int] = []
        self.current_result: SearchResult | None = None
        self.last_export: dict | None = None
        self._searching = False
        self._closing = False
        try:
            self.store = LeadStore()
        except Exception:
            self.store = None
            self.log.exception("Не удалось открыть накопленную базу")

        self.root.title(APP_TITLE)
        self.root.geometry("1320x860")
        self.root.minsize(1120, 760)
        self.root.configure(bg=BG)
        self._set_icon()
        self._init_style()
        self._load_settings()
        self._build_ui()
        self._refresh_selected_cities()
        self._update_action_buttons()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

    # ------------------------------------------------------------- настройки
    def _settings_path(self) -> Path:
        return app_data_dir() / "settings.json"

    def _load_settings(self) -> None:
        data = {}
        try:
            p = self._settings_path()
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        aliases = data.get("cities")
        if not isinstance(aliases, list):
            aliases = ["moscow"]
        if not aliases:
            aliases = ["moscow"]
        for alias in aliases:
            city = self.city_by_alias.get(alias)
            if city:
                self.selected_cities[alias] = city
        if not self.selected_cities:
            city = self.city_by_alias.get("moscow") or self.cities[0]
            self.selected_cities[city["alias"]] = city
        sectors = data.get("sectors")
        if not isinstance(sectors, list):
            sectors = list(DEFAULT_SECTORS)
        valid = [s["key"] for s in SECTORS]
        chosen = [k for k in sectors if k in valid]
        if not chosen:
            chosen = list(DEFAULT_SECTORS)
        for s in SECTORS:
            self.sector_vars[s["key"]] = tk.BooleanVar(value=(s["key"] in chosen))
        try:
            limit = int(data.get("limit", DEFAULT_LIMIT))
        except Exception:
            limit = DEFAULT_LIMIT
        self.limit_var.set(str(max(1, min(3000, limit))))
        self.only_phone_var.set(bool(data.get("only_phone", True)))
        self.local_only_var.set(bool(data.get("local_only", False)))
        self.osm_var.set(bool(data.get("osm", False)))
        self.deep_var.set(bool(data.get("deep", False)))
        n6 = bool(data.get("new_6m", False))
        ny = bool(data.get("new_1y", False)) and not n6
        self.new_6m_var.set(n6)
        self.new_1y_var.set(ny)

    def _save_settings(self) -> None:
        data = {
            "cities": list(self.selected_cities.keys()),
            "sectors": [s["key"] for s in SECTORS if self.sector_vars.get(s["key"]) and self.sector_vars[s["key"]].get()],
            "limit": self._limit_value() or DEFAULT_LIMIT,
            "only_phone": bool(self.only_phone_var.get()),
            "local_only": bool(self.local_only_var.get()),
            "osm": bool(self.osm_var.get()),
            "deep": bool(self.deep_var.get()),
            "new_6m": bool(self.new_6m_var.get()),
            "new_1y": bool(self.new_1y_var.get()),
        }
        try:
            self._settings_path().write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            self.log.exception("Не удалось сохранить настройки")

    def _limit_value(self) -> int | None:
        try:
            value = int(str(self.limit_var.get()).strip())
        except Exception:
            return None
        if value < 1 or value > 3000:
            return None
        return value

    # ------------------------------------------------------------- оформление
    def _set_icon(self) -> None:
        try:
            icon = resource_path("assets", "app.ico")
            if not icon.exists():
                icon = Path(__file__).resolve().parent / "assets" / "app.ico"
            if icon.exists():
                self.root.iconbitmap(str(icon))
        except Exception:
            pass

    def _init_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TCombobox",
                        fieldbackground="#FFFDF8", background="#FFFDF8",
                        foreground=INK, bordercolor=LINE, lightcolor=LINE, darkcolor=LINE,
                        arrowcolor=INK, padding=6, relief="flat")
        style.map("TCombobox", fieldbackground=[("readonly", "#FFFDF8")],
                  foreground=[("readonly", INK)], bordercolor=[("focus", GREEN)])
        style.configure("Treeview",
                        background=PANEL, fieldbackground=PANEL, foreground=INK,
                        rowheight=28, font=("Segoe UI", 10), borderwidth=0, relief="flat")
        style.configure("Treeview.Heading",
                        background=NAVY_SOFT, foreground="#FFFFFF",
                        font=("Segoe UI", 9, "bold"), relief="flat", padding=(4, 7))
        style.map("Treeview.Heading", background=[("active", NAVY)])
        style.map("Treeview", background=[("selected", "#DCEBE3")], foreground=[("selected", INK)])
        style.configure("TProgressbar", troughcolor="#E8E1D4", background=GREEN,
                        bordercolor="#E8E1D4", lightcolor=GREEN, darkcolor=GREEN, thickness=9)
        style.configure("Vertical.TScrollbar", background="#D8D1C4", troughcolor=PANEL_ALT,
                        bordercolor=PANEL_ALT, arrowcolor=INK, relief="flat")
        style.configure("Horizontal.TScrollbar", background="#D8D1C4", troughcolor=PANEL_ALT,
                        bordercolor=PANEL_ALT, arrowcolor=INK, relief="flat")
        style.configure("TSpinbox", fieldbackground="#FFFDF8", background="#E8E1D4",
                        foreground=INK, arrowcolor=INK, bordercolor=LINE, padding=4)

    def _button(self, parent, text, command, kind="primary", width=None, height=1, font_size=10):
        palette = {
            "primary": (GREEN, "#FFFFFF", GREEN_HOVER, "#DCEBE3"),
            "danger": (RED, "#FFFFFF", RED_HOVER, "#F3DDE0"),
            "secondary": ("#EFE9DD", INK, "#E5DDCF", "#E5DDCF"),
            "link": (PANEL, BLUE_LINK, PANEL_ALT, PANEL_ALT),
        }
        bg, fg, hover, disabled_bg = palette.get(kind, palette["primary"])
        btn = tk.Button(
            parent, text=text, command=command, font=("Segoe UI", font_size, "bold"),
            bg=bg, fg=fg, activebackground=hover, activeforeground=fg,
            disabledforeground="#9AA3AD", relief="flat", bd=0, highlightthickness=0,
            padx=12, pady=7, cursor="hand2", height=height, width=width,
        )
        btn._normal_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hover  # type: ignore[attr-defined]
        btn._disabled_bg = disabled_bg  # type: ignore[attr-defined]

        def on_enter(_event):
            if str(btn.cget("state")) != "disabled":
                btn.configure(bg=hover)

        def on_leave(_event):
            if str(btn.cget("state")) != "disabled":
                btn.configure(bg=bg)

        btn.bind("<Enter>", on_enter)
        btn.bind("<Leave>", on_leave)
        return btn

    def _set_button_enabled(self, btn: tk.Button, enabled: bool) -> None:
        if enabled:
            btn.configure(state="normal", bg=getattr(btn, "_normal_bg", GREEN), cursor="hand2")
        else:
            btn.configure(state="disabled", bg=getattr(btn, "_disabled_bg", "#DCEBE3"), cursor="arrow")

    # ------------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        self._build_header()
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(12, 12))

        left = tk.Frame(body, bg=PANEL, highlightbackground=LINE, highlightthickness=1, width=395)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self._build_left(left)

        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(14, 0))
        self._build_right(right)

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=NAVY, height=88)
        header.pack(fill="x")
        header.pack_propagate(False)
        logo = tk.Canvas(header, width=56, height=56, bg=NAVY, highlightthickness=0)
        logo.pack(side="left", padx=(22, 12), pady=16)
        logo.create_oval(2, 2, 54, 54, fill=GOLD, outline=GOLD)
        logo.create_text(28, 28, text="♫", font=("Segoe UI Symbol", 28, "bold"), fill=NAVY)
        titles = tk.Frame(header, bg=NAVY)
        titles.pack(side="left", pady=14)
        tk.Label(titles, text="MuzLead", font=("Segoe UI", 21, "bold"), fg="#FFFFFF", bg=NAVY).pack(anchor="w")
        tk.Label(
            titles,
            text="поиск клиентов для музыкального сопровождения бизнеса · 2ГИС · только Россия",
            font=("Segoe UI", 10), fg="#C9D6E2", bg=NAVY,
        ).pack(anchor="w", pady=(1, 0))
        badge = tk.Frame(header, bg=NAVY_SOFT, highlightbackground=GOLD, highlightthickness=1)
        badge.pack(side="right", padx=22, pady=24)
        tk.Label(
            badge, text="ОДНА КОМПАНИЯ — ОДНА СТРОКА",
            font=("Segoe UI", 8, "bold"), fg=GOLD, bg=NAVY_SOFT,
        ).pack(padx=10, pady=5)

    def _section_label(self, parent, text, hint=""):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=(0, 5))
        tk.Label(row, text=text, font=("Segoe UI", 11, "bold"), fg=INK, bg=PANEL).pack(side="left")
        if hint:
            tk.Label(row, text=hint, font=("Segoe UI", 8), fg=MUTED, bg=PANEL).pack(side="right", pady=(4, 0))
        return row

    def _build_left(self, left: tk.Frame) -> None:
        inner = tk.Frame(left, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=16, pady=13)

        # 1. Города
        self._section_label(inner, "1. География", "только Россия")
        row = tk.Frame(inner, bg=PANEL)
        row.pack(fill="x")
        self.city_combo = ttk.Combobox(
            row, textvariable=self.city_var, values=self.city_labels,
            font=("Segoe UI", 10), height=28, state="normal",
        )
        self.city_combo.pack(side="left", fill="x", expand=True)
        self.city_combo.bind("<<ComboboxSelected>>", self._on_city_selected)
        self.city_combo.bind("<Return>", self._on_city_enter)
        add_btn = self._button(row, "Добавить", self._add_city_from_entry, kind="secondary", width=9, font_size=9)
        add_btn.pack(side="left", padx=(6, 0))
        tk.Label(
            inner, text="Введите название или выберите из списка. Можно несколько городов.",
            font=("Segoe UI", 8), fg=MUTED, bg=PANEL,
        ).pack(anchor="w", pady=(3, 6))

        sel_row = tk.Frame(inner, bg=PANEL)
        sel_row.pack(fill="x")
        list_wrap = tk.Frame(sel_row, bg="#FBF8F2", highlightbackground=LINE, highlightthickness=1)
        list_wrap.pack(side="left", fill="both", expand=True)
        self.city_list = tk.Listbox(
            list_wrap, height=3, font=("Segoe UI", 10), bg=PANEL_ALT, fg=INK,
            selectbackground="#DCEBE3", selectforeground=INK, relief="flat", bd=0,
            activestyle="none", exportselection=False, highlightthickness=0,
        )
        self.city_list.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=3)
        city_scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=self.city_list.yview)
        city_scroll.pack(side="right", fill="y")
        self.city_list.configure(yscrollcommand=city_scroll.set)
        btn_col = tk.Frame(sel_row, bg=PANEL)
        btn_col.pack(side="left", padx=(6, 0))
        remove_btn = self._button(btn_col, "Убрать", self._remove_selected_city, kind="secondary", width=8, font_size=8)
        remove_btn.pack(fill="x")
        clear_btn = self._button(btn_col, "Очистить", self._clear_cities, kind="secondary", width=8, font_size=8)
        clear_btn.pack(fill="x", pady=(4, 0))

        # 2. Сферы
        tk.Frame(inner, bg=PANEL, height=9).pack()
        self._section_label(inner, "2. Кому предлагать музыку", "★ — высокий спрос · ↓ листайте")
        sector_holder = tk.Frame(inner, bg=PANEL)
        sector_holder.pack(fill="x")
        sector_canvas = tk.Canvas(sector_holder, bg=PANEL, highlightthickness=0, height=178)
        sector_scroll = ttk.Scrollbar(sector_holder, orient="vertical", command=sector_canvas.yview)
        sector_canvas.configure(yscrollcommand=sector_scroll.set)
        sector_canvas.pack(side="left", fill="both", expand=True)
        sector_scroll.pack(side="right", fill="y")
        sector_inner = tk.Frame(sector_canvas, bg=PANEL)
        window_id = sector_canvas.create_window((0, 0), window=sector_inner, anchor="nw")

        def _sync_scroll(_event=None):
            sector_canvas.configure(scrollregion=sector_canvas.bbox("all"))

        def _sync_width(event):
            sector_canvas.itemconfigure(window_id, width=event.width)

        sector_inner.bind("<Configure>", _sync_scroll)
        sector_canvas.bind("<Configure>", _sync_width)

        def _on_wheel(event):
            try:
                if event.num == 4:
                    sector_canvas.yview_scroll(-1, "units")
                elif event.num == 5:
                    sector_canvas.yview_scroll(1, "units")
                else:
                    sector_canvas.yview_scroll(int(-event.delta / 120), "units")
            except Exception:
                pass

        for widget in (sector_canvas, sector_inner):
            widget.bind("<MouseWheel>", _on_wheel)
            widget.bind("<Button-4>", _on_wheel)
            widget.bind("<Button-5>", _on_wheel)

        for sector in SECTORS:
            prefix = "★  " if sector["star"] else "     "
            cb = tk.Checkbutton(
                sector_inner, text=prefix + sector["title"],
                variable=self.sector_vars[sector["key"]],
                font=("Segoe UI", 10), fg=INK, bg=PANEL, activebackground=PANEL,
                activeforeground=INK, selectcolor="#FFFFFF", highlightthickness=0,
                bd=0, anchor="w", justify="left", padx=0, pady=2, cursor="hand2",
                wraplength=320,
            )
            cb.pack(fill="x", anchor="w")
            cb.bind("<MouseWheel>", _on_wheel)
            cb.bind("<Button-4>", _on_wheel)
            cb.bind("<Button-5>", _on_wheel)

        # 3. Лимит и фильтры
        tk.Frame(inner, bg=PANEL, height=6).pack()
        limit_head = tk.Frame(inner, bg=PANEL)
        limit_head.pack(fill="x", pady=(0, 5))
        tk.Label(limit_head, text="3. Лимит и фильтры", font=("Segoe UI", 11, "bold"), fg=INK, bg=PANEL).pack(side="left")
        huge_btn = self._button(limit_head, "Огромная база", self._apply_huge_preset, kind="link", font_size=8)
        huge_btn.pack(side="right", pady=(1, 0))
        max_btn = self._button(limit_head, "Максимум", self._apply_max_preset, kind="link", font_size=8)
        max_btn.pack(side="right", padx=(0, 2), pady=(1, 0))
        limit_row = tk.Frame(inner, bg=PANEL)
        limit_row.pack(fill="x", pady=(0, 3))
        tk.Label(limit_row, text="Компаний на каждый город", font=("Segoe UI", 9), fg=INK, bg=PANEL).pack(side="left")
        self.limit_spin = tk.Spinbox(
            limit_row, from_=1, to=3000, textvariable=self.limit_var, width=6,
            font=("Segoe UI", 10, "bold"), justify="center", bg="#FBF8F2", fg=INK,
            relief="flat", highlightthickness=1, highlightbackground=LINE, highlightcolor=GREEN,
            buttonbackground="#E8E1D4", command=self._clamp_limit_spin,
        )
        self.limit_spin.pack(side="right")
        self.limit_spin.bind("<FocusOut>", lambda _e: self._clamp_limit_spin())
        cb_phone = tk.Checkbutton(
            inner, text="Только с телефоном", variable=self.only_phone_var,
            font=("Segoe UI", 9), fg=INK, bg=PANEL, activebackground=PANEL,
            selectcolor="#FFFFFF", highlightthickness=0, bd=0, anchor="w",
            padx=0, pady=1, cursor="hand2",
        )
        cb_phone.pack(anchor="w")
        cb_local = tk.Checkbutton(
            inner, text="Только локальные: не больше 5 точек", variable=self.local_only_var,
            font=("Segoe UI", 9), fg=INK, bg=PANEL, activebackground=PANEL,
            selectcolor="#FFFFFF", highlightthickness=0, bd=0, anchor="w",
            padx=0, pady=1, cursor="hand2",
        )
        cb_local.pack(anchor="w")
        cb_osm = tk.Checkbutton(
            inner, text="Добавлять OpenStreetMap (доп. источник)", variable=self.osm_var,
            font=("Segoe UI", 9), fg=INK, bg=PANEL, activebackground=PANEL,
            selectcolor="#FFFFFF", highlightthickness=0, bd=0, anchor="w",
            padx=0, pady=1, cursor="hand2",
        )
        cb_osm.pack(anchor="w")
        cb_deep = tk.Checkbutton(
            inner, text="Глубокий обход 2ГИС (браузер, медленнее)", variable=self.deep_var,
            font=("Segoe UI", 9), fg=INK, bg=PANEL, activebackground=PANEL,
            selectcolor="#FFFFFF", highlightthickness=0, bd=0, anchor="w",
            padx=0, pady=1, cursor="hand2",
        )
        cb_deep.pack(anchor="w")

        new_row = tk.Frame(inner, bg=PANEL)
        new_row.pack(fill="x", pady=(2, 0))
        tk.Label(new_row, text="Новые открытия:", font=("Segoe UI", 9, "bold"), fg=INK, bg=PANEL).pack(side="left")
        cb_new6 = tk.Checkbutton(
            new_row, text="за 6 мес.", variable=self.new_6m_var, command=self._on_new_6m,
            font=("Segoe UI", 9), fg=INK, bg=PANEL, activebackground=PANEL,
            selectcolor="#FFFFFF", highlightthickness=0, bd=0, anchor="w",
            padx=0, pady=1, cursor="hand2",
        )
        cb_new6.pack(side="left", padx=(6, 0))
        cb_new1y = tk.Checkbutton(
            new_row, text="за год", variable=self.new_1y_var, command=self._on_new_1y,
            font=("Segoe UI", 9), fg=INK, bg=PANEL, activebackground=PANEL,
            selectcolor="#FFFFFF", highlightthickness=0, bd=0, anchor="w",
            padx=0, pady=1, cursor="hand2",
        )
        cb_new1y.pack(side="left", padx=(4, 0))

        # Кнопки
        tk.Frame(inner, bg=PANEL, height=6).pack()
        btn_row = tk.Frame(inner, bg=PANEL)
        btn_row.pack(fill="x")
        self.start_btn = self._button(btn_row, "Начать поиск", self._start_search, kind="primary", height=1, font_size=11)
        self.start_btn.pack(side="left", fill="x", expand=True)
        self.stop_btn = self._button(btn_row, "Остановить", self._stop_search, kind="danger", width=10, font_size=9)
        self.stop_btn.pack(side="left", padx=(6, 0))
        self._set_button_enabled(self.stop_btn, False)
        tk.Label(
            inner,
            text="Источники: 2ГИС и OpenStreetMap · только Россия · без повторов. «Новые открытия» — по дате карточки в 2ГИС.",
            font=("Segoe UI", 8), fg=MUTED, bg=PANEL, wraplength=345, justify="left",
        ).pack(anchor="w", pady=(6, 0))

    def _build_right(self, right: tk.Frame) -> None:
        # Статус и показатели
        stats_card = tk.Frame(right, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        stats_card.pack(fill="x")
        top = tk.Frame(stats_card, bg=PANEL)
        top.pack(fill="x", padx=16, pady=(12, 6))
        self.status_label = tk.Label(
            top, textvariable=self.status_var, font=("Segoe UI", 12, "bold"),
            fg=INK, bg=PANEL, anchor="w", justify="left",
        )
        self.status_label.pack(side="left", fill="x", expand=True)
        self.progress = ttk.Progressbar(
            stats_card, variable=self.progress_var, maximum=100.0, mode="determinate",
        )
        self.progress.pack(fill="x", padx=16, pady=(0, 10))
        chips = tk.Frame(stats_card, bg=PANEL)
        chips.pack(fill="x", padx=16, pady=(0, 12))
        specs = [
            ("unique", "Уникальных компаний"),
            ("with_phone", "С телефоном"),
            ("cards_checked", "Проверено карточек"),
            ("duplicates", "Объединено дублей"),
        ]
        for i, (key, caption) in enumerate(specs):
            chip = tk.Frame(chips, bg=PANEL_ALT, highlightbackground=LINE, highlightthickness=1)
            chip.pack(side="left", fill="x", expand=True, padx=(0 if i == 0 else 8, 0))
            tk.Label(chip, textvariable=self.stat_vars[key], font=("Segoe UI", 16, "bold"),
                     fg=GREEN if key == "unique" else INK, bg=PANEL_ALT).pack(anchor="w", padx=10, pady=(6, 0))
            tk.Label(chip, text=caption, font=("Segoe UI", 8), fg=MUTED, bg=PANEL_ALT).pack(anchor="w", padx=10, pady=(0, 6))

        # Таблица результатов
        results_card = tk.Frame(right, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        results_card.pack(fill="both", expand=True, pady=(10, 0))
        head = tk.Frame(results_card, bg=PANEL)
        head.pack(fill="x", padx=14, pady=(10, 6))
        tk.Label(head, text="Компании-клиенты", font=("Segoe UI", 11, "bold"), fg=INK, bg=PANEL).pack(side="left")
        tk.Label(head, text="двойной клик — открыть карточку в 2ГИС", font=("Segoe UI", 8), fg=MUTED, bg=PANEL).pack(side="right")
        tree_wrap = tk.Frame(results_card, bg=PANEL)
        tree_wrap.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        columns = ("num", "brand", "sector", "city", "opened", "phone", "site", "points")
        self.tree = ttk.Treeview(tree_wrap, columns=columns, show="headings", selectmode="browse")
        headings = [
            ("num", "№", 42, "center"),
            ("brand", "Компания", 235, "w"),
            ("sector", "Сфера", 150, "w"),
            ("city", "Город", 115, "w"),
            ("opened", "Открыта", 85, "center"),
            ("phone", "Телефон", 145, "w"),
            ("site", "Сайт", 155, "w"),
            ("points", "Точек", 55, "center"),
        ]
        for col, title, width, anchor in headings:
            self.tree.heading(col, text=title, anchor=anchor)
            self.tree.column(col, width=width, minwidth=40, anchor=anchor, stretch=(col in ("brand", "site")))
        self.tree.tag_configure("even", background="#FFFFFF")
        self.tree.tag_configure("odd", background="#FBF8F2")
        tree_scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        tree_xscroll = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=tree_scroll.set, xscrollcommand=tree_xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        tree_xscroll.grid(row=1, column=0, sticky="ew")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        # Журнал
        log_card = tk.Frame(right, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        log_card.pack(fill="x", pady=(10, 0))
        log_inner = tk.Frame(log_card, bg=PANEL)
        log_inner.pack(fill="x", padx=12, pady=8)
        tk.Label(log_inner, text="Ход поиска", font=("Segoe UI", 9, "bold"), fg=INK, bg=PANEL).pack(anchor="w", pady=(0, 3))
        log_text_wrap = tk.Frame(log_inner, bg=PANEL)
        log_text_wrap.pack(fill="x")
        self.log_text = tk.Text(
            log_text_wrap, height=4, font=("Consolas", 9), bg=PANEL_ALT, fg="#3E4A56",
            relief="flat", bd=0, wrap="word", state="disabled", padx=8, pady=5,
            highlightthickness=1, highlightbackground=LINE,
        )
        self.log_text.pack(side="left", fill="x", expand=True)
        log_scroll = ttk.Scrollbar(log_text_wrap, orient="vertical", command=self.log_text.yview)
        log_scroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        # Нижние кнопки
        actions = tk.Frame(right, bg=BG)
        actions.pack(fill="x", pady=(8, 0))
        self.open_excel_btn = self._button(actions, "Открыть Excel", self._open_last_xlsx, kind="primary", font_size=10)
        self.open_excel_btn.pack(side="left")
        self.open_folder_btn = self._button(actions, "Открыть папку", self._open_last_folder, kind="secondary", font_size=9)
        self.open_folder_btn.pack(side="left", padx=(6, 0))
        self.save_as_btn = self._button(actions, "Сохранить как…", self._save_as, kind="secondary", font_size=9)
        self.save_as_btn.pack(side="left", padx=(6, 0))
        self.clear_db_btn = self._button(actions, "Очистить базу", self._clear_database, kind="secondary", font_size=9)
        self.clear_db_btn.pack(side="left", padx=(6, 0))
        tk.Label(actions, textvariable=self.export_hint_var, font=("Segoe UI", 8), fg=MUTED, bg=BG).pack(side="right")

    # ------------------------------------------------------------- города
    def _find_city(self, text: str) -> dict | None:
        text = text.strip()
        if not text:
            return None
        if text in self.city_by_label:
            return self.city_by_label[text]
        low = text.lower()
        exact = [c for c in self.cities if c["name"].lower() == low]
        if len(exact) == 1:
            return exact[0]
        starts = [c for c in self.cities if c["label"].lower().startswith(low)]
        if len(starts) == 1:
            return starts[0]
        return None

    def _on_city_selected(self, _event=None):
        text = self.city_var.get()
        city = self._find_city(text)
        if city:
            self._add_city(city)
        self.city_var.set("")

    def _on_city_enter(self, _event=None):
        self._add_city_from_entry()
        return "break"

    def _add_city_from_entry(self):
        text = self.city_var.get().strip()
        if not text:
            return
        city = self._find_city(text)
        if not city:
            low = text.lower()
            matches = [c for c in self.cities if low in c["label"].lower()]
            if len(matches) == 1:
                city = matches[0]
            elif len(matches) > 1:
                self._append_log(f"Уточните город: «{text}» — найдено несколько вариантов. Выберите из списка.")
                self.city_combo.focus_set()
                return
            else:
                messagebox.showinfo(
                    "Город не найден",
                    "В справочнике 2ГИС нет такого города.\nПроверьте написание или выберите город из списка.",
                    parent=self.root,
                )
                return
        self._add_city(city)
        self.city_var.set("")

    def _add_city(self, city: dict) -> None:
        if city["alias"] in self.selected_cities:
            self._append_log(f"Город «{city['label']}» уже выбран.")
            return
        self.selected_cities[city["alias"]] = city
        self._refresh_selected_cities()

    def _refresh_selected_cities(self) -> None:
        self.city_list.delete(0, "end")
        for city in self.selected_cities.values():
            self.city_list.insert("end", city["label"])
        self.export_hint_var.set("")

    def _remove_selected_city(self) -> None:
        selection = list(self.city_list.curselection())
        if not selection:
            return
        keys = list(self.selected_cities.keys())
        for idx in reversed(selection):
            if 0 <= idx < len(keys):
                self.selected_cities.pop(keys[idx], None)
        self._refresh_selected_cities()

    def _clear_cities(self) -> None:
        self.selected_cities.clear()
        self._refresh_selected_cities()

    def _clamp_limit_spin(self) -> None:
        try:
            value = int(str(self.limit_var.get()).strip())
        except Exception:
            value = DEFAULT_LIMIT
        self.limit_var.set(str(max(1, min(3000, value))))

    def _apply_max_preset(self) -> None:
        for sector in SECTORS:
            self.sector_vars[sector["key"]].set(True)
        self.limit_var.set("1000")
        self.osm_var.set(True)
        self.deep_var.set(True)
        self._append_log(
            "Максимальный режим: выбраны все 15 сфер, лимит 1000 компаний на город. "
            "Поиск может занять продолжительное время."
        )

    def _apply_huge_preset(self) -> None:
        if self._searching:
            return
        top = [c for c in self.cities if c.get("major")][:20] or self.cities[:20]
        count = len(top)
        if not messagebox.askyesno(
            "Огромная база",
            f"Будет выбрано {count} крупнейших городов, все 15 сфер и лимит 3000 компаний на город.\n\n"
            "Это очень большой объём: поиск может идти часами и даже днями. "
            "База накапливается в локальном файле, поэтому поиск можно остановить и продолжить позже — "
            "уже найденные компании сохранятся.\n\nВключить огромный режим?",
            parent=self.root,
        ):
            return
        for sector in SECTORS:
            self.sector_vars[sector["key"]].set(True)
        self.limit_var.set("3000")
        self.new_6m_var.set(False)
        self.new_1y_var.set(False)
        self.local_only_var.set(False)
        self.osm_var.set(True)
        self.deep_var.set(True)
        self.selected_cities.clear()
        for city in top:
            self.selected_cities[city["alias"]] = city
        self._refresh_selected_cities()
        self._append_log(
            f"Огромный режим: {count} крупнейших городов, все 15 сфер, лимит 3000 компаний на город. "
            "База накапливается: можно остановить поиск и продолжить позже."
        )

    def _on_new_6m(self) -> None:
        if self.new_6m_var.get():
            self.new_1y_var.set(False)

    def _on_new_1y(self) -> None:
        if self.new_1y_var.get():
            self.new_6m_var.set(False)

    # ------------------------------------------------------------- запуск
    def _start_search(self) -> None:
        if self._searching:
            return
        if not self.selected_cities:
            messagebox.showwarning("Не выбран город", "Добавьте хотя бы один город из списка.", parent=self.root)
            return
        sector_keys = [s["key"] for s in SECTORS if self.sector_vars[s["key"]].get()]
        if not sector_keys:
            messagebox.showwarning("Не выбраны сферы", "Отметьте хотя бы одну сферу поиска.", parent=self.root)
            return
        limit = self._limit_value()
        if limit is None:
            messagebox.showwarning("Неверный лимит", "Укажите целое число компаний от 1 до 3000.", parent=self.root)
            self.limit_spin.focus_set()
            return
        self.limit_var.set(str(limit))
        self._save_settings()
        # очистка
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.leads_by_uid.clear()
        self.lead_order.clear()
        self.current_result = None
        self.last_export = None
        self._update_action_buttons()
        for var in self.stat_vars.values():
            var.set("0")
        self.progress_var.set(0.0)
        self.export_hint_var.set("")
        self._clear_log()
        self.status_var.set("Запускаю поиск…")
        self.stop_event = threading.Event()
        self._searching = True
        self._set_button_enabled(self.start_btn, False)
        self._set_button_enabled(self.stop_btn, True)
        self.start_btn.configure(text="Идёт поиск…")
        cities = list(self.selected_cities.values())
        only_phone = bool(self.only_phone_var.get())
        local_only = bool(self.local_only_var.get())
        osm_enabled = bool(self.osm_var.get())
        deep_enabled = bool(self.deep_var.get())
        new_period = None
        if self.new_6m_var.get():
            new_period = "6m"
        elif self.new_1y_var.get():
            new_period = "1y"
        period_text = ""
        if new_period == "6m":
            period_text = "; фильтр: новые за 6 месяцев"
        elif new_period == "1y":
            period_text = "; фильтр: новые за год"
        self._append_log(
            f"Старт: городов — {len(cities)} ({', '.join(c['label'] for c in cities)}); "
            f"сфер — {len(sector_keys)}; лимит на город — {limit}{period_text}."
        )
        self.worker = threading.Thread(
            target=self._worker_run,
            args=(cities, sector_keys, limit, only_phone, local_only, new_period, osm_enabled, deep_enabled),
            name="muzlead-search", daemon=True,
        )
        self.worker.start()

    def _worker_run(self, cities, sector_keys, limit, only_phone, local_only, new_period=None,
                    osm_enabled=False, deep_enabled=False) -> None:
        try:
            engine = SearchEngine(
                cities, sector_keys, limit=limit, only_phone=only_phone,
                local_only=local_only, new_period=new_period, store=self.store,
                osm_enabled=bool(osm_enabled), stop_event=self.stop_event,
                emit=lambda kind, payload: self.q.put((kind, payload)),
                prefer_browser=bool(deep_enabled),
            )
            result = engine.run()
            self.q.put(("done", {"result": result}))
        except Exception as exc:
            self.log.exception("Критическая ошибка в потоке поиска")
            self.q.put(("fatal", {"error": f"{type(exc).__name__}: {exc}"}))

    def _stop_search(self) -> None:
        if not self._searching:
            return
        self.stop_event.set()
        self._set_button_enabled(self.stop_btn, False)
        self.status_var.set("Останавливаю поиск…")
        self._append_log("Пользователь остановил поиск. Собираю уже найденное…")

    # ------------------------------------------------------------- очередь
    def _poll_queue(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(100):
                kind, payload = self.q.get_nowait()
                self._handle_event(kind, payload)
        except queue.Empty:
            pass
        except Exception:
            self.log.exception("Ошибка обработки события")
        try:
            self.root.after(100, self._poll_queue)
        except Exception:
            pass

    def _handle_event(self, kind: str, payload: dict) -> None:
        if kind == "status":
            text = payload.get("text") or ""
            self.status_var.set(text)
            progress = payload.get("progress")
            if progress is not None:
                try:
                    self.progress_var.set(max(0.0, min(100.0, float(progress))))
                except Exception:
                    pass
        elif kind == "log":
            self._append_log(payload.get("text", ""))
        elif kind == "lead_new":
            self._handle_lead(payload.get("lead") or {}, new=True)
            self._update_stats_from_event(payload.get("stats"))
        elif kind == "lead_update":
            self._handle_lead(payload.get("lead") or {}, new=False)
            self._update_stats_from_event(payload.get("stats"))
        elif kind == "base_loaded":
            self._handle_base_loaded(payload)
        elif kind == "done":
            self._on_done(payload.get("result"))
        elif kind == "fatal":
            self._on_fatal(payload.get("error") or "Неизвестная ошибка")

    def _update_stats_from_event(self, stats: dict | None) -> None:
        if not stats:
            return
        self.stat_vars["unique"].set(_fmt_int(stats.get("unique", 0)))
        self.stat_vars["with_phone"].set(_fmt_int(stats.get("with_phone", 0)))
        self.stat_vars["cards_checked"].set(_fmt_int(stats.get("cards_checked", 0)))
        self.stat_vars["duplicates"].set(_fmt_int(stats.get("duplicates", 0)))

    def _handle_base_loaded(self, payload: dict) -> None:
        leads = payload.get("leads") or []
        added = 0
        for lead in leads:
            try:
                uid = int(lead.get("uid") or 0)
            except Exception:
                continue
            if not uid:
                continue
            self.leads_by_uid[uid] = lead
            if uid not in self.lead_order:
                self.lead_order.append(uid)
            idx = len(self.lead_order)
            tags = ("odd" if idx % 2 == 0 else "even",)
            try:
                self.tree.insert("", "end", iid=str(uid), values=self._row_values(idx, lead), tags=tags)
                added += 1
            except Exception:
                pass
        self._update_stats_from_event(payload.get("stats"))

    def _handle_lead(self, lead: dict, new: bool) -> None:
        uid = int(lead.get("uid") or 0)
        if not uid:
            return
        self.leads_by_uid[uid] = lead
        if new:
            if uid not in self.lead_order:
                self.lead_order.append(uid)
            idx = len(self.lead_order)
            values = self._row_values(idx, lead)
            tags = ("odd" if idx % 2 == 0 else "even",)
            try:
                self.tree.insert("", "end", iid=str(uid), values=values, tags=tags)
                self.tree.see(str(uid))
            except Exception:
                pass
        else:
            if str(uid) in self.tree.get_children():
                try:
                    idx = self.lead_order.index(uid) + 1
                except ValueError:
                    idx = len(self.lead_order)
                values = self._row_values(idx, lead)
                try:
                    self.tree.item(str(uid), values=values)
                except Exception:
                    pass

    def _row_values(self, idx: int, lead: dict) -> tuple:
        return (
            idx, lead.get("brand", ""), lead.get("sector", ""), lead.get("city", ""),
            lead.get("opened", "—"), lead.get("phone", ""), lead.get("site", ""),
            lead.get("points", 1),
        )

    def _reorder_tree(self, by_newest: bool) -> None:
        """Переставляет строки таблицы: при фильтре новых — самые свежие сверху."""
        if not self.lead_order:
            return
        if by_newest:
            self.lead_order.sort(
                key=lambda u: (self.leads_by_uid.get(u, {}).get("opened_iso") or ""),
                reverse=True,
            )
        children = self.tree.get_children()
        for iid in children:
            self.tree.delete(iid)
        for idx, uid in enumerate(self.lead_order, 1):
            lead = self.leads_by_uid.get(uid)
            if not lead:
                continue
            tags = ("odd" if idx % 2 == 0 else "even",)
            try:
                self.tree.insert("", "end", iid=str(uid), values=self._row_values(idx, lead), tags=tags)
            except Exception:
                pass

    def _on_done(self, result: SearchResult | None) -> None:
        self._searching = False
        self.worker = None
        self.current_result = result
        self._set_button_enabled(self.start_btn, True)
        self._set_button_enabled(self.stop_btn, False)
        self.start_btn.configure(text="Начать поиск")
        if result is None:
            self._on_fatal("Поиск не вернул результат")
            return
        if result.new_period:
            self._reorder_tree(True)
        self._update_stats_from_event({
            "unique": len(result.leads),
            "with_phone": sum(1 for l in result.leads if l.phones),
            "cards_checked": result.stats.get("cards_checked", 0),
            "duplicates": result.stats.get("duplicates_removed", 0),
        })
        has_leads = bool(result.leads)
        if has_leads:
            self.progress_var.set(100.0)
        elif result.error and not result.stopped:
            self.progress_var.set(0.0)
        if result.error:
            self.status_var.set("Поиск завершился с ошибкой")
            self._append_log(f"Ошибка: {result.error}")
        elif result.stopped:
            self.status_var.set(f"Остановлено: {len(result.leads)} уникальных компаний")
            self._append_log(f"Поиск остановлен. Уникальных компаний: {len(result.leads)}.")
        else:
            self.status_var.set(f"Готово: {len(result.leads)} уникальных компаний")
            self._append_log(f"Поиск завершён. Уникальных компаний: {len(result.leads)}.")

        if has_leads:
            # Даём пользователю назвать файл; при отмене сохраняем автоматически.
            self._save_results_dialog(result)
        else:
            self.last_export = None
            self.export_hint_var.set("")
        self._update_action_buttons()

        if not has_leads and not result.error and not result.stopped:
            self._append_log(
                "Ничего не найдено. Попробуйте увеличить лимит, выбрать другие сферы, "
                "отключить фильтр «Только с телефоном» или «Новые открытия», проверить интернет."
            )
            messagebox.showinfo(
                "Ничего не найдено",
                "По выбранным городам и сферам не удалось собрать компании.\n\n"
                "Что можно сделать:\n"
                "• выбрать другую сферу или город;\n"
                "• увеличить лимит;\n"
                "• отключить фильтр «Новые открытия» или выбрать период «за год»;\n"
                "• отключить фильтр «Только с телефоном»;\n"
                "• проверить подключение к интернету и повторить поиск.",
                parent=self.root,
            )
            return
        if result.error and not has_leads:
            messagebox.showerror("Ошибка поиска", result.error, parent=self.root)
            return
        if has_leads:
            self._ask_open_file()

    def _suggest_filename(self, result: SearchResult) -> str:
        base = "клиенты_для_музыки"
        cities = [c.get("name", "") for c in self.selected_cities.values() if c.get("name")]
        if cities:
            base += "_" + "_".join(cities[:2])
            if len(cities) > 2:
                base += "_и_др"
        if getattr(result, "new_period", None) == "6m":
            base += "_новые_6мес"
        elif getattr(result, "new_period", None) == "1y":
            base += "_новые_год"
        base += "_" + datetime.now().strftime("%Y-%m-%d")
        base = re.sub(r'[<>:"/\\|?*]+', "_", base).strip(" .")
        return base or "клиенты_для_музыки"

    def _save_results_dialog(self, result: SearchResult) -> dict | None:
        """Диалог сохранения с возможностью назвать файл. При отмене — автосохранение."""
        default_name = self._suggest_filename(result)
        path = ""
        try:
            path = filedialog.asksaveasfilename(
                parent=self.root,
                title="Сохранить результаты в Excel",
                initialdir=str(results_dir()),
                initialfile=default_name + ".xlsx",
                defaultextension=".xlsx",
                filetypes=[("Excel", "*.xlsx")],
            )
        except Exception:
            self.log.exception("Не удалось открыть диалог сохранения")
            path = ""

        try:
            if path:
                target = Path(path)
                info = export_results(result, folder=str(target.parent), base_name=target.stem, overwrite=True)
                self._append_log(f"Сохранено: {info['xlsx']}")
            else:
                self._append_log("Диалог сохранения закрыт — сохраняю автоматически в папку результатов.")
                info = export_results(result)
            self.last_export = info
            self.export_hint_var.set(f"Сохранено: {info['xlsx']}")
            self._append_log(f"Excel: {info['xlsx']}")
            self._append_log(f"CSV: {info['csv']}")
            if info.get("sources_csv"):
                self._append_log(f"Источники (CSV): {info['sources_csv']}")
            return info
        except Exception as exc:
            self.log.exception("Ошибка экспорта")
            self._append_log(f"Не удалось сохранить Excel: {exc}")
            self.last_export = None
            messagebox.showerror(
                "Не удалось сохранить",
                f"{exc}\n\nЗакройте файл, если он открыт в Excel, и попробуйте кнопку «Сохранить как…».",
                parent=self.root,
            )
            return None

    def _ask_open_file(self) -> None:
        count = len(self.leads_by_uid)
        if self.last_export:
            msg = (
                f"Результаты готовы. Уникальных компаний: {count}.\n\n"
                f"Excel сохранён:\n{self.last_export['xlsx']}\n\n"
                "Открыть файл сейчас?"
            )
        else:
            msg = f"Поиск завершён. Уникальных компаний: {count}.\n\nОткрыть папку с результатами?"
        if messagebox.askyesno("Поиск завершён", msg, parent=self.root):
            if self.last_export:
                self._open_last_xlsx()
            else:
                self._open_last_folder()

    def _on_fatal(self, error: str) -> None:
        self._searching = False
        self.worker = None
        self._set_button_enabled(self.start_btn, True)
        self._set_button_enabled(self.stop_btn, False)
        self.start_btn.configure(text="Начать поиск")
        self.status_var.set("Ошибка поиска")
        self._append_log(f"Критическая ошибка: {error}")
        self._update_action_buttons()
        messagebox.showerror("Ошибка поиска", error, parent=self.root)

    # ------------------------------------------------------------- прочее
    def _append_log(self, text: str) -> None:
        if not text:
            return
        self.log.info(text)
        line = f"{datetime.now().strftime('%H:%M')}  {text}\n"
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line)
            # ограничиваем журнал 300 строками
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 300:
                self.log_text.delete("1.0", f"{line_count - 300}.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _clear_log(self) -> None:
        try:
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _update_action_buttons(self) -> None:
        enabled = bool(self.last_export)
        for btn in (self.open_excel_btn, self.open_folder_btn, self.save_as_btn):
            self._set_button_enabled(btn, enabled)

    def _on_tree_double_click(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        uid = int(selection[0])
        lead = self.leads_by_uid.get(uid)
        if not lead:
            return
        url = lead.get("url") or ""
        if url.startswith("https://2gis.ru/"):
            try:
                if os.name == "nt":
                    os.startfile(url)  # type: ignore[attr-defined]
                else:
                    webbrowser.open(url)
            except Exception:
                self._append_log(f"Не удалось открыть ссылку: {url}")

    def _open_last_xlsx(self) -> None:
        if not self.last_export:
            return
        path = self.last_export.get("xlsx")
        if not path or not os.path.isfile(path):
            messagebox.showwarning("Файл не найден", "Файл Excel не найден. Возможно, он был перемещён или удалён.", parent=self.root)
            return
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                webbrowser.open(Path(path).as_uri())
        except Exception as exc:
            messagebox.showwarning("Не удалось открыть файл", f"{exc}\n\nФайл: {path}", parent=self.root)

    def _open_last_folder(self) -> None:
        folder = None
        if self.last_export:
            folder = self.last_export.get("folder") or (self.last_export.get("xlsx") and str(Path(self.last_export["xlsx"]).parent))
        if not folder:
            folder = str(results_dir())
        try:
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            else:
                webbrowser.open(Path(folder).as_uri())
        except Exception as exc:
            messagebox.showwarning("Не удалось открыть папку", f"{exc}\n\nПапка: {folder}", parent=self.root)

    def _save_as(self) -> None:
        if not self.current_result or not self.current_result.leads:
            return
        initial = self._suggest_filename(self.current_result) + ".xlsx"
        if self.last_export:
            initial = Path(self.last_export["xlsx"]).name
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Сохранить результаты в Excel",
            initialdir=str(results_dir()), initialfile=initial,
            defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")],
        )
        if not path:
            return
        try:
            target = Path(path)
            info = export_results(
                self.current_result, folder=str(target.parent), base_name=target.stem, overwrite=True,
            )
            self.last_export = info
            self.export_hint_var.set(f"Сохранено: {info['xlsx']}")
            self._append_log(f"Сохранено: {info['xlsx']} (CSV: {info['csv']}; источники: {info.get('sources_csv', '')})")
            self._update_action_buttons()
            messagebox.showinfo(
                "Сохранено",
                f"Excel: {info['xlsx']}\nCSV: {info['csv']}\nИсточники CSV: {info.get('sources_csv', '')}",
                parent=self.root,
            )
        except Exception as exc:
            self.log.exception("Ошибка сохранения")
            messagebox.showerror("Не удалось сохранить", str(exc), parent=self.root)

    def _clear_database(self) -> None:
        if self._searching:
            messagebox.showinfo("Идёт поиск", "Сначала остановите поиск, затем очистите базу.", parent=self.root)
            return
        if self.store is None:
            messagebox.showwarning("База недоступна", "Не удалось открыть локальную базу.", parent=self.root)
            return
        try:
            count = self.store.count()
        except Exception:
            count = 0
        if not messagebox.askyesno(
            "Очистить базу",
            f"Удалить всю накопленную базу ({count} компаний)?\n\n"
            "Сохранённые Excel- и CSV-файлы в папке результатов останутся на месте.",
            parent=self.root,
        ):
            return
        try:
            self.store.clear()
        except Exception as exc:
            self.log.exception("Не удалось очистить базу")
            messagebox.showerror("Не удалось очистить базу", str(exc), parent=self.root)
            return
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.leads_by_uid.clear()
        self.lead_order.clear()
        self.current_result = None
        self.last_export = None
        for var in self.stat_vars.values():
            var.set("0")
        self.progress_var.set(0.0)
        self.export_hint_var.set("")
        self._update_action_buttons()
        self.status_var.set("База очищена")
        self._append_log("Накопленная база очищена. Сохранённые файлы не удалены.")

    # ------------------------------------------------------------- закрытие
    def _on_close(self) -> None:
        if self._closing:
            return
        if self._searching:
            if not messagebox.askyesno(
                "Идёт поиск",
                "Поиск ещё выполняется. Остановить его и выйти?\n"
                "Уже найденные компании будут сохранены в Excel.",
                parent=self.root,
            ):
                return
            self.stop_event.set()
            self.status_var.set("Останавливаю поиск и сохраняю результаты…")
            self._set_button_enabled(self.stop_btn, False)
            self._set_button_enabled(self.start_btn, False)
            self._closing = True
            self._save_settings()
            self._wait_worker_then_destroy(time.time() + 20)
            return
        self._save_settings()
        self._closing = True
        self.root.destroy()

    def _wait_worker_then_destroy(self, deadline: float) -> None:
        try:
            while not self.q.empty():
                kind, payload = self.q.get_nowait()
                if kind == "done":
                    result = payload.get("result")
                    if result is not None and result.leads:
                        try:
                            export_results(result)
                        except Exception:
                            self.log.exception("Не удалось сохранить результаты при выходе")
                    self.worker = None
                elif kind == "lead_new":
                    pass
        except queue.Empty:
            pass
        if self.worker is None or not self.worker.is_alive() or time.time() > deadline:
            try:
                self.root.destroy()
            except Exception:
                pass
            return
        self.root.after(150, lambda: self._wait_worker_then_destroy(deadline))


def run_gui() -> None:
    root = tk.Tk()
    app = MuzLeadApp(root)
    root.mainloop()
