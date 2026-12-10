#!/bin/bash
# ============================================================
# FindMyHistory — настройка Telegram-бота (один раз)
#
#   bash telegram_setup.sh
#
# 1. Спрашивает токен бота от @BotFather и проверяет его.
# 2. Просит написать боту /start и запоминает ваш Telegram ID —
#    бот будет отвечать ТОЛЬКО вам.
# 3. Копирует telegram_bot.py в ~/FindMyHistory и ставит автозапуск
#    (launchd): бот стартует при входе в macOS и перезапускается сам.
#
# Повторный запуск безопасен: можно сменить токен или добавить ID.
# ============================================================

set -euo pipefail

APP_DIR="${FINDMYHISTORY_DIR:-$HOME/FindMyHistory}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOKEN_FILE="$APP_DIR/.telegram_token"
ALLOWED_FILE="$APP_DIR/.telegram_allowed"
LABEL="com.findmyhistory.telegram"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PY="/usr/bin/python3"
[ -x "$PY" ] || PY="$(command -v python3)"

ok()   { printf "  \033[32m✓\033[0m %s\n" "$1"; }
warn() { printf "  \033[33m⚠️\033[0m  %s\n" "$1"; }
fail() { printf "\n\033[31mОШИБКА:\033[0m %s\n\n" "$1"; exit 1; }

echo
echo "============================================================"
echo " FindMyHistory — Telegram-бот"
echo "============================================================"
echo

mkdir -p "$APP_DIR/logs"

# ---------- файл бота ----------
if [ -f "$SRC_DIR/telegram_bot.py" ] && [ "$SRC_DIR" != "$APP_DIR" ]; then
    cp "$SRC_DIR/telegram_bot.py" "$APP_DIR/telegram_bot.py"
fi
if [ -f "$SRC_DIR/geofence_krakow_wieliczka.json" ] && [ "$SRC_DIR" != "$APP_DIR" ]; then
    cp "$SRC_DIR/geofence_krakow_wieliczka.json" "$APP_DIR/"
fi
[ -f "$APP_DIR/telegram_bot.py" ] || fail "Не найден telegram_bot.py — положи его рядом с этим скриптом."
ok "Бот: $APP_DIR/telegram_bot.py"

# ---------- токен ----------
TOKEN=""
if [ -s "$TOKEN_FILE" ]; then
    read -r -p "  Токен уже сохранён. Ввести новый? [y/N] " ANSWER || ANSWER=""
    if [[ ! "$ANSWER" =~ ^[YyДд] ]]; then TOKEN="$(cat "$TOKEN_FILE")"; fi
fi
if [ -z "$TOKEN" ]; then
    echo "  Вставь токен от @BotFather (вид 123456789:AA...) и нажми Enter."
    read -r -s -p "  Токен (не отображается): " TOKEN; echo
    TOKEN="$(printf '%s' "$TOKEN" | tr -d '[:space:]')"
fi
[ -n "$TOKEN" ] || fail "Токен не введён."

BOT_NAME="$(TOKEN="$TOKEN" "$PY" - <<'PYEOF' 2>/dev/null
import json, os, urllib.request
r = json.load(urllib.request.urlopen("https://api.telegram.org/bot%s/getMe" % os.environ["TOKEN"], timeout=20))
print(r["result"]["username"] if r.get("ok") else "")
PYEOF
)" || BOT_NAME=""
[ -n "$BOT_NAME" ] || fail "Telegram не принял токен. Проверь, что скопировал его целиком."
(umask 077; printf '%s\n' "$TOKEN" > "$TOKEN_FILE")
ok "Токен принят: бот @$BOT_NAME"

# Если бот уже запущен как служба — останавливаем, чтобы он не забрал /start.
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true

# ---------- ваш Telegram ID ----------
if [ -s "$ALLOWED_FILE" ]; then
    ok "Доступ уже настроен для ID: $(grep -v '^#' "$ALLOWED_FILE" | tr '\n' ' ')"
    read -r -p "  Добавить ещё один Telegram-аккаунт? [y/N] " ANSWER || ANSWER=""
    [[ "$ANSWER" =~ ^[YyДд] ]] && NEED_ID=1 || NEED_ID=0
else
    NEED_ID=1
fi

if [ "$NEED_ID" = 1 ]; then
    echo
    echo "  Открой в Telegram: https://t.me/$BOT_NAME"
    echo "  и нажми «Старт» (или отправь /start). Жду 3 минуты..."
    CHAT="$(TOKEN="$TOKEN" "$PY" - <<'PYEOF'
