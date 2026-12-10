#!/usr/bin/env python3
"""
FIND MY HISTORY — BIKE MAP

Строит интерактивную HTML-карту велосипедов (AirTag) по истории координат
из CSV-логов Find My и статусам аренды из Google Sheets.

Запуск:
    python3 make_map.py
    python3 make_map.py --log-dir log --output bike_map.html
    python3 make_map.py --no-google      # без Google Sheets
    python3 make_map.py --open           # открыть карту после сборки

MapTiler key берётся из переменной окружения MAPTILER_KEY, затем из файла
~/FindMyHistory/.maptiler_key, затем из .maptiler_key рядом со скриптом.

Настройки (ключи, ID таблицы) берутся из переменных окружения или из файла
.env рядом со скриптом — см. .env.example.
"""

import argparse
import colorsys
import concurrent.futures
import csv
import glob
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone

try:
    import folium
    from folium import Element
except ImportError:  # pragma: no cover - понятное сообщение вместо трейсбэка
    print("ОШИБКА: не установлен пакет folium.")
    print("Установи его командой:  python3 -m pip install folium")
    sys.exit(1)


# ============================================================
# НАСТРОЙКИ
# ============================================================

VERSION = "10.6.3"

LOG_DIR = "log"
OUTPUT_FILE = "bike_map.html"

COLOR_FRESH = "#2ecc71"
COLOR_MEDIUM = "#f39c12"
COLOR_OLD = "#e74c3c"
COLOR_UNKNOWN = "#7f8c8d"

# Карта по умолчанию (Краков), если нет координат для fitBounds.
DEFAULT_MAP_CENTER = [50.0614, 19.9383]
DEFAULT_MAP_ZOOM = 12

# Минимальная дата в фильтре истории.
FILTER_MIN_DATE = "2026-09-07"

