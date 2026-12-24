# -*- coding: utf-8 -*-
"""Точка входа MuzLead."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path


def setup_logging() -> None:
    try:
        from muzlead_utils import log_path
        log_file = log_path()
        handler = RotatingFileHandler(str(log_file), maxBytes=2_000_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(handler)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    except Exception:
        pass


def run_smoke(args) -> int:
    """Служебный режим для проверки собранного exe без показа окна."""
    from muzlead_engine import SearchEngine
    from muzlead_export import export_results
    from muzlead_utils import load_cities

    setup_logging()
    out_dir = Path(args.smoke_dir or "smoke_out")
    out_dir.mkdir(parents=True, exist_ok=True)
    cities = load_cities()
    city = next((c for c in cities if c["alias"] == (args.smoke_city or "kazan")), None)
    if city is None:
        (out_dir / "smoke_result.json").write_text(json.dumps({"ok": False, "error": "city not found"}, ensure_ascii=False), encoding="utf-8")
        return 1
    sector = args.smoke_sector or "food"
    stop = threading.Event()
    engine = SearchEngine(
        [city], [sector], limit=int(args.smoke_limit or 5),
        only_phone=not args.allow_no_phone, local_only=False,
        new_period=args.new_period if args.new_period in ("6m", "1y") else None,
        stop_event=stop, emit=lambda *_: None,
        prefer_browser=not args.no_browser,
    )
    result = engine.run()
    export_info = None
    if result.leads:
        export_info = export_results(result, folder=out_dir, base_name="smoke_clients")
    summary = {
        "ok": bool(result.leads) and not result.error and export_info is not None,
        "city": city["label"],
        "sector": sector,
        "new_period": result.new_period,
        "cutoff_date": result.cutoff_date,
        "leads": len(result.leads),
        "stats": result.stats,
        "error": result.error,
        "stopped": result.stopped,
        "export": export_info,
        "browser_path": None,
        "duration_sec": round(result.duration_sec, 1),
        "brands": [l.brand for l in result.leads],
        "phones": [l.phones[0] if l.phones else "" for l in result.leads],
    }
    (out_dir / "smoke_result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if summary["ok"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="MuzLead — поиск клиентов для музыкального сопровождения бизнеса")
    parser.add_argument("--smoke", action="store_true", help="Служебная проверка без GUI")
    parser.add_argument("--smoke-dir", default="")
    parser.add_argument("--smoke-city", default="kazan")
    parser.add_argument("--smoke-sector", default="food")
    parser.add_argument("--smoke-limit", type=int, default=5)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--allow-no-phone", action="store_true")
    parser.add_argument("--new-period", choices=["6m", "1y"], default=None)
    args = parser.parse_args(argv)
    if args.smoke:
        return run_smoke(args)
    setup_logging()
    try:
        from muzlead_gui import run_gui
        run_gui()
        return 0
    except Exception as exc:
        logging.getLogger("muzlead").exception("Критическая ошибка запуска")
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("MuzLead", f"Не удалось запустить приложение:\n{exc}")
            r.destroy()
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
