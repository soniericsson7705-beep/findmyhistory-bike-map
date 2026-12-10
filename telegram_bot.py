#!/usr/bin/env python3
"""
FindMyHistory — Telegram-бот карты велосипедов.

Работает на том же Mac, что и make_map.py: читает снимок bike_status.json
(его каждые несколько минут пишет make_map.py) и отвечает в Telegram.
Внешний сервер не нужен — бот сам опрашивает Telegram (long polling).

Только стандартная библиотека Python 3.9+.

Файлы в папке бота (~/FindMyHistory):
    .telegram_token    — токен от @BotFather
    .telegram_allowed  — ID чатов, которым разрешён доступ (по одному в строке)
    bike_status.json   — снимок статусов (пишет make_map.py)
    bike_map.html      — полная карта (пишет make_map.py)

Вместо файлов можно задать переменные окружения (или .env рядом с ботом):
    TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_IDS (через запятую).

Запуск вручную:  python3 telegram_bot.py
Настройка и автозапуск: bash telegram_setup.sh
"""

import gzip
import html
import http.server
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

VERSION = "1.2.1"

BASE_DIR = os.environ.get(
    "FINDMYHISTORY_DIR", os.path.dirname(os.path.abspath(__file__))
)
TOKEN_FILE = os.path.join(BASE_DIR, ".telegram_token")
ALLOWED_FILE = os.path.join(BASE_DIR, ".telegram_allowed")
STATUS_FILE = os.path.join(BASE_DIR, "bike_status.json")
MAP_FILE = os.path.join(BASE_DIR, "bike_map.html")

POLL_TIMEOUT = 25          # секунд, long polling
SNAPSHOT_STALE_MIN = 20    # предупреждать, если снимок старше N минут

# ---------- Уведомления ----------
ALERT_STATE_FILE = os.path.join(BASE_DIR, ".telegram_alerts.json")
GEOFENCE_FILE = os.path.join(BASE_DIR, "geofence_krakow_wieliczka.json")
ALERT_CHECK_SECONDS = 60       # как часто проверять
BIKE_STALE_HOURS = 6           # нет новой координаты велосипеда дольше N часов
FLEET_STALE_HOURS = 3          # ни один AirTag не присылал координат N часов
GEOFENCE_KM = 5.0              # дальше N км от границ Кракова и Велички
REMIND_HOURS = 12              # напоминать о незакрытой проблеме раз в N часов
# Код batteryStatus из Find My: 1 — норма. Точная шкала Apple не описана;
# в логах встречаются 2 и 5. Уведомляем начиная с этого кода.
BATTERY_ALERT_MIN_CODE = 3

BTN_LIST = "🚲 Велосипеды"
BTN_SUMMARY = "📊 Сводка"
BTN_MAP = "🗺 Карта"
BTN_MAP_OLD = "🗺 Карта (файл)"   # кнопка из версии 1.0/1.1

# ---------- Карта по ссылке (для iPhone) ----------
# Бот сам раздаёт ТОЛЬКО bike_map.html на 127.0.0.1 по секретному пути,
# а cloudflared делает из этого https-ссылку *.trycloudflare.com.
# Ссылка открывается прямо в Telegram (Mini App) и в Safari.
WEB_PORT = int(os.environ.get("BIKE_MAP_WEB_PORT", "8765"))
WEB_SECRET_FILE = os.path.join(BASE_DIR, ".telegram_web_secret")
CLOUDFLARED_CANDIDATES = [
    os.path.join(BASE_DIR, "bin", "cloudflared"),
    "/usr/local/bin/cloudflared",
    "/opt/homebrew/bin/cloudflared",
]
BTN_ALERTS = "🔔 Проблемы"

STATUS_EMOJI = {
    "#2ecc71": "🟢",
    "#3498db": "🔵",
    "#7f8c8d": "⚪",
}


def log(*args):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _load_dotenv():
    """Читает KEY=VALUE из .env в папке бота (переменные окружения важнее)."""
    for line in read_text(os.path.join(BASE_DIR, ".env")).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_allowed():
    ids = set()
    env_ids = os.environ.get("TELEGRAM_ALLOWED_IDS", "").replace(",", "\n")
    for line in (read_text(ALLOWED_FILE) + "\n" + env_ids).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            try:
                ids.add(int(line))
            except ValueError:
                pass
    return ids