# Google Sheets: даты из строки 18, номера велосипедов из столбца B,
# статусы из ячеек 22, 25, 28 ... (шаг 3) столбца нужной даты.
def _load_dotenv():
    """Читает KEY=VALUE из .env рядом со скриптом (переменные окружения важнее)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    except OSError:
        pass


_load_dotenv()

# ID таблицы — часть ссылки docs.google.com/spreadsheets/d/<ID>/edit.
# Таблица должна быть доступна по ссылке (режим «читатель»).
# Пустой ID — статусы аренды не загружаются.
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID", "").strip()
# Лист выбирается по GID (номер вкладки из ссылки ...#gid=...), а не по
# имени: GID не меняется при переименовании листа.
GOOGLE_SHEET_GID = os.environ.get("GOOGLE_SHEET_GID", "0").strip()
GOOGLE_SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "лист статусов")  # только для сообщений
GOOGLE_DATE_ROW = 18
GOOGLE_DATE_ROW_RANGE = f"A{GOOGLE_DATE_ROW}:ZZZ{GOOGLE_DATE_ROW}"
GOOGLE_BIKE_COLUMN = "B"
GOOGLE_FIRST_ROW = 20
GOOGLE_LAST_ROW = 500
GOOGLE_BIKE_RANGE = f"{GOOGLE_BIKE_COLUMN}{GOOGLE_FIRST_ROW}:{GOOGLE_BIKE_COLUMN}{GOOGLE_LAST_ROW}"
GOOGLE_STATUS_FIRST_ROW = 22
GOOGLE_STATUS_STEP = 3
GOOGLE_TIMEOUT_SECONDS = 8
GOOGLE_RETRIES = 2
GOOGLE_PARALLEL_REQUESTS = 6

# Статус по умолчанию, если в таблице нет записи на дату.
DEFAULT_RENTAL_STATUS = "Велосипед подготавливается"


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def timestamp_to_datetime(timestamp):
    """Unix-время (секунды или миллисекунды) -> aware datetime UTC."""
    try:
        if not timestamp:
            return None
        timestamp = float(timestamp)
        if timestamp != timestamp or timestamp <= 0:  # NaN / мусор
            return None
        if timestamp > 100_000_000_000:  # миллисекунды
            timestamp /= 1000
        return datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def format_datetime(dt):
    if not dt:
        return "неизвестно"
    return dt.astimezone().strftime("%d.%m.%Y %H:%M:%S")


def get_freshness(dt):
    """Свежесть данных. Пороги совпадают с JavaScript (< 1 ч, ≤ 24 ч)."""
    if not dt:
        return {"color": COLOR_UNKNOWN, "status": "Нет данных"}

    age_hours = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600)

    if age_hours < 1:
        return {"color": COLOR_FRESH, "status": "Свежие данные"}
    if age_hours <= 24:
        return {"color": COLOR_MEDIUM, "status": "Данные 1–24 часа"}
    return {"color": COLOR_OLD, "status": "Устаревшие данные"}


def script_dir():
    return os.path.dirname(os.path.abspath(__file__))


# ============================================================
# СТАТУСЫ ИЗ GOOGLE SHEETS
# ============================================================

def _google_csv_range(a1_range):
    """Читает диапазон листа через gviz как CSV.

    headers=0 — обязательно: без него Google сам «угадывает» строки
    заголовка и может склеить несколько первых строк в одну, сдвинув
    все индексы строк.
    """
    params = urllib.parse.urlencode({
        "tqx": "out:csv",
        "gid": GOOGLE_SHEET_GID,
        "range": a1_range,
        "headers": "0",
        # Cache-buster: каждый запрос получает уникальный URL.
        "_ts": str(time.time_ns()),
    })
    url = (
        "https://docs.google.com/spreadsheets/d/"
        + GOOGLE_SHEET_ID
        + "/gviz/tq?"
        + params
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "FindMyHistory-BikeMap/" + VERSION,
            "Cache-Control": "no-cache, no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )

    last_error = None
    for attempt in range(GOOGLE_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=GOOGLE_TIMEOUT_SECONDS) as response:
                text = response.read().decode("utf-8-sig")
            # Если лист закрыт, Google отдаёт HTML-страницу входа вместо CSV.
            if text.lstrip().lower().startswith(("<!doctype", "<html")):
                raise RuntimeError(
                    "Google вернул HTML вместо CSV — проверь доступ к таблице "
                    "(«Все, у кого есть ссылка»)"
                )
            # csv.reader над StringIO корректно читает ячейки с переводами строк.
            return list(csv.reader(io.StringIO(text)))
        except Exception as error:  # сеть, таймаут, HTTP-ошибка
            last_error = error
            if attempt < GOOGLE_RETRIES:
                time.sleep(0.7 * (attempt + 1))
    raise last_error


def normalize_bike_number(value):
    if not value:
        return None
    text = str(value).upper().strip()
    text = text.replace("№", "#")
    text = text.replace("ВЕЛОСИПЕД", " ")
    text = text.replace("EAHORA", " ")
    # «HM 0356» и «HM0356» — один номер HM0356. Раньше все HM-велосипеды
    # («№HM 0356», «№HM 0087», «№HM») сводились к одному «HM» и путались.
    text = re.sub(r"\bHM\s+(?=\d{3,6}\b)", "HM", text)
    # Приоритет: номер после # / №.
    match = re.search(r"#\s*([A-Z0-9]+)", text)
    if match:
        return match.group(1)
    # Затем известные форматы 20SY..., HM..., чистые цифры.
    match = re.search(r"\b(20SY[A-Z0-9]*|HM\d{3,6}|HM|\d{3,6})\b", text)
    if match:
        return match.group(1)
    return None


def rental_status_color(status):
    text = (status or "").strip().lower()
    if not text:
        return "#7f8c8d"
    if text.startswith("в гараже"):
        return "#7f8c8d"
    if text.startswith("на ремонте"):
        return "#3498db"
    if text.startswith("в аренде"):
        return "#2ecc71"
    return "#7f8c8d"


def is_ignored_status(status):
    return not status or status == "-1" or status.lower().startswith("№ дог")


def _column_number_to_letters(number):
    letters = ""
    while number > 0:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _extract_sheet_date(value):
    if not value:
        return None
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", str(value))
    if not match:
        return None
    day, month, year = match.groups()
    year = int(year)
    if year < 100:
        year += 2000
    try:
        return datetime(year, int(month), int(day)).date()
    except ValueError:
        return None


def _find_status_columns(target_dates):
    """Находит столбец для каждой нужной даты по строке 18."""
    rows = _google_csv_range(GOOGLE_DATE_ROW_RANGE)
    if not rows:
        raise RuntimeError(f"строка {GOOGLE_DATE_ROW} Google Sheets пустая")

    if not any(_extract_sheet_date(value) for value in rows[0]):
        raise RuntimeError(
            f"в строке {GOOGLE_DATE_ROW} листа «{GOOGLE_SHEET_NAME}» (gid={GOOGLE_SHEET_GID}) "
            "нет ни одной даты — проверь GOOGLE_SHEET_GID: возможно, вкладку удалили "
            "или пересоздали"
        )

    wanted = set(target_dates)
    found = {}
    for index, value in enumerate(rows[0], start=1):
        sheet_date = _extract_sheet_date(value)
        if not sheet_date:
            continue
        key = sheet_date.isoformat()
        # Если дата повторяется, берём первый столбец (как и в JavaScript).
        if key in wanted and key not in found:
            found[key] = _column_number_to_letters(index)
    return found


def map_fleet_to_status_rows(bike_values):
    """Сопоставляет номера велосипедов из столбца B со строками статусов.

    bike_values — значения ячеек B20, B21, ... по порядку.
    Возвращает (список (номер, строка_статуса), режим).

    Основной режим «по строкам»: если номера стоят ровно через каждые
    GOOGLE_STATUS_STEP строк, строка статуса = строка номера + смещение.
    Тогда велосипед с нераспознанным или пустым названием НЕ сдвигает
    статусы всех следующих велосипедов (это была ошибка V10.5.9).

    Если раскладка другая — прежний режим «по порядку»
    (22 + индекс * 3), как в V10.5.9.
    """
    entries = []
    seen = set()
    for index, value in enumerate(bike_values):
        number = normalize_bike_number((value or "").strip())
        if not number or number in seen:
            continue
        seen.add(number)
        entries.append((number, GOOGLE_FIRST_ROW + index))

    if not entries:
        return [], "empty"

    first_row = entries[0][1]
    on_grid = all(
        (row - first_row) % GOOGLE_STATUS_STEP == 0 for _, row in entries
    )
    if on_grid:
        offset = GOOGLE_STATUS_FIRST_ROW - first_row
        return [(number, row + offset) for number, row in entries], "rows"

    return [
        (number, GOOGLE_STATUS_FIRST_ROW + i * GOOGLE_STATUS_STEP)
        for i, (number, _) in enumerate(entries)
    ], "order"


def _load_statuses_for_column(status_column, fleet_map):
    status_rows = _google_csv_range(
        f"{status_column}{GOOGLE_FIRST_ROW}:{status_column}{GOOGLE_LAST_ROW}"
    )
    result = {}
    for number, sheet_row in fleet_map:
        index = sheet_row - GOOGLE_FIRST_ROW
        if index < 0 or index >= len(status_rows):
            continue
        row = status_rows[index]
        status = row[0].strip() if row and row[0] else ""
        if is_ignored_status(status):
            # Пустой статус не подменяем выдуманным значением.
            continue
        result[number] = {"text": status, "color": rental_status_color(status)}
    return result


def load_google_rental_status_history(target_dates):
    """Historical Fleet: {номер: {YYYY-MM-DD: {text, color}}}.

    Ошибка одной даты больше не обнуляет всю историю: каждая дата
    загружается отдельно (параллельно, с повторами).
    """
    history = {}

    try:
        print(f"Google Sheets V{VERSION}: загружаю Historical Fleet без кэша...")

        target_dates = sorted(set(target_dates))
        columns = _find_status_columns(target_dates)
        bike_rows = _google_csv_range(GOOGLE_BIKE_RANGE)
        fleet_map, mode = map_fleet_to_status_rows(
            [row[0] if row else "" for row in bike_rows]
        )
        for number, _ in fleet_map:
            history.setdefault(number, {})

        print("Google Sheets: велосипедов найдено динамически:", len(fleet_map))
        if mode == "order":
            print(
                "  ⚠️ Номера в столбце B стоят не через каждые "
                f"{GOOGLE_STATUS_STEP} строки — статусы сопоставлены по порядку."
            )
        print(
            "Google Sheets: дат маршрутов:", len(target_dates),
            "• дат найдено в таблице:", len(columns),
        )

        missing_dates = [d for d in target_dates if d not in columns]
        if missing_dates:
            print("Google Sheets: нет столбцов для дат:", ", ".join(missing_dates))

        if not fleet_map or not columns:
            return history

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=GOOGLE_PARALLEL_REQUESTS
        ) as pool:
            futures = {
                pool.submit(_load_statuses_for_column, column, fleet_map): date_key
                for date_key, column in columns.items()
            }
            results = {}
            for future in concurrent.futures.as_completed(futures):
                date_key = futures[future]
                try:
                    results[date_key] = future.result()
                except Exception as error:
                    print(f"  ⚠️ {date_key} → {columns[date_key]}: ошибка загрузки: {error}")

        for date_key in sorted(results):
            statuses = results[date_key]
            for number, info in statuses.items():
                history.setdefault(number, {})[date_key] = info
            print(
                "  ✓", date_key, "→", columns[date_key],
                "• записей парка:", len(statuses),
            )

    except Exception as error:
        print("⚠️ Google Sheets недоступен:", error)
        print("⚠️ Карта будет создана без истории Historical Fleet.")

    return history


# ============================================================
# ИДЕНТИФИКАЦИЯ AIRTAG ПО ПОСТОЯННОМУ ID
# ============================================================

FINDMY_CACHE_FILES = [
    os.path.expanduser("~/Library/Caches/com.apple.findmy.fmipcore/Items.data"),
    os.path.expanduser("~/Library/Caches/com.apple.findmy.fmipcore/Devices.data"),
]

IDENTITY_KEYS = [
    "deviceDiscoveryId",
    "id",
    "serialNumber",
    "identifier",
    "prsId",
    "baUUID",
]

BIKE_NAME_PREFIX = "Велосипед"


def clean_value(value):
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    if value.upper() in {"NULL", "NONE", "N/A", "UNKNOWN"}:
        return None
    return value


def identity_values(record):
    values = []
    for key in IDENTITY_KEYS:
        value = clean_value(record.get(key))
        if value:
            values.append(key + ":" + value)
    return values


# ============================================================
# ТЕКУЩИЙ СПИСОК FIND MY
# ============================================================

def read_current_findmy_bikes():
    current = {}
    aliases = {}
    cache_read_ok = False

    for filepath in FINDMY_CACHE_FILES:
        if not os.path.exists(filepath):
            continue
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            # С macOS 14.4 кэш Find My зашифрован и не читается как JSON.
            print(
                "ℹ️ Кэш Find My не читается как JSON (вероятно, зашифрован):",
                os.path.basename(filepath),
            )
            continue

        if not isinstance(raw, list):
            continue

        cache_read_ok = True

        for item in raw:
            if not isinstance(item, dict):
                continue
            name = clean_value(item.get("name"))
            if not name or not name.startswith(BIKE_NAME_PREFIX):
                continue
            identities = identity_values(item)
            if not identities:
                continue
            canonical = identities[0]
            current[canonical] = {"name": name, "identities": identities}
            for identity in identities:
                aliases[identity] = canonical

    return current, aliases, cache_read_ok


# ============================================================
# ЧТЕНИЕ ВСЕЙ ИСТОРИИ CSV
# ============================================================

def _parse_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def read_history_rows(log_dir):
    rows = []
    files = sorted(glob.glob(os.path.join(log_dir, "*", "*.csv")))

    print()
    print("CSV файлов найдено:", len(files), "в", os.path.abspath(log_dir))
    print()

    skipped = 0

    for filepath in files:
        try:
            with open(filepath, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f, delimiter=","):
                    name = clean_value(row.get("name"))
                    if not name or not name.startswith(BIKE_NAME_PREFIX):
                        continue

                    lat = _parse_float(row.get("location|latitude"))
                    lon = _parse_float(row.get("location|longitude"))

                    if (
                        lat is None or lon is None
                        or not (-90 <= lat <= 90 and -180 <= lon <= 180)
                        # 0,0 — «нет координаты», а не точка в Гвинейском заливе.
                        or (lat == 0 and lon == 0)
                    ):
                        skipped += 1
                        continue

                    rows.append({
                        "name": name,
                        "identities": identity_values(row),
                        "lat": lat,
                        "lon": lon,
                        "accuracy": _parse_float(row.get("location|horizontalAccuracy")),
                        "battery_status": clean_value(row.get("batteryStatus")),
                        "battery_level": clean_value(row.get("batteryLevel")),
                        "datetime": timestamp_to_datetime(row.get("location|timeStamp")),
                    })
        except Exception as error:
            print("Ошибка чтения:", filepath)
            print(error)

    if skipped:
        print("Пропущено строк без корректных координат:", skipped)

    return rows


# ============================================================
# ОБЪЕДИНЯЕМ СТАРЫЕ И НОВЫЕ ИМЕНА
# ============================================================

_EMPTY_DATETIME = datetime.min.replace(tzinfo=timezone.utc)


def _dedupe_points(points):
    """Удаляет повторы одной и той же координаты.

    Логгер Find My пишет строку каждый запуск, даже если AirTag не
    присылал новую позицию, поэтому в CSV много точных дублей.
    Они раздували HTML и счётчик «Точек истории».
    """
    seen = set()
    result = []
    for point in points:
        dt = point["datetime"]
        key = (dt.timestamp() if dt else None, point["lat"], point["lon"])
        if key in seen:
            continue
        seen.add(key)
        result.append(point)
    return result


def build_bikes(log_dir):
    current_bikes, current_identity_aliases, cache_read_ok = read_current_findmy_bikes()
    history_rows = read_history_rows(log_dir)

    # Любое известное ID -> один постоянный canonical ID.
    # Сначала актуальные ID из Find My, затем алиасы из истории.
    id_to_canonical = dict(current_identity_aliases)
    name_to_canonical = {}

    # Строки обрабатываем в хронологическом порядке, чтобы «последнее»
    # имя действительно было последним по времени, а не по порядку файлов.
    history_rows.sort(key=lambda r: r["datetime"] or _EMPTY_DATETIME)

    # Первый проход: строки, где есть ID.
    for row in history_rows:
        identities = row["identities"]
        if not identities:
            continue
        canonical = next(
            (id_to_canonical[i] for i in identities if i in id_to_canonical),
            identities[0],
        )
        for identity in identities:
            id_to_canonical[identity] = canonical
        # Старое название становится алиасом этого AirTag.
        name_to_canonical[row["name"]] = canonical

    # Актуальные имена имеют приоритет.
    for canonical, info in current_bikes.items():
        name_to_canonical[info["name"]] = canonical
        for identity in info["identities"]:
            id_to_canonical[identity] = canonical

    bikes = {}

    for row in history_rows:
        canonical = next(
            (id_to_canonical[i] for i in row["identities"] if i in id_to_canonical),
            None,
        )
        # Старые CSV без ID присоединяем по имени, если оно уже
        # встречалось у строки с постоянным ID.
        if canonical is None:
            canonical = name_to_canonical.get(row["name"])
        # Совсем старые данные без ID — отдельная историческая сущность.
        if canonical is None:
            canonical = "legacy-name:" + row["name"]

        bike = bikes.setdefault(canonical, {
            "historical_names": set(),
            "points": [],
            "latest_name": None,
            "latest_name_dt": _EMPTY_DATETIME,
            "battery": None,
        })
        bike["historical_names"].add(row["name"])
        bike["points"].append({
            "lat": row["lat"],
            "lon": row["lon"],
            "accuracy": row["accuracy"],
            "datetime": row["datetime"],
        })
        row_dt = row["datetime"] or _EMPTY_DATETIME
        if bike["latest_name"] is None or row_dt >= bike["latest_name_dt"]:
            bike["latest_name"] = row["name"]
            bike["latest_name_dt"] = row_dt
            bike["battery"] = {
                "status": row["battery_status"],
                "level": row["battery_level"],
            }

    for bike in bikes.values():
        bike["points"].sort(key=lambda p: p["datetime"] or _EMPTY_DATETIME)
        bike["points"] = _dedupe_points(bike["points"])

    # --------------------------------------------------------
    # ACTIVE FILTER
    # Если кэш Find My прочитан — показываем только AirTag, которые
    # СЕЙЧАС существуют. Иначе ничего не скрываем (безопасный fallback).
    # --------------------------------------------------------

    result = {}

    if cache_read_ok and current_bikes:
        for current_id, current_info in current_bikes.items():
            canonical = id_to_canonical.get(current_id, current_id)
            history = bikes.get(canonical)
            if history is None or not history["points"]:
                # Устройство есть в Find My, но ещё без координат.
                continue
            result[canonical] = {
                "name": current_info["name"],
                "historical_names": history["historical_names"],
                "points": history["points"],
                "battery": history["battery"],
            }

        print("Активных велосипедов в Find My:", len(current_bikes))
        print("Скрыто старых/удалённых исторических записей:", max(0, len(bikes) - len(result)))

    else:
        print("⚠️ Не удалось получить актуальный список Find My.")
        print("⚠️ Временно показываю всю историю.")

        for canonical, history in bikes.items():
            if not history["points"]:
                continue
            result[canonical] = {
                # Последнее по времени имя из истории.
                "name": history["latest_name"] or sorted(history["historical_names"])[-1],
                "historical_names": history["historical_names"],
                "points": history["points"],
                "battery": history["battery"],
            }

    return result


# ============================================================
# ДАННЫЕ ДЛЯ JAVASCRIPT
# ============================================================

def distinct_route_color(index):
    """Цвет маршрута по номеру велосипеда в списке.

    Раньше цвет брался из палитры в 20 цветов по хэшу ID: при десятках
    велосипедов совпадения неизбежны, а в самой палитре было 6 похожих
    синих. Теперь оттенки идут через «золотой угол» (137.5°) — соседние
    велосипеды получают максимально разные цвета, повторов нет.
    """
    hue = (index * 137.508) % 360 / 360
    lightness = (0.42, 0.32, 0.52)[index % 3]
    saturation = 0.85
    r, g, b = colorsys.hls_to_rgb(hue, lightness, saturation)
    return "#{:02X}{:02X}{:02X}".format(round(r * 255), round(g * 255), round(b * 255))


def collect_route_dates(bikes):
    dates = set()
    for bike in bikes.values():
        for point in bike["points"]:
            if point["datetime"] is not None:
                dates.add(point["datetime"].astimezone().date().isoformat())
    return dates


def build_bike_data(bikes, rental_status_history, today_key):
    bike_data = []

    for color_index, canonical in enumerate(sorted(bikes)):
        bike = bikes[canonical]
        name = bike["name"]
        points = bike["points"]
        if not points:
            continue

        last = points[-1]
        freshness = get_freshness(last["datetime"])

        route = [
            [
                point["lat"],
                point["lon"],
                int(point["datetime"].timestamp() * 1000) if point["datetime"] else None,
            ]
            for point in points
        ]

        short_name = name.replace(BIKE_NAME_PREFIX, "").strip()
        if len(short_name) > 25:
            short_name = short_name[:25] + "…"

        # Порядок — по постоянному ID, поэтому цвет стабилен между запусками,
        # пока не добавят или не удалят велосипед.
        route_color = distinct_route_color(color_index)

        status_history = rental_status_history.get(normalize_bike_number(name), {})
        today_status = status_history.get(today_key, {})

        bike_data.append({
            "id": "bike_" + hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12],
            "identity": canonical,
            "name": name,
            "short_name": short_name,
            "historical_names": sorted(bike["historical_names"]),
            "lat": last["lat"],
            "lon": last["lon"],
            "route": route,
            "last_update": format_datetime(last["datetime"]),
            "accuracy": (
                f"{last['accuracy']:.1f} м" if last["accuracy"] is not None else "неизвестно"
            ),
            "points": len(points),
            "color": freshness["color"],
            "status": freshness["status"],
            "rental_status_history": status_history,
            "rental_status": today_status.get("text", DEFAULT_RENTAL_STATUS),
            "rental_status_color": today_status.get("color", COLOR_UNKNOWN),
            "routeColor": route_color,
            "battery": bike.get("battery"),
        })

    return bike_data


def to_script_json(value):
    """JSON, безопасный для вставки внутрь <script>.

    Статусы приходят из Google Sheets, т.е. это внешние данные. Строка
    вроде «</script><script>...» в ячейке ломала бы страницу или
    выполняла чужой код. Экранируем <, >, & и разделители строк JS.
    """
    text = json.dumps(value, ensure_ascii=False)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def load_maptiler_key():
    key = os.environ.get("MAPTILER_KEY", "").strip()
    if key:
        return key
    for key_file in (
        os.path.expanduser("~/FindMyHistory/.maptiler_key"),
        os.path.join(script_dir(), ".maptiler_key"),
    ):
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                key = f.read().strip()
        except OSError:
            continue
        if key:
            return key
    return ""


STATUS_SNAPSHOT_FILE = "bike_status.json"


def build_status_snapshot(bike_data, today_key):
    """JSON со списком велосипедов для telegram_bot.py."""
    bikes = []
    for bike in bike_data:
        last_ts = bike["route"][-1][2] if bike["route"] else None
        bikes.append({
            "id": bike["id"],
            "name": bike["name"],
            "number": normalize_bike_number(bike["name"]),
            "lat": bike["lat"],
            "lon": bike["lon"],
            "last_ts_ms": last_ts,
            "last_update": bike["last_update"],
            "accuracy": bike["accuracy"],
            "points": bike["points"],
            "rental_status": bike["rental_status"],
            "rental_status_color": bike["rental_status_color"],
            "historical_names": bike["historical_names"],
            "battery": bike.get("battery"),
        })
    return json.dumps({
        "version": VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date": today_key,
        "bikes": sorted(bikes, key=lambda b: b["name"]),
    }, ensure_ascii=False, indent=1)


def write_file_atomically(path, content):
    """Пишем во временный файл и подменяем: открытая в браузере карта
    никогда не увидит наполовину записанный HTML."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=os.path.splitext(path)[1], dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp_path, 0o644)  # mkstemp создаёт 0600
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ============================================================
# SIDEBAR
# ============================================================

