#!/bin/bash
# ============================================================
# FindMyHistory — установка карты велосипедов (make_map)
#
# Запуск (из папки, где лежат install.sh и make_map.py):
#     bash install.sh
#
# Что делает:
#   1. Проверяет Python 3.9+.
#   2. Создаёт папку ~/FindMyHistory (если её нет) и копирует туда скрипт.
#   3. Создаёт отдельное окружение ~/FindMyHistory/.venv и ставит folium.
#   4. Спрашивает MapTiler API key, если его ещё нет.
#   5. Создаёт ярлык «Обновить карту.command» — запуск двойным щелчком.
#
# Скрипт можно запускать повторно: он ничего не удаляет, только
# обновляет зависимости и копию make_map.
# ============================================================

set -euo pipefail

APP_DIR="${FINDMYHISTORY_DIR:-$HOME/FindMyHistory}"
VENV_DIR="$APP_DIR/.venv"
SCRIPT_NAME="make_map.py"
KEY_FILE="$APP_DIR/.maptiler_key"
LAUNCHER="$APP_DIR/Обновить карту.command"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ok()   { printf "  \033[32m✓\033[0m %s\n" "$1"; }
warn() { printf "  \033[33m⚠️\033[0m  %s\n" "$1"; }
fail() { printf "\n\033[31mОШИБКА:\033[0m %s\n\n" "$1"; exit 1; }

echo
echo "============================================================"
echo " FindMyHistory — установка карты велосипедов "
echo "============================================================"
echo

# ---------- 1. Python ----------
PYTHON=""
for candidate in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if command -v "$candidate" >/dev/null 2>&1 && \
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
        PYTHON="$(command -v "$candidate")"
        break
    fi
done

if [ -z "$PYTHON" ]; then
    if [ "$(uname)" = "Darwin" ]; then
        warn "Python 3.9+ не найден. Сейчас откроется установка инструментов разработчика Apple."
        xcode-select --install 2>/dev/null || true
        fail "После установки запусти install.sh ещё раз. (Или поставь Python с https://www.python.org/downloads/)"
    fi
    fail "Нужен Python 3.9 или новее: https://www.python.org/downloads/"
fi
ok "Python: $("$PYTHON" --version 2>&1) ($PYTHON)"

# ---------- 2. Папка и скрипт ----------
mkdir -p "$APP_DIR" "$APP_DIR/log"
ok "Папка: $APP_DIR"

if [ -f "$SRC_DIR/$SCRIPT_NAME" ]; then
    if [ "$SRC_DIR" != "$APP_DIR" ]; then
        if [ -f "$APP_DIR/$SCRIPT_NAME" ] && ! cmp -s "$SRC_DIR/$SCRIPT_NAME" "$APP_DIR/$SCRIPT_NAME"; then
            cp "$APP_DIR/$SCRIPT_NAME" "$APP_DIR/$SCRIPT_NAME.bak"
            warn "Прежняя копия сохранена как $SCRIPT_NAME.bak"
        fi
        cp "$SRC_DIR/$SCRIPT_NAME" "$APP_DIR/$SCRIPT_NAME"
    fi
    ok "Скрипт: $APP_DIR/$SCRIPT_NAME"
elif [ -f "$APP_DIR/$SCRIPT_NAME" ]; then
    ok "Скрипт уже на месте: $APP_DIR/$SCRIPT_NAME"
else
    fail "Не найден $SCRIPT_NAME. Положи его рядом с install.sh и запусти снова."
fi


# ---------- 3. Окружение и зависимости ----------
if [ ! -x "$VENV_DIR/bin/python" ]; then
    echo "  … создаю окружение Python (один раз)"
    "$PYTHON" -m venv "$VENV_DIR" || fail "Не удалось создать окружение в $VENV_DIR"
fi
echo "  … устанавливаю folium (может занять минуту)"
"$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
"$VENV_DIR/bin/python" -m pip install --quiet --upgrade "folium>=0.14" \
    || fail "Не удалось установить folium. Проверь интернет и запусти снова."
"$VENV_DIR/bin/python" -c "import folium" \
    || fail "folium установлен, но не импортируется."
ok "folium $("$VENV_DIR/bin/python" -c 'import folium; print(folium.__version__)')"

# ---------- 4. MapTiler key ----------
if [ -n "${MAPTILER_KEY:-}" ]; then
    ok "MapTiler key задан в переменной MAPTILER_KEY"
elif [ -s "$KEY_FILE" ]; then
    ok "MapTiler key уже сохранён: $KEY_FILE"
else
    echo
    echo "  Нужен API key MapTiler (бесплатно: https://cloud.maptiler.com/account/keys/)"
    read -r -p "  Вставь ключ и нажми Enter (или просто Enter, чтобы пропустить): " KEY || KEY=""
    KEY="$(printf '%s' "$KEY" | tr -d '[:space:]')"
    if [ -n "$KEY" ]; then
        (umask 077; printf '%s\n' "$KEY" > "$KEY_FILE")
        ok "Ключ сохранён в $KEY_FILE (доступ только тебе)"
    else
        warn "Ключ не задан. Без него карта не соберётся — добавь его позже в $KEY_FILE"
    fi
fi

# ---------- 5. Ярлык запуска ----------
cat > "$LAUNCHER" <<EOF
#!/bin/bash
# Двойной щелчок — пересобрать и открыть карту велосипедов.
cd "$APP_DIR" || exit 1
"$VENV_DIR/bin/python" "$APP_DIR/$SCRIPT_NAME" --open "\$@"
status=\$?
echo
if [ \$status -ne 0 ]; then echo "Карта не собрана (код \$status). Смотри сообщения выше."; fi
read -r -p "Нажми Enter, чтобы закрыть окно..." _
EOF
chmod +x "$LAUNCHER"
ok "Ярлык: $LAUNCHER"

# ---------- Готово ----------
echo
echo "============================================================"
echo " ГОТОВО"
echo "============================================================"
echo
echo " CSV-логи Find My должны лежать в: $APP_DIR/log/<дата>/*.csv"
echo
echo " Собрать карту:"
echo "   • двойной щелчок по «Обновить карту.command» в $APP_DIR"
echo "   • или в Терминале:"
echo "     cd \"$APP_DIR\" && \"$VENV_DIR/bin/python\" $SCRIPT_NAME --open"
echo
echo " Первый запуск ярлыка: если macOS не даёт открыть, нажми на нём"
echo " правой кнопкой → «Открыть»."
echo

if [ -z "$(ls -A "$APP_DIR/log" 2>/dev/null)" ]; then
    warn "Папка log пока пуста — карта соберётся, когда в ней появятся CSV."
fi