import json, os, time, urllib.request
base = "https://api.telegram.org/bot%s/" % os.environ["TOKEN"]
def call(method, **params):
    req = urllib.request.Request(base + method, data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=40))["result"]
call("deleteWebhook")
# пропускаем старые сообщения
old = call("getUpdates", timeout=0)
offset = old[-1]["update_id"] + 1 if old else None
deadline = time.time() + 180
while time.time() < deadline:
    params = {"timeout": 25}
    if offset: params["offset"] = offset
    for u in call("getUpdates", **params):
        offset = u["update_id"] + 1
        m = u.get("message") or {}
        if m.get("chat", {}).get("type") == "private" and (m.get("text") or "").startswith("/start"):
            who = m.get("from", {})
            call("getUpdates", offset=offset, timeout=0)  # подтверждаем
            print("%s\t%s" % (m["chat"]["id"], who.get("username") or who.get("first_name") or ""))
            raise SystemExit(0)
raise SystemExit(1)
PYEOF
)" || fail "Не дождался /start. Запусти скрипт ещё раз."
    CHAT_ID="${CHAT%%$'\t'*}"
    CHAT_WHO="${CHAT#*$'\t'}"
    (umask 077; touch "$ALLOWED_FILE"; grep -qx "$CHAT_ID" "$ALLOWED_FILE" || echo "$CHAT_ID" >> "$ALLOWED_FILE")
    ok "Доступ выдан: $CHAT_WHO (ID $CHAT_ID)"
fi

# ---------- cloudflared: ссылка на карту для iPhone ----------
# Бот отдаёт наружу ТОЛЬКО bike_map.html по секретной ссылке через
# бесплатный туннель Cloudflare (*.trycloudflare.com). Аккаунт не нужен.
CF="$APP_DIR/bin/cloudflared"
if command -v cloudflared >/dev/null 2>&1; then
    ok "cloudflared уже установлен: $(command -v cloudflared)"
elif [ -x "$CF" ]; then
    ok "cloudflared уже установлен: $CF"
else
    case "$(uname -m)" in
        arm64) CF_ARCH="arm64" ;;
        *)     CF_ARCH="amd64" ;;
    esac
    echo "  … скачиваю cloudflared (официальный релиз Cloudflare, ~20 МБ)"
    mkdir -p "$APP_DIR/bin"
    TMP_TGZ="$(mktemp -t cloudflared).tgz"
    if curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-$CF_ARCH.tgz" -o "$TMP_TGZ" \
       && tar -xzf "$TMP_TGZ" -C "$APP_DIR/bin" cloudflared; then
        chmod +x "$CF"
        xattr -d com.apple.quarantine "$CF" 2>/dev/null || true
        if "$CF" --version >/dev/null 2>&1; then
            ok "cloudflared установлен: $("$CF" --version | head -1)"
        else
            warn "cloudflared скачан, но не запускается — карта будет приходить файлом"
        fi
    else
        warn "Не удалось скачать cloudflared — карта будет приходить файлом"
    fi
    rm -f "$TMP_TGZ"
fi

# ---------- автозапуск ----------
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>-u</string>
        <string>$APP_DIR/telegram_bot.py</string>
    </array>
    <key>WorkingDirectory</key><string>$APP_DIR</string>
    <key>EnvironmentVariables</key>
    <dict><key>FINDMYHISTORY_DIR</key><string>$APP_DIR</string></dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>20</integer>
    <key>StandardOutPath</key><string>$APP_DIR/logs/telegram.log</string>
    <key>StandardErrorPath</key><string>$APP_DIR/logs/telegram_error.log</string>
</dict>
</plist>
EOF
launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || launchctl load -w "$PLIST"
sleep 3
if launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -q "state = running"; then
    ok "Бот запущен и будет стартовать сам при входе в macOS"
else
    warn "Бот не запустился. Смотри $APP_DIR/logs/telegram_error.log"
fi

echo
echo "============================================================"
echo " ГОТОВО — открой https://t.me/$BOT_NAME и нажми «🗺 Карта»"
echo "============================================================"
echo
echo " Остановить бота:  launchctl bootout gui/\$(id -u)/$LABEL"
echo " Лог бота:         $APP_DIR/logs/telegram.log"
echo