SIDEBAR_HTML = """
<div id="bike-sidebar">

    <div class="sidebar-header" id="sidebar-header">
        <button id="sidebar-toggle" type="button" aria-label="Свернуть или развернуть список">▾</button>
        <div class="sidebar-title">
            🚲 Велосипеды
        </div>

        <div class="bike-count">
            Всего:
            <span id="bike-count">0</span>
        </div>
    </div>

    <div class="search-container">
        <input
            id="bike-search"
            type="search"
            autocomplete="off"
            placeholder="🔎 Поиск велосипеда или статуса..."
        >
    </div>

    <div class="time-filter">
        <div class="time-filter-title">📅 История маршрута</div>

        <label for="filter-date">Дата</label>
        <input id="filter-date" type="date">

        <div class="time-row">
            <div>
                <label for="filter-from">С</label>
                <input id="filter-from" type="time" value="00:00">
            </div>
            <div>
                <label for="filter-to">До</label>
                <input id="filter-to" type="time" value="23:59">
            </div>
        </div>

        <div class="time-filter-buttons">
            <button id="apply-time-filter" type="button">Показать</button>
            <button id="today-filter" type="button">Сегодня</button>
            <button id="all-time-filter" type="button">Стереть фильтры</button>
        </div>

        <div id="filter-status">Загрузка...</div>
        <div id="sheet-status"></div>
    </div>

    <div class="sidebar-buttons">

        <button id="show-all" type="button">
            Показать все
        </button>

        <button id="hide-all" type="button">
            Скрыть маршруты
        </button>

        <button id="fit-all" type="button">
            ⛶ Все велосипеды
        </button>

        <button id="toggle-base-map" type="button">
            🗺 Фон карты: ВКЛ
        </button>

    </div>

    <div class="legend" id="airtag-legend"></div>

    <div id="bike-list"></div>

    <div class="sidebar-footer">
        Карта собрана: __BUILD_TIME__ • V__VERSION__
    </div>

</div>
"""


# ============================================================
# CSS
# ============================================================