# ============================================================
# TELEGRAM API
# ============================================================

class Telegram:
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot" + token + "/"

    def call(self, method, params=None, timeout=30):
        data = json.dumps(params or {}).encode("utf-8")
        request = urllib.request.Request(
            self.base + method,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        return self._send(request, timeout)

    def send_file(self, method, field, path, params, filename=None):
        boundary = uuid.uuid4().hex
        parts = []
        for key, value in params.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                .encode("utf-8")
            )
        with open(path, "rb") as f:
            content = f.read()
        filename = filename or os.path.basename(path)
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                f'filename="{filename}"\r\nContent-Type: text/html\r\n\r\n'
            ).encode("utf-8")
            + content
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        request = urllib.request.Request(
            self.base + method,
            data=b"".join(parts),
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        )
        return self._send(request, 120)

    @staticmethod
    def _send(request, timeout):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read().decode("utf-8"))
            except Exception:
                raise RuntimeError(f"HTTP {error.code}") from None
        if not payload.get("ok"):
            raise RuntimeError(payload.get("description", "Telegram API error"))
        return payload.get("result")


# ============================================================
# ДАННЫЕ
# ============================================================

def load_snapshot():
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def snapshot_age_minutes(snapshot):
    try:
        generated = datetime.fromisoformat(snapshot["generated_at"])
        return (datetime.now(timezone.utc) - generated).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        return None


def freshness(bike):
    """Свежесть координаты считается в момент запроса, а не сборки."""
    ts = bike.get("last_ts_ms")
    if not ts:
        return "⚫", "нет данных"
    hours = max(0.0, (time.time() * 1000 - ts) / 3_600_000)
    if hours < 1:
        icon = "🟢"
    elif hours <= 24:
        icon = "🟠"
    else:
        icon = "🔴"
    minutes = int(hours * 60)
    if minutes < 60:
        age = f"{minutes} мин назад"
    elif hours < 24:
        age = f"{int(hours)} ч назад"
    else:
        age = f"{int(hours // 24)} д {int(hours % 24)} ч назад"
    return icon, age


def short_name(bike):
    name = " ".join(bike.get("name", "").replace("Велосипед", "").split()).strip(" —-")
    return name or bike.get("name", "?")


def status_emoji(bike):
    return STATUS_EMOJI.get(str(bike.get("rental_status_color", "")).lower(), "⚪")


def esc(text):
    return html.escape(str(text if text is not None else ""), quote=False)


def stale_warning(snapshot):
    age = snapshot_age_minutes(snapshot)
    if age is not None and age > SNAPSHOT_STALE_MIN:
        return (
            f"\n\n⚠️ Данные не обновлялись {int(age)} мин — "
            "возможно, Mac спит или служба карты остановлена."
        )
    return ""


# ============================================================
# ОТВЕТЫ
# ============================================================

def main_keyboard():
    return {
        "keyboard": [[{"text": BTN_LIST}, {"text": BTN_SUMMARY}], [{"text": BTN_ALERTS}, {"text": BTN_MAP}]],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def bikes_keyboard(bikes):
    rows, row = [], []
    for bike in bikes:
        fresh_icon, _ = freshness(bike)
        row.append({
            "text": f"{status_emoji(bike)}{fresh_icon} {short_name(bike)}"[:60],
            "callback_data": "bike:" + bike["id"],
        })
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "🔄 Обновить", "callback_data": "list"}])
    return {"inline_keyboard": rows}


def list_text(snapshot):
    bikes = snapshot["bikes"]
    lines = [f"<b>🚲 Велосипеды: {len(bikes)}</b>", ""]
    for bike in bikes:
        fresh_icon, age = freshness(bike)
        lines.append(
            f"{status_emoji(bike)} <b>{esc(short_name(bike))}</b> — {esc(bike.get('rental_status'))}\n"
            f"     {fresh_icon} координата {esc(age)}"
        )
    lines.append("")
    lines.append("Аренда: 🟢 в аренде • 🔵 ремонт • ⚪ гараж / прочее")
    lines.append("AirTag: 🟢 &lt; 1 ч • 🟠 1–24 ч • 🔴 &gt; 24 ч")
    lines.append("\nНажмите на велосипед, чтобы увидеть его на карте.")
    return "\n".join(lines) + stale_warning(snapshot)


