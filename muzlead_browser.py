# -*- coding: utf-8 -*-
"""Невидимый браузер (Chrome/Edge) через DevTools Protocol.

2ГИС подписывает запросы карты в своём JavaScript, поэтому для получения
полной выдачи мы открываем обычную страницу поиска в установленном браузере
и перехватываем уже готовый ответ сайта. Никакие защиты не обходятся:
используется штатный просмотр публичных страниц.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

from websockets.sync.client import connect


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)


class BrowserError(Exception):
    pass


class BrowserUnavailable(BrowserError):
    pass


class CaptchaError(BrowserError):
    pass


class StoppedError(BrowserError):
    pass


def find_browser() -> str | None:
    env = os.environ.get("MUZLEAD_BROWSER")
    candidates: list[str] = []
    if env:
        candidates.append(env)
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates += [
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
    for name in ("google-chrome", "chrome", "chromium", "chromium-browser", "microsoft-edge", "msedge"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def search_url(city_alias: str, query: str, lon: float | None = None,
               lat: float | None = None, zoom: int | None = None) -> str:
    base = f"https://2gis.ru/{city_alias}/search/{urllib.parse.quote(query, safe='')}"
    if lon is not None and lat is not None and zoom is not None:
        base += f"?m={lon:.5f},{lat:.5f}/{int(zoom)}"
    return base


class BrowserSession:
    def __init__(self, log=None, stop_event=None):
        self.log = log or (lambda *_: None)
        self.stop_event = stop_event
        self.proc: subprocess.Popen | None = None
        self.ws = None
        self.session_id: str | None = None
        self.profile_dir: str | None = None
        self.browser_path: str | None = None
        self._cmd_id = 0

    def _next_id(self) -> int:
        self._cmd_id += 1
        return self._cmd_id

    def _send(self, method: str, params: dict | None = None,
              session_id: str | None = None) -> int:
        msg: dict = {"id": self._next_id(), "method": method}
        if params is not None:
            msg["params"] = params
        if session_id:
            msg["sessionId"] = session_id
        self.ws.send(json.dumps(msg))
        return msg["id"]

    def start(self) -> None:
        self.browser_path = find_browser()
        if not self.browser_path:
            raise BrowserUnavailable("Не найден Google Chrome или Microsoft Edge")
        self.profile_dir = tempfile.mkdtemp(prefix="muzlead_browser_")
        args = [
            self.browser_path,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--metrics-recording-only",
            "--mute-audio",
            f"--lang=ru-RU",
            f"--user-agent={USER_AGENT}",
            "--remote-debugging-port=0",
            f"--user-data-dir={self.profile_dir}",
            "--window-size=1280,900",
            "about:blank",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            self.close()
            raise BrowserUnavailable(f"Не удалось запустить браузер: {exc}") from exc

        port_file = Path(self.profile_dir) / "DevToolsActivePort"
        deadline = time.time() + 25
        port = ""
        ws_path = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.close()
                raise BrowserUnavailable("Браузер завершился при запуске")
            if port_file.exists():
                try:
                    lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if len(lines) >= 2:
                        port, ws_path = lines[0].strip(), lines[1].strip()
                        break
                except Exception:
                    pass
            time.sleep(0.15)
        if not port or not ws_path:
            self.close()
            raise BrowserUnavailable("Браузер не запустился за отведённое время")

        try:
            self.ws = connect(
                f"ws://127.0.0.1:{port}{ws_path}", max_size=None,
                open_timeout=15, legacy=True, ping_interval=None,
            )
            target_id = None
            cid = self._send("Target.createTarget", {"url": "about:blank"})
            while True:
                msg = json.loads(self.ws.recv(timeout=15))
                if msg.get("id") == cid:
                    target_id = (msg.get("result") or {}).get("targetId")
                    break
            if not target_id:
                raise BrowserError("Не удалось создать вкладку браузера")
            cid = self._send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            while True:
                msg = json.loads(self.ws.recv(timeout=15))
                if msg.get("id") == cid:
                    self.session_id = (msg.get("result") or {}).get("sessionId")
                    break
            if not self.session_id:
                raise BrowserError("Не удалось подключиться к вкладке браузера")
            self._send("Network.enable", {}, self.session_id)
            self._send("Page.enable", {}, self.session_id)
            # Ускоряем загрузку: картинки, шрифты и медиа для сбора данных не нужны.
            try:
                self._send(
                    "Network.setBlockedURLs",
                    {"urls": ["*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif", "*.svg",
                              "*.woff", "*.woff2", "*.mp4", "*.mp3", "*.webm"]},
                    self.session_id,
                )
            except Exception:
                pass
        except Exception as exc:
            self.close()
            if isinstance(exc, BrowserError):
                raise
            raise BrowserUnavailable(f"Не удалось подключиться к браузеру: {exc}") from exc

    def _is_stopped(self) -> bool:
        return bool(self.stop_event and self.stop_event.is_set())

    def fetch_markers(self, url: str, timeout: float = 32.0, expected_q: str | None = None) -> dict:
        """Открывает страницу поиска и возвращает result ответа markers/clustered."""
        if not self.ws or not self.session_id:
            raise BrowserError("Браузер не запущен")
        if self._is_stopped():
            raise StoppedError("Поиск остановлен")
        nav_id = self._send("Page.navigate", {"url": url}, self.session_id)
        marker_rids: set[str] = set()
        request_urls: dict[str, str] = {}
        failed_rids: set[str] = set()
        body_requests: dict[int, str] = {}
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._is_stopped():
                raise StoppedError("Поиск остановлен")
            try:
                msg = json.loads(self.ws.recv(timeout=0.8))
            except TimeoutError:
                continue
            except Exception as exc:
                raise BrowserError(f"Связь с браузером потеряна: {exc}") from exc
            if "id" in msg:
                cid = msg.get("id")
                if cid in body_requests:
                    body_requests.pop(cid, None)
                    result = msg.get("result") or {}
                    body = result.get("body")
                    if body:
                        try:
                            data = json.loads(body)
                        except Exception:
                            data = None
                        if isinstance(data, dict) and isinstance(data.get("result"), dict):
                            return data["result"]
                continue
            if msg.get("sessionId") != self.session_id:
                continue
            method = msg.get("method")
            params = msg.get("params") or {}
            if method == "Network.requestWillBeSent":
                request = params.get("request") or {}
                req_url = str(request.get("url", ""))
                if "markers/clustered" in req_url:
                    request_urls[str(params.get("requestId"))] = req_url
            elif method == "Network.responseReceived":
                response = params.get("response") or {}
                u = str(response.get("url", ""))
                if "captcha.2gis.ru" in u:
                    raise CaptchaError("2ГИС запросил проверку браузера")
                if "markers/clustered" in u:
                    rid = str(params.get("requestId"))
                    req_url = request_urls.get(rid, u)
                    if expected_q is not None:
                        try:
                            got_q = urllib.parse.parse_qs(urllib.parse.urlparse(req_url).query).get("q", [None])[0]
                        except Exception:
                            got_q = None
                        if got_q is not None:
                            a = " ".join(got_q.lower().replace("ё", "е").split())
                            b = " ".join(expected_q.lower().replace("ё", "е").split())
                            if a != b:
                                continue
                    if response.get("status") == 200:
                        marker_rids.add(rid)
            elif method == "Network.loadingFinished":
                rid = str(params.get("requestId"))
                if rid in marker_rids:
                    cid = self._send("Network.getResponseBody", {"requestId": rid}, self.session_id)
                    body_requests[cid] = rid
            elif method == "Network.loadingFailed":
                rid = str(params.get("requestId"))
                failed_rids.add(rid)
        if marker_rids and not body_requests:
            raise BrowserError("2ГИС не вернул данные поиска")
        raise BrowserError("2ГИС не ответил за отведённое время")

    def fetch_markers_for_query(self, city_alias: str, query: str,
                                lon: float | None = None, lat: float | None = None,
                                zoom: int | None = None, timeout: float = 32.0) -> dict:
        return self.fetch_markers(search_url(city_alias, query, lon, lat, zoom), timeout=timeout, expected_q=query)

    def close(self) -> None:
        try:
            if self.ws is not None:
                try:
                    self.ws.close()
                except Exception:
                    pass
                self.ws = None
        finally:
            proc = self.proc
            self.proc = None
            if proc is not None and proc.poll() is None:
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            timeout=8,
                        )
                    else:
                        proc.terminate()
                        proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if self.profile_dir:
                for _ in range(6):
                    try:
                        shutil.rmtree(self.profile_dir, ignore_errors=False)
                        break
                    except Exception:
                        time.sleep(0.4)
                self.profile_dir = None