CSS = """
<style>

/* V9.2 PERFORMANCE */
.map-is-zooming .leaflet-marker-icon > div > div:first-child {
    box-shadow: none !important;
}

.map-is-zooming .leaflet-tooltip,
.map-is-zooming .leaflet-popup {
    display: none !important;
}

#bike-sidebar {
    position: fixed;
    top: 10px;
    left: 10px;
    width: 340px;
    height: calc(100vh - 20px);
    max-height: calc(100vh - 20px);
    background: white;
    z-index: 999999;
    border-radius: 10px;
    box-shadow: 0 3px 15px rgba(0,0,0,0.25);
    overflow: hidden;
    font-family: Arial, sans-serif;

    display: flex;
    flex-direction: column;
    box-sizing: border-box;
}

.sidebar-header {
    padding: 15px;
    border-bottom: 1px solid #ddd;
}

.sidebar-title {
    font-size: 21px;
    font-weight: bold;
}

.bike-count {
    margin-top: 4px;
    color: #666;
    font-size: 13px;
}

.search-container {
    padding: 10px;
}

#bike-search {
    width: 100%;
    box-sizing: border-box;
    padding: 10px 12px;
    border: 1px solid #ccc;
    border-radius: 7px;
    font-size: 14px;
    outline: none;
}

#bike-search:focus {
    border-color: #777;
}

.time-filter {
    padding: 10px;
    border-top: 1px solid #eee;
    border-bottom: 1px solid #eee;
    background: #fafafa;
}

.time-filter-title {
    font-size: 13px;
    font-weight: bold;
    margin-bottom: 8px;
}

.time-filter label {
    display: block;
    font-size: 10px;
    color: #666;
    margin-bottom: 3px;
}

.time-filter input {
    width: 100%;
    box-sizing: border-box;
    padding: 6px;
    border: 1px solid #ccc;
    border-radius: 5px;
    font-size: 12px;
    background: white;
}

.time-row {
    display: flex;
    gap: 7px;
    margin-top: 7px;
}

.time-row > div {
    flex: 1;
}

.time-filter-buttons {
    display: flex;
    gap: 5px;
    margin-top: 8px;
}

.time-filter-buttons button {
    flex: 1;
    padding: 7px 3px;
    border: 1px solid #ccc;
    background: #f7f7f7;
    border-radius: 5px;
    cursor: pointer;
    font-size: 10px;
}

.time-filter-buttons button:hover {
    background: #e5e5e5;
}

#filter-status {
    margin-top: 7px;
    font-size: 10px;
    color: #666;
}

.sidebar-buttons {
    display: flex;
    gap: 6px;
    padding: 0 10px 10px 10px;
}

.sidebar-buttons button {
    flex: 1;
    padding: 9px 4px;
    border: 1px solid #ccc;
    background: #f7f7f7;
    border-radius: 6px;
    cursor: pointer;
    font-size: 12px;
}

.sidebar-buttons button:hover {
    background: #e5e5e5;
}

.legend {
    padding: 7px 12px;
    border-top: 1px solid #eee;
    border-bottom: 1px solid #eee;
    font-size: 11px;
    color: #555;
}

.legend div {
    margin: 3px 0;
}

.legend-dot {
    display: inline-block;
    width: 9px;
    height: 9px;
    border-radius: 50%;
    margin-right: 5px;
}

.legend-dot.fresh {
    background: #2ecc71;
}

.legend-dot.medium {
    background: #f39c12;
}

.legend-dot.old {
    background: #e74c3c;
}

#bike-list {
    flex: 1 1 auto;
    min-height: 0;
    overflow-y: auto;
    overflow-x: hidden;
    padding-bottom: 18px;
    box-sizing: border-box;
    -webkit-overflow-scrolling: touch;
}

#bike-list .bike-card:last-child {
    margin-bottom: 8px;
}

.bike-card {
    padding: 11px;
    border-bottom: 1px solid #eee;
    cursor: pointer;
    user-select: none;
}

.bike-card:hover {
    background: #f5f5f5;
}

.bike-card.hidden {
    display: none;
}

.bike-card.selected {
    background: #eeeeee;
}

.bike-top {
    display: flex;
    align-items: center;
    gap: 7px;
}

.status-dot {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    flex-shrink: 0;
}

.bike-name {
    font-weight: bold;
    font-size: 14px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}

.bike-info {
    margin-top: 6px;
    margin-left: 17px;
    font-size: 11px;
    line-height: 1.5;
    color: #666;
}

.rental-status-badge {
    display: inline-block;
    margin-top: 7px;
    margin-left: 17px;
    max-width: calc(100% - 28px);
    padding: 5px 8px;
    border-radius: 6px;
    color: white;
    font-size: 11px;
    font-weight: bold;
    line-height: 1.25;
    box-sizing: border-box;
}

.route-control {
    margin-top: 7px;
    margin-left: 17px;
    font-size: 12px;
    color: #333;
}

.route-control input {
    cursor: pointer;
}
#sheet-status {
    margin-top: 3px;
    font-size: 10px;
    color: #888;
}

.sidebar-footer {
    flex: 0 0 auto;
    padding: 6px 12px;
    border-top: 1px solid #eee;
    font-size: 10px;
    color: #999;
}

.empty-list {
    padding: 14px;
    font-size: 12px;
    color: #888;
}

/* Узкие экраны (телефон): боковая панель не закрывает всю карту. */
#sidebar-toggle {
    display: none;
}

/* Телефон (в том числе карта внутри Telegram): панель внизу, сворачивается.
   Вся панель прокручивается целиком — иначе список велосипедов не помещался. */
@media (max-width: 600px) {
    #bike-sidebar {
        width: calc(100vw - 16px);
        left: 8px;
        height: auto;
        max-height: 62vh;
        top: auto;
        bottom: calc(8px + env(safe-area-inset-bottom, 0px));
        overflow-y: auto;
        -webkit-overflow-scrolling: touch;
    }
    #bike-list {
        flex: none;
        overflow: visible;
    }
    .sidebar-header {
        position: relative;
        padding: 10px 50px 10px 14px;
        cursor: pointer;
    }
    .sidebar-title {
        font-size: 18px;
    }
    #sidebar-toggle {
        display: block;
        position: absolute;
        right: 8px;
        top: 50%;
        transform: translateY(-50%);
        width: 36px;
        height: 36px;
        border: 1px solid #ccc;
        border-radius: 50%;
        background: #f7f7f7;
        font-size: 18px;
        cursor: pointer;
    }
    #bike-sidebar.collapsed > :not(.sidebar-header) {
        display: none;
    }
    #bike-sidebar.collapsed .sidebar-header {
        border-bottom: none;
    }
    #bike-sidebar.collapsed #sidebar-toggle {
        transform: translateY(-50%) rotate(180deg);
    }
    .sidebar-buttons button {
        font-size: 11px;
    }
}

</style>
"""


# ============================================================
# JAVASCRIPT
#
# Обычная строка (не f-string): фигурные скобки JavaScript не
# конфликтуют с Python. Данные подставляются через replace().
# ============================================================