def summary_text(snapshot):
    bikes = snapshot["bikes"]
    groups = {}
    for bike in bikes:
        key = (status_emoji(bike), bike.get("rental_status") or "—")
        groups.setdefault(key, []).append(short_name(bike))
    lines = [f"<b>📊 Сводка на {esc(snapshot.get('date', ''))}</b>", ""]
    for (emoji, status), names in sorted(groups.items(), key=lambda item: -len(item[1])):
        lines.append(f"{emoji} <b>{esc(status)}</b>: {len(names)}")
        lines.append("     " + esc(", ".join(names)))
    no_signal = [short_name(b) for b in bikes if freshness(b)[0] in ("🔴", "⚫")]
    if no_signal:
        lines.append("")
        lines.append(f"📡 Нет сигнала AirTag больше суток: {len(no_signal)}")
        lines.append("     " + esc(", ".join(no_signal)))
    return "\n".join(lines) + stale_warning(snapshot)


def bike_text(bike):
    fresh_icon, age = freshness(bike)
    lat, lon = bike["lat"], bike["lon"]
    lines = [
        f"<b>🚲 {esc(bike['name'])}</b>",
        "",
        f"{status_emoji(bike)} Аренда: <b>{esc(bike.get('rental_status'))}</b>",
        f"{fresh_icon} Координата: {esc(bike.get('last_update'))} ({esc(age)})",
        f"🎯 Точность: {esc(bike.get('accuracy'))}",
        f"📍 {lat:.6f}, {lon:.6f}",
        f'<a href="https://maps.google.com/?q={lat:.6f},{lon:.6f}">Открыть в Google Maps</a> • '
        f'<a href="https://maps.apple.com/?ll={lat:.6f},{lon:.6f}&amp;q={urllib.parse.quote(short_name(bike))}">Apple Maps</a>',
    ]
    battery = bike.get("battery") or {}
    if battery.get("status") not in (None, ""):
        problem = battery_problem(bike)
        lines.append(("🪫 Батарейка: " + problem) if problem
                     else f"🔋 Батарейка: код Find My {esc(battery.get('status'))}"
                          + (" (норма)" if str(battery.get("status")) == "1" else ""))
    old_names = [n for n in bike.get("historical_names", []) if n != bike["name"]]
    if old_names:
        lines.append("Прежние названия: " + esc(", ".join(old_names)))
    return "\n".join(lines)


# ============================================================
# ГЕОЗОНА И УВЕДОМЛЕНИЯ
# ============================================================

