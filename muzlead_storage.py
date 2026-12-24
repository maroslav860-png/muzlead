# -*- coding: utf-8 -*-
"""Локальная накопительная база лидов (SQLite)."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, fields
from pathlib import Path

from muzlead_leads import Lead
from muzlead_utils import app_data_dir


class LeadStore:
    """Хранит все найденные компании между запусками, чтобы база росла."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else (app_data_dir() / "muzlead.db")
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=30)

    def _init_db(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS leads ("
                "uid INTEGER PRIMARY KEY, data TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
            )

    def load_leads(self) -> list[Lead]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT data FROM leads ORDER BY uid").fetchall()
        known = {f.name for f in fields(Lead)}
        result: list[Lead] = []
        for (raw,) in rows:
            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    continue
                lead = Lead(**{k: v for k, v in data.items() if k in known})
                result.append(lead)
            except Exception:
                continue
        return result

    def save_leads(self, leads: list[Lead]) -> None:
        rows = []
        for idx, lead in enumerate(leads, 1):
            if not lead.uid:
                lead.uid = idx
            try:
                payload = json.dumps(asdict(lead), ensure_ascii=False)
            except Exception:
                continue
            rows.append((lead.uid, payload))
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM leads")
            conn.executemany("INSERT INTO leads(uid, data) VALUES (?, ?)", rows)

    def count(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM leads").fetchone()
        return int(row[0]) if row else 0

    def clear(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM leads")