JS = r"""
<script>

(function() {

    "use strict";

    var CONFIG = __CONFIG__;
    var bikes = __BIKE_DATA__;
    var bikeMap = null;

    var COLOR_FRESH = CONFIG.colors.fresh;
    var COLOR_MEDIUM = CONFIG.colors.medium;
    var COLOR_OLD = CONFIG.colors.old;
    var COLOR_UNKNOWN = CONFIG.colors.unknown;

    var markers = {};
    var routes = {};
    var routeStartMarkers = {};   // маркер первой точки маршрута
    var routeHasPoints = {};      // есть ли точки маршрута в текущем фильтре
    var bikesById = {};
    var cardsById = {};

    var baseMapLayer = null;
    var baseMapEnabled = true;

    var rentalRefreshInProgress = false;
    var rentalRefreshQueued = false;
    var currentTodayKey = null;

    bikes.forEach(function(bike) { bikesById[bike.id] = bike; });


    // ========================================================
    // УТИЛИТЫ
    // ========================================================

    function escapeHTML(text) {
        return String(text === null || text === undefined ? "" : text)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    // Цвет попадает в атрибут style — пропускаем только #rgb/#rrggbb.
    function safeColor(color, fallback) {
        return /^#[0-9a-fA-F]{3,8}$/.test(String(color || "")) ? color : (fallback || COLOR_UNKNOWN);
    }

    function localDateString(date) {
        var year = date.getFullYear();
        var month = String(date.getMonth() + 1).padStart(2, "0");
        var day = String(date.getDate()).padStart(2, "0");
        return year + "-" + month + "-" + day;
    }

    function setText(id, text) {
        var el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function nowTime() {
        var d = new Date();
        return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    }


    // ========================================================
    // GOOGLE SHEETS — АВТООБНОВЛЕНИЕ СТАТУСОВ АРЕНДЫ
    // При открытии страницы, каждые 5 минут и при смене даты.
    // ========================================================

    function normalizeBikeNumberJS(value) {
        if (value === null || value === undefined) return null;
        var text = String(value).toUpperCase().trim().replace(/№/g, "#");
        text = text.replace(/ВЕЛОСИПЕД/g, " ").replace(/EAHORA/g, " ");
        text = text.replace(/\bHM\s+(?=\d{3,6}\b)/g, "HM");
        var match = text.match(/#\s*([A-Z0-9]+)/);
        if (match) return match[1];
        match = text.match(/\b(20SY[A-Z0-9]*|HM\d{3,6}|HM|\d{3,6})\b/);
        return match ? match[1] : null;
    }

    function rentalStatusColorJS(status) {
        var text = String(status || "").trim().toLowerCase();
        if (text.indexOf("в гараже") === 0) return "#7f8c8d";
        if (text.indexOf("на ремонте") === 0) return "#3498db";
        if (text.indexOf("в аренде") === 0) return "#2ecc71";
        return "#7f8c8d";
    }

    function isIgnoredStatus(status) {
        return !status || status === "-1" || status.toLowerCase().indexOf("№ дог") === 0;
    }

    function gvizCellValue(cell) {
        if (!cell) return "";
        if (cell.f !== undefined && cell.f !== null && String(cell.f).trim() !== "") return String(cell.f).trim();
        if (cell.v !== undefined && cell.v !== null) return String(cell.v).trim();
        return "";
    }

    function gvizRows(range, callback) {
        var callbackName = "__fmhGviz_" + Date.now() + "_" + Math.floor(Math.random() * 1000000);
        var script = document.createElement("script");
        var finished = false;
        var timeout = window.setTimeout(function() {
            console.warn("Google Sheets: истекло время ожидания диапазона", range);
            finish([]);
        }, CONFIG.sheet.timeoutMs);

        function finish(rows) {
            if (finished) return;
            finished = true;
            window.clearTimeout(timeout);
            if (script.parentNode) script.parentNode.removeChild(script);
            // Поздний ответ после таймаута не должен падать с ReferenceError.
            window[callbackName] = function() {};
            window.setTimeout(function() {
                try { delete window[callbackName]; } catch (e) { window[callbackName] = undefined; }
            }, 60000);
            try {
                if (typeof callback === "function") callback(rows || []);
            } catch (error) {
                console.error("Google Sheets: ошибка обработки ответа", range, error);
            }
        }

        window[callbackName] = function(response) {
            if (finished) return;
            if (!response || response.status !== "ok" || !response.table) {
                console.warn("Google Sheets: неверный ответ для диапазона", range, response);
                finish([]);
                return;
            }
            finish(response.table.rows || []);
        };

        var params = new URLSearchParams();
        params.set("tqx", "out:json;responseHandler:" + callbackName);
        params.set("gid", CONFIG.sheet.gid);
        params.set("range", range);
        // headers=0: иначе Google может принять строку данных за заголовок,
        // и rows окажется пустым или сдвинутым.
        params.set("headers", "0");
        params.set("_ts", String(Date.now()));
        script.onerror = function() {
            console.warn("Google Sheets: не удалось загрузить диапазон", range);
            finish([]);
        };
        script.src = "https://docs.google.com/spreadsheets/d/" + encodeURIComponent(CONFIG.sheet.id) + "/gviz/tq?" + params.toString();
        document.head.appendChild(script);
    }

    function columnNumberToLettersJS(number) {
        var letters = "";
        while (number > 0) {
            var remainder = (number - 1) % 26;
            letters = String.fromCharCode(65 + remainder) + letters;
            number = Math.floor((number - 1) / 26);
        }
        return letters;
    }

    function findGoogleColumnForDate(dateValue, callback) {
        // Читаем только строку с датами.
        gvizRows(CONFIG.sheet.dateRowRange, function(rows) {
            var values = rows.length && rows[0] && rows[0].c ? rows[0].c : [];
            var found = null;
            for (var i = 0; i < values.length; i++) {
                var value = gvizCellValue(values[i]);
                var key = null;
                var match = value.match(/(\d{1,2})\.(\d{1,2})\.(\d{2,4})/);
                if (match) {
                    var year = Number(match[3]);
                    if (year < 100) year += 2000;
                    key = year + "-" + String(Number(match[2])).padStart(2, "0") + "-" + String(Number(match[1])).padStart(2, "0");
                } else {
                    match = value.match(/Date\((\d{4}),(\d{1,2}),(\d{1,2})\)/);
                    if (match) key = match[1] + "-" + String(Number(match[2]) + 1).padStart(2, "0") + "-" + String(Number(match[3])).padStart(2, "0");
                }
                if (key === dateValue) { found = columnNumberToLettersJS(i + 1); break; }
            }
            callback(found);
        });
    }

    // Та же логика, что map_fleet_to_status_rows() в Python.
    function mapFleetToStatusRows(bikeValues) {
        var entries = [];
        var seen = {};
        bikeValues.forEach(function(value, index) {
            var number = normalizeBikeNumberJS(value);
            if (!number || seen[number]) return;
            seen[number] = true;
            entries.push({ number: number, row: CONFIG.sheet.firstRow + index });
        });
        if (!entries.length) return [];

        var firstRow = entries[0].row;
        var step = CONFIG.sheet.statusStep;
        var onGrid = entries.every(function(e) { return (e.row - firstRow) % step === 0; });
        var offset = CONFIG.sheet.statusFirstRow - firstRow;

        return entries.map(function(e, i) {
            return {
                number: e.number,
                statusRow: onGrid ? e.row + offset : CONFIG.sheet.statusFirstRow + i * step
            };
        });
    }

    // Выполняет задачи с ограничением параллельности,
    // чтобы не открывать десятки запросов к Google одновременно.
    function runLimited(items, limit, worker, done) {
        var index = 0;
        var active = 0;
        var finished = 0;
        if (!items.length) { done(); return; }
        function next() {
            while (active < limit && index < items.length) {
                (function(item) {
                    active++;
                    worker(item, function() {
                        active--;
                        finished++;
                        if (finished === items.length) done();
                        else next();
                    });
                })(items[index++]);
            }
        }
        next();
    }

    function refreshRentalStatusesFromGoogleSheets() {
        var dateInput = document.getElementById("filter-date");
        if (!dateInput || !dateInput.value) return;

        // Если обновление уже идёт (например, пользователь сменил дату),
        // запоминаем запрос и повторяем после завершения текущего.
        if (rentalRefreshInProgress) {
            rentalRefreshQueued = true;
            return;
        }

        var dateValue = dateInput.value;
        rentalRefreshInProgress = true;
        setText("sheet-status", "Google Sheets: обновляю статусы...");

        function done(message) {
            rentalRefreshInProgress = false;
            if (message) setText("sheet-status", message);
            if (rentalRefreshQueued) {
                rentalRefreshQueued = false;
                refreshRentalStatusesFromGoogleSheets();
            }
        }

        try {
            findGoogleColumnForDate(dateValue, function(statusColumn) {
                if (!statusColumn) {
                    console.warn("Google Sheets: дата не найдена в строке " + CONFIG.sheet.dateRow + ":", dateValue);
                    done("Google Sheets: нет столбца для " + dateValue.split("-").reverse().join("."));
                    return;
                }

                gvizRows(CONFIG.sheet.bikeRange, function(bikeRows) {
                    var bikeValues = bikeRows.map(function(row) {
                        return row && row.c ? gvizCellValue(row.c[0]) : "";
                    });
                    var fleet = mapFleetToStatusRows(bikeValues);

                    if (!fleet.length) {
                        console.warn("Google Sheets: в " + CONFIG.sheet.bikeRange + " не найдено номеров велосипедов; прежние статусы сохранены.");
                        done("Google Sheets: список велосипедов не получен");
                        return;
                    }

                    // Статусы запрашиваем отдельными ячейками: так пустые строки
                    // и смешанные типы данных в столбце не сдвигают индексы.
                    var fetchedStatuses = {};
                    runLimited(fleet, CONFIG.sheet.parallel, function(entry, next) {
                        var cell = statusColumn + entry.statusRow;
                        gvizRows(cell + ":" + cell, function(rows) {
                            var row = rows && rows.length ? rows[0] : null;
                            var status = row && row.c ? gvizCellValue(row.c[0]) : "";
                            if (!isIgnoredStatus(status)) {
                                fetchedStatuses[entry.number] = {
                                    text: status,
                                    color: rentalStatusColorJS(status)
                                };
                            }
                            next();
                        });
                    }, function() {
                        var loadedCount = 0;
                        bikes.forEach(function(bike) {
                            var number = normalizeBikeNumberJS(bike.name || "");
                            if (!number || !fetchedStatuses[number]) return;
                            if (!bike.rental_status_history) bike.rental_status_history = {};
                            bike.rental_status_history[dateValue] = fetchedStatuses[number];
                            loadedCount++;
                        });

                        // Не затираем уже показанные статусы, если Google вернул пустые ячейки.
                        if (document.getElementById("filter-date").value === dateValue && loadedCount > 0) {
                            applyStatusesForDate(dateValue);
                        }

                        console.log("Google Sheets: автоматическое обновление завершено", {
                            date: dateValue,
                            column: statusColumn,
                            bikesInSheet: fleet.length,
                            statusesLoaded: loadedCount
                        });

                        if (loadedCount === 0) {
                            console.warn("Google Sheets: не найдено непустых статусов; прежние статусы сохранены.", dateValue, statusColumn);
                        }

                        done("Google Sheets: " + loadedCount + " статусов • обновлено в " + nowTime());
                    });
                });
            });
        } catch (error) {
            console.error("Google Sheets: ошибка обновления", error);
            done("Google Sheets: ошибка обновления");
        }
    }


    // ========================================================
    // МАРКЕР — заливка = свежесть AirTag, обводка = статус аренды
    // ========================================================

    function createIcon(bike) {
        var html =
            '<div style="display:flex;flex-direction:column;align-items:center;transform:translate(-50%,-50%);">' +
                '<div style="width:36px;height:36px;' +
                    'background:' + safeColor(bike.color) + ';' +
                    'border:4px solid ' + safeColor(bike.rental_status_color) + ';' +
                    'border-radius:50%;box-shadow:0 2px 8px rgba(0,0,0,0.45);' +
                    'display:flex;align-items:center;justify-content:center;font-size:20px;">' +
                    '🚲' +
                '</div>' +
                '<div style="margin-top:3px;background:white;padding:2px 6px;border-radius:4px;' +
                    'box-shadow:0 1px 5px rgba(0,0,0,0.35);font-family:Arial;font-size:11px;' +
                    'font-weight:bold;white-space:nowrap;">' +
                    escapeHTML(bike.short_name) +
                '</div>' +
            '</div>';

        return L.divIcon({
            html: html,
            iconSize: [1, 1],
            iconAnchor: [0, 0],
            className: ""
        });
    }

    function createPopup(bike) {
        var historical = (bike.historical_names || []).filter(function(n) { return n !== bike.name; });

        return (
            '<div style="font-family:Arial;min-width:250px;">' +
                '<div style="font-size:18px;font-weight:bold;margin-bottom:10px;">🚲 ' + escapeHTML(bike.name) + '</div>' +
                '<div style="display:inline-block;background:' + safeColor(bike.color) + ';color:white;padding:5px 9px;' +
                    'border-radius:6px;font-weight:bold;margin-bottom:10px;">' + escapeHTML(bike.status) + '</div>' +
                '<br>' +
                '<div style="display:inline-block;background:' + safeColor(bike.rental_status_color) + ';color:white;padding:5px 9px;' +
                    'border-radius:6px;font-weight:bold;margin-bottom:10px;">Аренда: ' + escapeHTML(bike.rental_status) + '</div>' +
                '<hr>' +
                '<b>Последняя координата:</b><br>' + escapeHTML(bike.last_update) + '<br><br>' +
                '<b>Точность:</b><br>' + escapeHTML(bike.accuracy) + '<br><br>' +
                '<b>Координаты:</b><br>' + Number(bike.lat).toFixed(7) + ', ' + Number(bike.lon).toFixed(7) + '<br><br>' +
                '<b>Точек истории:</b><br>' + escapeHTML(bike.points) +
                (historical.length
                    ? '<br><br><b>Прежние названия:</b><br>' + historical.map(escapeHTML).join('<br>')
                    : '') +
            '</div>'
        );
    }


    // ========================================================
    // ВИДИМОСТЬ МАРШРУТОВ
    // ========================================================

    function isRouteChecked(id) {
        var card = cardsById[id];
        var checkbox = card ? card.querySelector(".route-checkbox") : null;
        return !!(checkbox && checkbox.checked);
    }

    function showRouteLayers(id) {
        if (routes[id]) routes[id].addTo(bikeMap);
        // Точку старта показываем, только если в фильтре есть точки маршрута.
        if (routeStartMarkers[id]) {
            if (routeHasPoints[id] !== false) routeStartMarkers[id].addTo(bikeMap);
            else bikeMap.removeLayer(routeStartMarkers[id]);
        }
    }

    function hideRouteLayers(id) {
        if (routes[id]) bikeMap.removeLayer(routes[id]);
        if (routeStartMarkers[id]) bikeMap.removeLayer(routeStartMarkers[id]);
    }

    function syncRouteWithCheckbox(id) {
        if (!routes[id]) return;
        if (isRouteChecked(id)) showRouteLayers(id);
        else hideRouteLayers(id);
    }


    // ========================================================
    // СОЗДАНИЕ МАРКЕРОВ И МАРШРУТОВ
    // ========================================================

    function createMapObjects() {
        // Все маршруты рисуются одним Canvas renderer вместо SVG.
        var routeRenderer = L.canvas({ padding: 0.15, tolerance: 8 });

        // Точки старта — в отдельном слое ПОВЕРХ иконок велосипедов.
        // Раньше они рисовались под 36-пиксельными иконками и подписями
        // и в общем виде были не видны; появлялись только при приближении
        // к одному велосипеду.
        if (!bikeMap.getPane("routeStartPane")) {
            bikeMap.createPane("routeStartPane").style.zIndex = 640;
        }
        var startRenderer = L.svg({ pane: "routeStartPane" });

        bikes.forEach(function(bike) {
            var marker = L.marker([bike.lat, bike.lon], {
                icon: createIcon(bike),
                keyboard: false
            });
            marker.bindPopup(createPopup(bike));
            marker.addTo(bikeMap);
            markers[bike.id] = marker;

            if (bike.route && bike.route.length >= 2) {
                var routePoints = bike.route.map(function(point) {
                    return [point[0], point[1]];
                });

                routes[bike.id] = L.polyline(routePoints, {
                    color: safeColor(bike.routeColor, "#0066FF"),
                    weight: 4,
                    opacity: 0.70,
                    interactive: false,
                    bubblingMouseEvents: false,
                    renderer: routeRenderer,
                    smoothFactor: 2.0,
                    noClip: false
                }).addTo(bikeMap);

                // Первая координата маршрута — отдельная точка.
                var startMarker = L.circleMarker(routePoints[0], {
                    pane: "routeStartPane",
                    renderer: startRenderer,
                    radius: 7,
                    // обводка цветом маршрута — видно, чья это точка старта
                    color: safeColor(bike.routeColor, "#ffffff"),
                    weight: 3,
                    fillColor: "#f59e0b",
                    fillOpacity: 1,
                    interactive: true
                });
                startMarker.bindTooltip("Первая координата маршрута: " + escapeHTML(bike.name));
                startMarker.addTo(bikeMap);
                routeStartMarkers[bike.id] = startMarker;
            }
        });
    }


    // ========================================================
    // ОБНОВЛЕНИЕ ВИЗУАЛА ОДНОГО ВЕЛОСИПЕДА
    // (один setIcon/setPopupContent вместо двух на каждый фильтр)
    // ========================================================

    function refreshBikeVisuals(bike) {
        if (markers[bike.id]) {
            markers[bike.id].setIcon(createIcon(bike));
            markers[bike.id].setPopupContent(createPopup(bike));
        }

        var card = cardsById[bike.id];
        if (!card) return;

        var dot = card.querySelector(".status-dot");
        if (dot) dot.style.background = safeColor(bike.color);

        var statusEl = card.querySelector(".airtag-status");
        if (statusEl) {
            statusEl.textContent = bike.status;
            statusEl.style.color = safeColor(bike.color);
        }

        var badge = card.querySelector(".rental-status-badge");
        if (badge) {
            badge.style.background = safeColor(bike.rental_status_color);
            badge.textContent = bike.rental_status;
        }

        card.dataset.name = (
            bike.name + " " + (bike.historical_names || []).join(" ") + " " + bike.rental_status
        ).toLowerCase();
    }


    // ========================================================
    // СОСТОЯНИЕ AIRTAG ОТНОСИТЕЛЬНО ВЫБРАННОЙ ДАТЫ
    // ========================================================

    function formatAirTagAge(hours) {
        var totalHours = Math.floor(Math.max(0, hours));
        if (totalHours < 24) return totalHours + " ч";
        return Math.floor(totalHours / 24) + " д " + (totalHours % 24) + " ч";
    }

    function legendRow(color, text) {
        return '<div><span class="legend-dot" style="background:' + color + '"></span>' + text + '</div>';
    }

    function updateAirTagLegend(isToday) {
        var legend = document.getElementById("airtag-legend");
        if (!legend) return;
        legend.innerHTML = isToday
            ? legendRow(COLOR_FRESH, "Данные &lt; 1 часа") +
              legendRow(COLOR_MEDIUM, "Данные 1–24 часа") +
              legendRow(COLOR_OLD, "Данные &gt; 24 часов")
            : legendRow(COLOR_FRESH, "Данные ≤ 24 часов") +
              legendRow(COLOR_OLD, "Данные &gt; 24 часов");
    }

    function computeAirTagFreshness(bike, referenceMs, isToday) {
        var latestPointMs = null;
        bike.route.forEach(function(point) {
            if (point[2] !== null && point[2] <= referenceMs &&
                (latestPointMs === null || point[2] > latestPointMs)) {
                latestPointMs = point[2];
            }
        });

        if (latestPointMs === null) {
            bike.color = COLOR_OLD;
            bike.status = "Нет данных к выбранной дате";
            return;
        }

        var ageHours = (referenceMs - latestPointMs) / 3600000;
        var age = formatAirTagAge(ageHours);

        if (isToday) {
            if (ageHours < 1) {
                bike.color = COLOR_FRESH;
                bike.status = "Данные < 1 часа • " + age;
            } else if (ageHours <= 24) {
                bike.color = COLOR_MEDIUM;
                bike.status = "Данные 1–24 часа • " + age;
            } else {
                bike.color = COLOR_OLD;
                bike.status = "Нет данных " + age;
            }
        } else if (ageHours <= 24) {
            bike.color = COLOR_FRESH;
            bike.status = "Данные ≤ 24 часов • " + age;
        } else {
            bike.color = COLOR_OLD;
            bike.status = "Нет данных " + age;
        }
    }

    function computeRentalStatus(bike, dateValue) {
        var history = bike.rental_status_history || {};
        var info = history[dateValue] || {
            text: CONFIG.defaultRentalStatus,
            color: COLOR_UNKNOWN
        };
        bike.rental_status = info.text;
        bike.rental_status_color = info.color;
    }

    // Применяет статус аренды и свежесть AirTag для даты одним проходом.
    function applyStatusesForDate(dateValue) {
        var isToday = dateValue === localDateString(new Date());
        var referenceMs = isToday ? Date.now() : new Date(dateValue + "T23:59:59").getTime();

        updateAirTagLegend(isToday);

        bikes.forEach(function(bike) {
            computeRentalStatus(bike, dateValue);
            computeAirTagFreshness(bike, referenceMs, isToday);
            refreshBikeVisuals(bike);
        });
    }


    // ========================================================
    // ФИЛЬТР ДАТЫ И ВРЕМЕНИ
    // ========================================================

    function setFullDay(dateValue) {
        document.getElementById("filter-date").value = dateValue;
        document.getElementById("filter-from").value = "00:00";
        document.getElementById("filter-to").value = "23:59";
    }

    function setTodayFilter() {
        setFullDay(localDateString(new Date()));
        applyTimeFilter();
        refreshRentalStatusesFromGoogleSheets();
    }

    function applyTimeFilter() {
        var dateValue = document.getElementById("filter-date").value;
        var fromValue = document.getElementById("filter-from").value || "00:00";
        var toValue = document.getElementById("filter-to").value || "23:59";

        if (!dateValue) {
            setText("filter-status", "Выберите дату");
            return;
        }

        var start = new Date(dateValue + "T" + fromValue + ":00");
        var end = new Date(dateValue + "T" + toValue + ":59");

        if (isNaN(start.getTime()) || isNaN(end.getTime())) {
            setText("filter-status", "Ошибка: неверная дата или время");
            return;
        }

        if (end < start) {
            setText("filter-status", "Ошибка: время «До» раньше времени «С»");
            return;
        }

        var startMs = start.getTime();
        var endMs = end.getTime();
        var totalPoints = 0;
        var bikesWithRoute = 0;

        bikes.forEach(function(bike) {
            if (!routes[bike.id]) return;

            var filtered = bike.route.filter(function(point) {
                return point[2] !== null && point[2] >= startMs && point[2] <= endMs;
            }).map(function(point) {
                return [point[0], point[1]];
            });

            routes[bike.id].setLatLngs(filtered);
            totalPoints += filtered.length;
            if (filtered.length >= 2) bikesWithRoute++;

            // Точка старта — первая точка ОТФИЛЬТРОВАННОГО маршрута
            // (раньше она всегда стояла на самой первой точке всей истории).
            routeHasPoints[bike.id] = filtered.length > 0;
            if (routeStartMarkers[bike.id]) {
                if (filtered.length) routeStartMarkers[bike.id].setLatLng(filtered[0]);
                if (bikeMap.hasLayer(routes[bike.id])) showRouteLayers(bike.id);
            }
        });

        applyStatusesForDate(dateValue);
        searchBikes();

        setText("filter-status",
            dateValue.split("-").reverse().join(".") +
            "  " + fromValue + "–" + toValue +
            " • точек: " + totalPoints +
            " • маршрутов: " + bikesWithRoute);
    }

    function resetFilters() {
        // «Стереть фильтры»: сегодняшняя дата, полный день, пустой поиск.
        var search = document.getElementById("bike-search");
        if (search) search.value = "";
        setTodayFilter();
    }

    // Страница может быть открыта сутками: следим за сменой дня
    // и обновляем «свежесть» AirTag (она зависит от текущего времени).
    function onMinuteTick() {
        var today = localDateString(new Date());
        var dateInput = document.getElementById("filter-date");
        dateInput.max = today;

        if (currentTodayKey !== today) {
            var wasToday = dateInput.value === currentTodayKey;
            currentTodayKey = today;
            if (wasToday) {
                setFullDay(today);
                applyTimeFilter();
                refreshRentalStatusesFromGoogleSheets();
                return;
            }
        }

        if (dateInput.value === today) {
            applyStatusesForDate(today);
        }
    }


    // ========================================================
    // ВЫБОР ВЕЛОСИПЕДА
    // ========================================================

    function selectBike(id) {
        var bike = bikesById[id];
        if (!bike) return;

        // Показываем на карте только выбранный велосипед:
        // скрываем остальные маркеры и маршруты, не удаляя данные.
        bikes.forEach(function(item) {
            if (item.id === id) {
                if (markers[item.id]) markers[item.id].addTo(bikeMap);
                syncRouteWithCheckbox(item.id);
            } else {
                if (markers[item.id]) bikeMap.removeLayer(markers[item.id]);
                hideRouteLayers(item.id);
            }
        });

        bikeMap.setView([bike.lat, bike.lon], 16, { animate: false });
        if (markers[id]) markers[id].openPopup();

        Object.keys(cardsById).forEach(function(cardId) {
            cardsById[cardId].classList.toggle("selected", cardId === id);
        });
    }


    // ========================================================
    // ПОКАЗАТЬ / СКРЫТЬ ВСЕ
    // ========================================================

    function setAllCheckboxes(checked) {
        document.querySelectorAll(".route-checkbox").forEach(function(checkbox) {
            checkbox.checked = checked;
        });
    }

    function showAllRoutes() {
        // Возвращает на карту все велосипеды и все маршруты.
        bikes.forEach(function(bike) {
            if (markers[bike.id]) markers[bike.id].addTo(bikeMap);
            showRouteLayers(bike.id);
        });
        setAllCheckboxes(true);
    }

    function hideAllRoutes() {
        // Скрываем маршруты и иконки; «Показать все» восстановит отображение.
        bikes.forEach(function(bike) {
            hideRouteLayers(bike.id);
            if (markers[bike.id]) bikeMap.removeLayer(markers[bike.id]);
        });
        setAllCheckboxes(false);
    }

    function fitAllBikes() {
        var bounds = [];

        // Возвращаем все маркеры; маршруты — по состоянию чекбоксов.
        bikes.forEach(function(bike) {
            if (markers[bike.id]) markers[bike.id].addTo(bikeMap);
            syncRouteWithCheckbox(bike.id);
            bounds.push([bike.lat, bike.lon]);
        });

        Object.keys(cardsById).forEach(function(cardId) {
            cardsById[cardId].classList.remove("selected");
        });

        if (bounds.length > 0) {
            bikeMap.fitBounds(bounds, { padding: [50, 50], maxZoom: 14 });
        }
    }


    // ========================================================
    // ПОИСК
    // ========================================================

    function searchBikes() {
        var input = document.getElementById("bike-search");
        var search = input ? input.value.toLowerCase().trim() : "";
        var visible = 0;

        Object.keys(cardsById).forEach(function(id) {
            var card = cardsById[id];
            var match = (card.dataset.name || "").indexOf(search) !== -1;
            card.classList.toggle("hidden", !match);
            if (match) visible++;
        });

        setText("bike-count", search ? visible + " / " + bikes.length : String(bikes.length));
    }


    // ========================================================
    // SIDEBAR
    // ========================================================

    function createSidebar() {
        var list = document.getElementById("bike-list");
        list.innerHTML = "";
        setText("bike-count", String(bikes.length));

        if (!bikes.length) {
            list.innerHTML = '<div class="empty-list">Нет велосипедов с координатами</div>';
            return;
        }

        bikes.forEach(function(bike) {
            var card = document.createElement("div");
            card.className = "bike-card";
            card.dataset.bikeId = bike.id;
            cardsById[bike.id] = card;

            card.addEventListener("click", function(event) {
                if (event.target.closest && event.target.closest(".route-control label")) return;
                // На телефоне сворачиваем список, чтобы был виден выбранный велосипед.
                if (isMobile()) setSidebarCollapsed(true);
                selectBike(bike.id);
            });

            // TOP
            var top = document.createElement("div");
            top.className = "bike-top";

            var dot = document.createElement("span");
            dot.className = "status-dot";

            var name = document.createElement("div");
            name.className = "bike-name";
            name.textContent = bike.name;
            name.title = bike.name;

            top.appendChild(dot);
            top.appendChild(name);

            // INFO — только textContent, без innerHTML с данными.
            var info = document.createElement("div");
            info.className = "bike-info";
            [
                "Последняя точка: " + bike.last_update,
                "Точность: " + bike.accuracy,
                "Точек истории: " + bike.points
            ].forEach(function(line) {
                info.appendChild(document.createTextNode(line));
                info.appendChild(document.createElement("br"));
            });
            info.appendChild(document.createTextNode("Статус: "));
            var statusEl = document.createElement("b");
            statusEl.className = "airtag-status";
            info.appendChild(statusEl);

            // RENTAL STATUS — GOOGLE SHEETS
            var rentalBadge = document.createElement("div");
            rentalBadge.className = "rental-status-badge";

            // ROUTE CONTROL
            var routeControl = document.createElement("div");
            routeControl.className = "route-control";

            if (routes[bike.id]) {
                var label = document.createElement("label");
                var checkbox = document.createElement("input");
                checkbox.type = "checkbox";
                checkbox.className = "route-checkbox";
                checkbox.checked = true;

                checkbox.addEventListener("click", function(event) {
                    event.stopPropagation();
                });

                checkbox.addEventListener("change", function(event) {
                    event.stopPropagation();

                    if (checkbox.checked) {
                        // При включении маршрута показываем только этот велосипед:
                        // его линию, последнюю позицию и точку старта.
                        bikes.forEach(function(otherBike) {
                            if (otherBike.id !== bike.id) {
                                if (markers[otherBike.id]) bikeMap.removeLayer(markers[otherBike.id]);
                                hideRouteLayers(otherBike.id);
                            }
                        });
                        if (markers[bike.id]) markers[bike.id].addTo(bikeMap);
                        showRouteLayers(bike.id);
                        bikeMap.setView([bike.lat, bike.lon], Math.max(bikeMap.getZoom(), 15), { animate: false });
                    } else {
                        hideRouteLayers(bike.id);
                        // Последний маркер оставляем видимым, если велосипед выбран.
                        if (!card.classList.contains("selected") && markers[bike.id]) {
                            bikeMap.removeLayer(markers[bike.id]);
                        }
                    }
                });

                label.appendChild(checkbox);
                label.appendChild(document.createTextNode(" Показывать маршрут"));
                routeControl.appendChild(label);
            } else {
                routeControl.textContent = "История: 1 точка";
            }

            card.appendChild(top);
            card.appendChild(info);
            card.appendChild(rentalBadge);
            card.appendChild(routeControl);
            list.appendChild(card);

            refreshBikeVisuals(bike);
        });
    }


    // ========================================================
    // ФОН КАРТЫ (диагностический переключатель)
    // ========================================================

    function updateBaseMapButton() {
        var button = document.getElementById("toggle-base-map");
        if (!button) return;
        button.textContent = baseMapEnabled ? "🗺 Фон карты: ВКЛ" : "🗺 Фон карты: ВЫКЛ";
        button.title = baseMapEnabled
            ? "Нажми, чтобы временно отключить фон карты"
            : "Нажми, чтобы вернуть фон карты";
    }

    function toggleBaseMap() {
        if (!baseMapLayer) {
            console.warn("baseMapLayer ещё не создан");
            return;
        }
        if (baseMapEnabled) {
            if (bikeMap.hasLayer(baseMapLayer)) bikeMap.removeLayer(baseMapLayer);
            baseMapEnabled = false;
        } else {
            if (!bikeMap.hasLayer(baseMapLayer)) baseMapLayer.addTo(bikeMap);
            baseMapEnabled = true;
        }
        updateBaseMapButton();
        window.requestAnimationFrame(function() {
            bikeMap.invalidateSize({ animate: false, pan: false });
        });
    }


    // ========================================================
    // ИНИЦИАЛИЗАЦИЯ
    // ========================================================

    // Телефон: панель списка сворачивается, чтобы была видна карта.
    var mobileQuery = window.matchMedia ? window.matchMedia("(max-width: 600px)") : null;

    function isMobile() {
        return !!(mobileQuery && mobileQuery.matches);
    }

    function setSidebarCollapsed(collapsed) {
        var sidebar = document.getElementById("bike-sidebar");
        if (sidebar) sidebar.classList.toggle("collapsed", collapsed);
    }

    function onClick(id, handler) {
        var el = document.getElementById(id);
        if (!el) return;
        el.addEventListener("click", function(event) {
            event.preventDefault();
            event.stopPropagation();
            handler();
        });
    }

    function initialize() {
        bikeMap = window["__MAP_NAME__"];

        try {
            // MAPTILER RASTER BASEMAP
            if (!CONFIG.mapTilerKey) {
                throw new Error("MapTiler API key отсутствует");
            }

            baseMapLayer = L.tileLayer(
                "https://api.maptiler.com/maps/streets-v4/256/{z}/{x}/{y}.png?key=" +
                encodeURIComponent(CONFIG.mapTilerKey),
                {
                    tileSize: 256,
                    minZoom: 0,
                    maxZoom: 18,
                    keepBuffer: 2,
                    updateWhenIdle: true,
                    updateWhenZooming: false,
                    crossOrigin: true,
                    attribution: '&copy; MapTiler &copy; OpenStreetMap contributors'
                }
            );

            // Если тайлы не грузятся (неверный/просроченный ключ, лимит),
            // пишем об этом один раз — иначе просто серая карта без причины.
            var tileErrorReported = false;
            baseMapLayer.on("tileerror", function() {
                if (tileErrorReported) return;
                tileErrorReported = true;
                console.warn("MapTiler: тайлы не загружаются — проверь API key и лимиты.");
                setText("sheet-status", "⚠️ Фон карты не загружается (MapTiler)");
            });

            baseMapLayer.addTo(bikeMap);
            baseMapEnabled = true;

            bikeMap.options.zoomAnimation = true;
            bikeMap.options.fadeAnimation = false;
            bikeMap.options.markerZoomAnimation = false;

            bikeMap.on("zoomstart", function() {
                document.body.classList.add("map-is-zooming");
            });
            bikeMap.on("zoomend", function() {
                document.body.classList.remove("map-is-zooming");
            });

            createMapObjects();
            createSidebar();
            updateBaseMapButton();

            var header = document.getElementById("sidebar-header");
            if (header) {
                header.addEventListener("click", function() {
                    var sidebar = document.getElementById("bike-sidebar");
                    if (isMobile() && sidebar) setSidebarCollapsed(!sidebar.classList.contains("collapsed"));
                });
            }
            if (isMobile()) setSidebarCollapsed(true);

            onClick("toggle-base-map", toggleBaseMap);
            onClick("show-all", showAllRoutes);
            onClick("hide-all", hideAllRoutes);
            onClick("fit-all", fitAllBikes);
            onClick("apply-time-filter", applyTimeFilter);
            onClick("today-filter", setTodayFilter);
            onClick("all-time-filter", resetFilters);

            document.getElementById("bike-search").addEventListener("input", searchBikes);

            var dateInput = document.getElementById("filter-date");
            currentTodayKey = localDateString(new Date());
            dateInput.min = CONFIG.filterMinDate;
            dateInput.max = currentTodayKey;
            dateInput.value = currentTodayKey;

            dateInput.addEventListener("change", function() {
                applyTimeFilter();
                refreshRentalStatusesFromGoogleSheets();
            });

            applyTimeFilter();

            // Сразу показываем все велосипеды в кадре.
            if (bikes.length) fitAllBikes();

            // Первая проверка статусов при открытии, затем каждые 5 минут.
            if (CONFIG.sheet.id) {
                refreshRentalStatusesFromGoogleSheets();
                window.setInterval(refreshRentalStatusesFromGoogleSheets, CONFIG.sheet.refreshMs);
            }
            window.setInterval(onMinuteTick, 60 * 1000);

            // Для проверки через консоль
            window.selectBike = selectBike;
            window.showAllRoutes = showAllRoutes;
            window.hideAllRoutes = hideAllRoutes;
            window.fitAllBikes = fitAllBikes;

            console.log("BIKE MAP V" + CONFIG.version + " initialized successfully");
            console.log("Bikes:", bikes.length);

        } catch (error) {
            console.error("BIKE MAP V" + CONFIG.version + " ERROR:", error);
            setText("filter-status", "Ошибка инициализации карты — см. консоль браузера");
        }
    }


    // ========================================================
    // START — ждём, пока folium создаст объект карты
    // (вместо фиксированной задержки 500 мс).
    // ========================================================

    function waitForMap(attempt) {
        if (window.L && window["__MAP_NAME__"]) {
            initialize();
            return;
        }
        if (attempt > 200) {  // ~10 секунд
            console.error("BIKE MAP: объект карты __MAP_NAME__ так и не появился");
            setText("filter-status", "Ошибка: карта не загрузилась (нет сети для Leaflet?)");
            return;
        }
        window.setTimeout(function() { waitForMap(attempt + 1); }, 50);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function() { waitForMap(0); });
    } else {
        waitForMap(0);
    }

})();

</script>
"""