def load_geofence():
    """Полигоны границ: {"areas": [{"name", "rings": [[[lon, lat], ...]]}]}."""
    try:
        with open(GEOFENCE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        areas = [a for a in data.get("areas", []) if a.get("rings")]
        return areas or None
    except (OSError, ValueError):
        return None


def _to_km(lon, lat, lat0):
    # Равнопрямоугольная проекция: на расстояниях в десятки км ошибка < 0,5 %.
    return lon * 111.320 * math.cos(math.radians(lat0)), lat * 110.574


def _segment_distance(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def distance_outside_km(lat, lon, areas):
    """0, если точка внутри любой зоны; иначе расстояние до ближайшей границы, км."""
    best = None
    px, py = _to_km(lon, lat, lat)
    for area in areas:
        for ring in area["rings"]:
            inside = False
            pts = [_to_km(x, y, lat) for x, y in (p[:2] for p in ring)]
            n = len(pts)
            for i in range(n):
                ax, ay = pts[i]
                bx, by = pts[(i + 1) % n]
                if (ay > py) != (by > py) and px < (bx - ax) * (py - ay) / (by - ay) + ax:
                    inside = not inside
                d = _segment_distance(px, py, ax, ay, bx, by)
                if best is None or d < best:
                    best = d
            if inside:
                return 0.0
    return best if best is not None else 0.0


def battery_problem(bike):
    """Текст проблемы с батарейкой или None.

    В логах Find My у AirTag обычно batteryLevel = NULL, а batteryStatus = 1
    («в норме»). Коды от BATTERY_ALERT_MIN_CODE считаем низким зарядом.
    """
    battery = bike.get("battery") or {}
    level = battery.get("level")
    status = battery.get("status")
    try:
        value = float(level)
        if value > 1:
            value /= 100
        if value < 0.2:
            return f"низкий заряд ({int(value * 100)}%)"
    except (TypeError, ValueError):
        pass
    try:
        code = int(float(status))
    except (TypeError, ValueError):
        return None
    if code >= BATTERY_ALERT_MIN_CODE:
        return f"низкий заряд (код Find My: {code})"
    return None


def collect_problems(snapshot, areas):
    """{ключ: текст} — все активные проблемы прямо сейчас."""
    problems = {}
    now_ms = time.time() * 1000

    age = snapshot_age_minutes(snapshot)
    if age is not None and age > SNAPSHOT_STALE_MIN:
        problems["system:snapshot"] = (
            f"🖥 Карта не обновлялась {int(age)} мин — Mac спит, выключен "
            "или остановлена служба карты."
        )

    newest = max((b.get("last_ts_ms") or 0 for b in snapshot["bikes"]), default=0)
    if newest and (now_ms - newest) / 3_600_000 > FLEET_STALE_HOURS:
        hours = int((now_ms - newest) / 3_600_000)
        problems["system:fleet"] = (
            f"📡 Ни один AirTag не присылал координат {hours} ч — "
            "проверь, открыт ли «Локатор» и работает ли сборщик."
        )

    for bike in snapshot["bikes"]:
        name = short_name(bike)
        ts = bike.get("last_ts_ms")
        if ts and (now_ms - ts) / 3_600_000 > BIKE_STALE_HOURS:
            _, ago = freshness(bike)
            problems[f"stale:{bike['id']}"] = (
                f"📡 <b>{esc(name)}</b>: последняя координата {esc(ago)} "
                "(села батарейка AirTag или велосипед вне зоны iPhone)."
            )
        battery = battery_problem(bike)
        if battery:
            problems[f"battery:{bike['id']}"] = f"🪫 <b>{esc(name)}</b>: {esc(battery)} AirTag."
        if areas and bike.get("lat") is not None:
            km = distance_outside_km(bike["lat"], bike["lon"], areas)
            if km > GEOFENCE_KM:
                problems[f"geo:{bike['id']}"] = (
                    f"🚨 <b>{esc(name)}</b> уехал на {km:.1f} км за границу "
                    f"Кракова/Велички (порог {GEOFENCE_KM:g} км)."
                )
    return problems


RESOLVED_TEXT = {
    "stale": "📡 ✅ <b>{name}</b>: координаты снова приходят.",
    "battery": "🪫 ✅ <b>{name}</b>: батарейка в норме.",
    "geo": "🚨 ✅ <b>{name}</b> вернулся в зону Кракова/Велички.",
    "system": "✅ Сбор данных восстановлен.",
}


def load_alert_state():
    try:
        with open(ALERT_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_alert_state(state):
    tmp = ALERT_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, ALERT_STATE_FILE)


# ============================================================
# ВЕБ-ДОСТУП К КАРТЕ
# ============================================================

def load_web_secret():
    secret = read_text(WEB_SECRET_FILE)
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", secret or ""):
        secret = secrets.token_urlsafe(24)
        old_umask = os.umask(0o077)
        try:
            with open(WEB_SECRET_FILE, "w", encoding="utf-8") as f:
                f.write(secret + "\n")
        finally:
            os.umask(old_umask)
    return secret


class _MapCache:
    """bike_map.html, сжатый gzip (5 МБ → ~1 МБ), пересжимается при изменении."""

    def __init__(self):
        self.lock = threading.Lock()
        self.mtime = None
        self.raw = b""
        self.gz = b""

    def get(self):
        mtime = os.path.getmtime(MAP_FILE)
        with self.lock:
            if mtime != self.mtime:
                with open(MAP_FILE, "rb") as f:
                    self.raw = f.read()
                self.gz = gzip.compress(self.raw, 6)
                self.mtime = mtime
            return self.raw, self.gz


def make_handler(secret, cache):
    allowed_paths = {"/" + secret, "/" + secret + "/", "/" + secret + "/map"}

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "BikeMap"
        sys_version = ""

        def _serve(self, with_body):
            path = self.path.split("?", 1)[0]
            if path == "/" + secret:
                self.send_response(301)
                self.send_header("Location", path + "/")
                self.end_headers()
                return
            if path not in allowed_paths or not os.path.exists(MAP_FILE):
                self.send_error(404)
                return
            raw, gz = cache.get()
            use_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "")
            body = gz if use_gzip else raw
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Robots-Tag", "noindex")
            self.send_header("Referrer-Policy", "no-referrer")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            if with_body:
                self.wfile.write(body)

        def do_GET(self):
            self._serve(True)

        def do_HEAD(self):
            self._serve(False)

        def log_message(self, *args):
            pass

    return Handler


class MapPublisher:
    """Локальный сервер карты + туннель cloudflared с автоперезапуском."""

    def __init__(self, on_url_change):
        self.secret = load_web_secret()
        self.public_base = None
        self.on_url_change = on_url_change
        self.cloudflared = next(
            (p for p in CLOUDFLARED_CANDIDATES + [shutil.which("cloudflared") or ""]
             if p and os.path.isfile(p) and os.access(p, os.X_OK)),
            None,
        )

    @property
    def url(self):
        return self.public_base + "/" + self.secret + "/" if self.public_base else None

    def start(self):
        handler = make_handler(self.secret, _MapCache())
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", WEB_PORT), handler)
        except OSError as error:
            # Порт занят другой программой — берём любой свободный.
            log(f"Порт {WEB_PORT} занят ({error}) — выбираю свободный")
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = server.server_address[1]
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log(f"Карта раздаётся локально на 127.0.0.1:{self.port}")
        if not self.cloudflared:
            log("⚠️ cloudflared не найден — ссылка на карту недоступна. Запусти telegram_setup.sh")
            return
        threading.Thread(target=self._tunnel_loop, daemon=True).start()

    def _tunnel_loop(self):
        backoff = 5
        while True:
            started = time.time()
            try:
                process = subprocess.Popen(
                    [self.cloudflared, "tunnel", "--no-autoupdate",
                     "--url", f"http://127.0.0.1:{self.port}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for line in process.stderr:
                    match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                    if match and match.group(0) != self.public_base:
                        self.public_base = match.group(0)
                        log("Ссылка на карту обновлена:", self.public_base + "/…")
                        try:
                            self.on_url_change(self.url)
                        except Exception as error:
                            log("Не обновил кнопку карты:", error)
                process.wait()
                log("cloudflared завершился с кодом", process.returncode)
            except Exception as error:
                log("Ошибка запуска cloudflared:", error)
            self.public_base = None
            backoff = 5 if time.time() - started > 300 else min(backoff * 2, 300)
            time.sleep(backoff)


class Bot:
    def __init__(self, token):
        self.tg = Telegram(token)
        self.allowed = load_allowed()
        self.allowed_mtime = self._allowed_mtime()
        self.geofence = load_geofence()
        self.next_alert_check = 0
        self.publisher = MapPublisher(self.update_menu_button)

    @staticmethod
    def _allowed_mtime():
        try:
            return os.path.getmtime(ALLOWED_FILE)
        except OSError:
            return None

    def is_allowed(self, chat_id):
        mtime = self._allowed_mtime()
        if mtime != self.allowed_mtime:  # файл доступа поменяли — перечитываем
            self.allowed = load_allowed()
            self.allowed_mtime = mtime
        return chat_id in self.allowed

    def send(self, chat_id, text, keyboard=None):
        params = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if keyboard:
            params["reply_markup"] = keyboard
        return self.tg.call("sendMessage", params)

    def snapshot_or_error(self, chat_id):
        snapshot = load_snapshot()
        if not snapshot or not snapshot.get("bikes"):
            self.send(
                chat_id,
                "⚠️ Нет данных о велосипедах: файл bike_status.json ещё не создан. "
                "Он появится после следующей сборки карты (несколько минут).",
            )
            return None
        return snapshot

    def handle_message(self, message):
        chat_id = message["chat"]["id"]
        text = (message.get("text") or "").strip()

        if not self.is_allowed(chat_id):
            log("Отказ в доступе: chat_id", chat_id, message.get("from", {}).get("username"))
            self.send(chat_id, f"⛔ Нет доступа. Ваш ID: <code>{chat_id}</code>")
            return

        if text.startswith("/start") or text.startswith("/help"):
            self.send(
                chat_id,
                "Привет! Это карта велосипедов FindMyHistory.\n\n"
                f"{BTN_LIST} — список, нажмите на велосипед, чтобы увидеть его на карте\n"
                f"{BTN_SUMMARY} — сколько велосипедов в каком статусе\n"
                f"{BTN_ALERTS} — что сейчас не так (батарейка, нет данных, выезд из зоны)\n"
                f"{BTN_MAP} — полная карта с маршрутами, открывается прямо в Telegram\n\n"
                "Уведомления о проблемах приходят сами.\n\n"
                "Можно написать номер велосипеда, например <code>0280</code>.",
                main_keyboard(),
            )
            return

        snapshot = self.snapshot_or_error(chat_id)
        if not snapshot:
            return

        if text in (BTN_LIST, "/list"):
            self.send(chat_id, list_text(snapshot), bikes_keyboard(snapshot["bikes"]))
        elif text in (BTN_SUMMARY, "/summary"):
            self.send(chat_id, summary_text(snapshot), main_keyboard())
        elif text in (BTN_ALERTS, "/alerts"):
            self.send(chat_id, self.alerts_text(snapshot), main_keyboard())
        elif text in (BTN_MAP, BTN_MAP_OLD, "/map", "/mapfile"):
            if text == "/mapfile":
                self.send_map_file(chat_id)
                return
            self.send_map(chat_id)
        else:
            query = text.upper().replace("№", "").replace("#", "").replace(" ", "")
            found = [
                b for b in snapshot["bikes"]
                if query and (
                    query == (b.get("number") or "")
                    or query in b["name"].upper().replace(" ", "")
                )
            ]
            if len(found) == 1:
                self.send_bike(chat_id, found[0])
            elif found:
                self.send(chat_id, f"Нашлось несколько: {len(found)}", bikes_keyboard(found))
            else:
                self.send(chat_id, "Не нашёл такой велосипед. Нажмите «🚲 Велосипеды».", main_keyboard())

    def handle_callback(self, callback):
        chat_id = callback["message"]["chat"]["id"]
        data = callback.get("data", "")
        try:
            self.tg.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
        except Exception:
            pass
        if not self.is_allowed(chat_id):
            return
        snapshot = self.snapshot_or_error(chat_id)
        if not snapshot:
            return
        if data == "list":
            self.send(chat_id, list_text(snapshot), bikes_keyboard(snapshot["bikes"]))
        elif data.startswith("bike:"):
            bike = next((b for b in snapshot["bikes"] if b["id"] == data[5:]), None)
            if bike:
                self.send_bike(chat_id, bike)
            else:
                self.send(chat_id, "Этого велосипеда больше нет в списке. Обновите список.")

    def check_alerts(self):
        snapshot = load_snapshot()
        if not snapshot or not snapshot.get("bikes"):
            return
        problems = collect_problems(snapshot, self.geofence)
        names = {b["id"]: short_name(b) for b in snapshot["bikes"]}
        state = load_alert_state()
        now = time.time()
        messages = []

        for key, text in problems.items():
            entry = state.get(key)
            if entry is None:
                messages.append("⚠️ " + text)
                state[key] = {"since": now, "last_sent": now}
            elif now - entry.get("last_sent", 0) > REMIND_HOURS * 3600:
                messages.append("🔁 Всё ещё: " + text)
                entry["last_sent"] = now

        for key in list(state):
            if key in problems:
                continue
            kind, _, bike_id = key.partition(":")
            del state[key]
            if kind == "system" or bike_id in names:
                # пропавший из списка велосипед закрываем молча
                template = RESOLVED_TEXT.get(kind)
                if template:
                    messages.append(template.format(name=esc(names.get(bike_id, ""))))

        save_alert_state(state)
        if not messages:
            return
        for chat_id in load_allowed():
            for i in range(0, len(messages), 20):  # не упираться в лимит длины
                try:
                    self.send(chat_id, "\n\n".join(messages[i:i + 20]))
                except Exception as error:
                    log("Не отправил уведомление", chat_id, error)
        log("Уведомлений отправлено:", len(messages))

    def alerts_text(self, snapshot):
        problems = collect_problems(snapshot, self.geofence)
        if not problems:
            text = "✅ Проблем нет: все AirTag на связи и в пределах зоны."
        else:
            text = f"<b>🔔 Активные проблемы: {len(problems)}</b>\n\n" + "\n\n".join(problems.values())
        settings = (
            f"\n\n<i>Правила: нет координат &gt; {BIKE_STALE_HOURS} ч; "
            f"дальше {GEOFENCE_KM:g} км от границ Кракова и Велички; низкий заряд AirTag.</i>"
        )
        if not self.geofence:
            settings += "\n⚠️ Файл границ не найден — проверка зоны выключена."
        return text + settings

    def send_bike(self, chat_id, bike):
        # Нативная точка Telegram — открывается на карте прямо в чате.
        self.tg.call("sendLocation", {
            "chat_id": chat_id,
            "latitude": bike["lat"],
            "longitude": bike["lon"],
        })
        self.send(chat_id, bike_text(bike))

    def update_menu_button(self, url):
        """Кнопка «Карта» слева от поля ввода — всегда с актуальной ссылкой."""
        for chat_id in load_allowed():
            self.tg.call("setChatMenuButton", {
                "chat_id": chat_id,
                "menu_button": {"type": "web_app", "text": "Карта", "web_app": {"url": url}},
            })

    def send_map(self, chat_id):
        url = self.publisher.url
        if not url:
            self.send(
                chat_id,
                "⚠️ Ссылка на карту сейчас недоступна (туннель не запущен). "
                "Присылаю файлом — его можно открыть на компьютере.",
            )
            self.send_map_file(chat_id)
            return
        self.send(
            chat_id,
            "🗺 Полная карта с маршрутами и фильтром по датам.\n"
            "Открывается прямо в Telegram, обновляется каждые несколько минут.",
            {"inline_keyboard": [
                [{"text": "🗺 Открыть карту", "web_app": {"url": url}}],
                [{"text": "🌐 Открыть в Safari", "url": url}],
            ]},
        )

    def send_map_file(self, chat_id):
        if not os.path.exists(MAP_FILE):
            self.send(chat_id, "⚠️ Файл карты ещё не создан.")
            return
        size_mb = os.path.getsize(MAP_FILE) / 1024 / 1024
        if size_mb > 49:
            self.send(chat_id, f"⚠️ Карта слишком большая для Telegram ({size_mb:.0f} МБ).")
            return
        self.tg.call("sendChatAction", {"chat_id": chat_id, "action": "upload_document"})
        stamp = datetime.now().strftime("%d.%m %H-%M")
        self.tg.send_file(
            "sendDocument", "document", MAP_FILE,
            {
                "chat_id": chat_id,
                "caption": "Полная карта с маршрутами. Откройте файл в браузере "
                           "(Safari/Chrome), нужен интернет.",
            },
            filename=f"bike_map {stamp}.html",
        )

    def run(self):
        me = self.tg.call("getMe")
        log(f"Бот @{me.get('username')} запущен (v{VERSION}). Доступ: {sorted(self.allowed) or 'никому'}")
        self.tg.call("setMyCommands", {"commands": [
            {"command": "list", "description": "Список велосипедов"},
            {"command": "summary", "description": "Сводка по статусам"},
            {"command": "alerts", "description": "Активные проблемы"},
            {"command": "map", "description": "Полная карта (HTML)"},
        ]})

        offset = None
        backoff = 1
        try:
            self.publisher.start()
        except Exception as error:
            # Карта по ссылке — дополнительная функция: бот работает и без неё.
            log("⚠️ Не удалось запустить раздачу карты:", repr(error))
        if not self.geofence:
            log("⚠️ Нет файла границ", GEOFENCE_FILE, "— проверка зоны выключена")
        while True:
            if time.time() >= self.next_alert_check:
                self.next_alert_check = time.time() + ALERT_CHECK_SECONDS
                try:
                    self.check_alerts()
                except Exception as error:
                    log("Ошибка проверки уведомлений:", repr(error))
            try:
                params = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]}
                if offset is not None:
                    params["offset"] = offset
                updates = self.tg.call("getUpdates", params, timeout=POLL_TIMEOUT + 15)
                backoff = 1
            except Exception as error:
                log("Ошибка связи с Telegram:", error)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue

            for update in updates:
                offset = update["update_id"] + 1
                try:
                    if "message" in update:
                        self.handle_message(update["message"])
                    elif "callback_query" in update:
                        self.handle_callback(update["callback_query"])
                except Exception as error:
                    log("Ошибка обработки:", repr(error))


def main():
    _load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or read_text(TOKEN_FILE)
    if not token:
        print("ОШИБКА: нет токена. Запусти: bash telegram_setup.sh")
        return 1
    if not load_allowed():
        log("⚠️ Список доступа пуст — бот будет всем отвечать «нет доступа».")
    Bot(token).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