# ============================================================
# СБОРКА
# ============================================================

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="FindMyHistory: HTML-карта велосипедов по истории Find My."
    )
    parser.add_argument("--log-dir", default=LOG_DIR,
                        help=f"папка с CSV-логами (по умолчанию: {LOG_DIR})")
    parser.add_argument("--output", default=OUTPUT_FILE,
                        help=f"куда сохранить карту (по умолчанию: {OUTPUT_FILE})")
    parser.add_argument("--no-google", action="store_true",
                        help="не загружать статусы из Google Sheets при сборке")
    parser.add_argument("--open", action="store_true",
                        help="открыть карту в браузере после сборки")
    return parser.parse_args(argv)


def build_map(bike_data, maptiler_key):
    m = folium.Map(
        location=DEFAULT_MAP_CENTER,
        zoom_start=DEFAULT_MAP_ZOOM,
        control_scale=True,
        tiles=None,
        zoom_animation=False,
        fade_animation=False,
        marker_zoom_animation=False,
        prefer_canvas=True,
    )

    build_time = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M")
    sidebar = SIDEBAR_HTML.replace("__BUILD_TIME__", build_time).replace("__VERSION__", VERSION)

    config = {
        "version": VERSION,
        "mapTilerKey": maptiler_key,
        "filterMinDate": FILTER_MIN_DATE,
        "defaultRentalStatus": DEFAULT_RENTAL_STATUS,
        "colors": {
            "fresh": COLOR_FRESH,
            "medium": COLOR_MEDIUM,
            "old": COLOR_OLD,
            "unknown": COLOR_UNKNOWN,
        },
        "sheet": {
            "id": GOOGLE_SHEET_ID,
            "gid": GOOGLE_SHEET_GID,
            "dateRow": GOOGLE_DATE_ROW,
            "dateRowRange": GOOGLE_DATE_ROW_RANGE,
            "bikeRange": GOOGLE_BIKE_RANGE,
            "firstRow": GOOGLE_FIRST_ROW,
            "statusFirstRow": GOOGLE_STATUS_FIRST_ROW,
            "statusStep": GOOGLE_STATUS_STEP,
            "timeoutMs": 15000,
            "parallel": GOOGLE_PARALLEL_REQUESTS,
            "refreshMs": 5 * 60 * 1000,
        },
    }

    js = (
        JS.replace("__MAP_NAME__", m.get_name())
        .replace("__CONFIG__", to_script_json(config))
        # Данные подставляются последними: в них может встретиться
        # что угодно, и повторный replace по ним не должен срабатывать.
        .replace("__BIKE_DATA__", to_script_json(bike_data))
    )

    root = m.get_root()
    root.html.add_child(Element(sidebar))
    root.html.add_child(Element(CSS))
    root.html.add_child(Element(js))
    return m


def main(argv=None):
    args = parse_args(argv)

    # Ключ проверяем ДО долгой загрузки истории и Google Sheets.
    maptiler_key = load_maptiler_key()
    if not maptiler_key:
        print()
        print("ОШИБКА: MapTiler API key не найден.")
        print("Задай переменную MAPTILER_KEY или создай ~/FindMyHistory/.maptiler_key")
        print("и помести API key в одну строку.")
        print()
        return 1

    bikes = build_bikes(args.log_dir)

    print()
    print("=" * 60)
    print(f"FIND MY HISTORY — BIKE MAP V{VERSION} MAPTILER + GOOGLE STATUS")
    print("=" * 60)
    print()
    print("Велосипедов на карте:", len(bikes))

    if not bikes:
        print()
        print("ОШИБКА: активные велосипеды с координатами не найдены.")
        print()
        print("Проверь Find My и папку:")
        print(os.path.abspath(args.log_dir))
        print()
        return 1

    today_key = datetime.now().astimezone().date().isoformat()
    route_dates = collect_route_dates(bikes)
    route_dates.add(today_key)

    if not GOOGLE_SHEET_ID:
        print("Google Sheets: GOOGLE_SHEET_ID не задан — статусы аренды не загружаются.")
        rental_status_history = {}
    elif args.no_google:
        print("Google Sheets: пропущено (--no-google); статусы подгрузятся в браузере.")
        rental_status_history = {}
    else:
        rental_status_history = load_google_rental_status_history(route_dates)

        matched = 0
        for bike in bikes.values():
            number = normalize_bike_number(bike["name"])
            if number in rental_status_history:
                matched += 1
            else:
                print("  ℹ️ Велосипед отсутствует в Historical Fleet:", bike["name"], "→", number)
        print(f"Google Sheets: велосипеды сопоставлены {matched}/{len(bikes)}")

    bike_data = build_bike_data(bikes, rental_status_history, today_key)
    m = build_map(bike_data, maptiler_key)

    write_file_atomically(args.output, m.get_root().render())

    # Снимок для Telegram-бота: актуальные позиции и статусы без HTML.
    status_path = os.path.join(os.path.dirname(os.path.abspath(args.output)), STATUS_SNAPSHOT_FILE)
    write_file_atomically(status_path, build_status_snapshot(bike_data, today_key))

    # Раньше здесь считалось len(dict) == 3 для каждого велосипеда,
    # поэтому «Всего координат» всегда было 3 × число велосипедов.
    total_points = sum(len(bike["points"]) for bike in bikes.values())
    output_path = os.path.abspath(args.output)

    print()
    print("=" * 60)
    print("ГОТОВО!")
    print("=" * 60)
    print()
    print("Велосипедов:", len(bikes))
    print("Всего координат:", total_points)
    print()
    print("Карта создана:")
    print(output_path)
    print()

    if args.open:
        webbrowser.open("file://" + urllib.parse.quote(output_path))
    else:
        print("Для открытия:")
        print('open "' + output_path + '"')
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
