#!/bin/sh
# Запуск панели НА СЕРВЕРЕ на 127.0.0.1 (наружу не торчит — только через туннель).
# Аргумент 1 — порт (по умолчанию 8000).
cd "$(dirname "$0")"
PORT="${1:-8000}"

if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi

if pgrep -f "tg_panel.server" >/dev/null 2>&1; then
  echo "[run] панель уже работает на 127.0.0.1:$PORT"
else
  APP_PORT="$PORT" nohup $PY -m tg_panel.server > panel.log 2>&1 &
  sleep 2
  if pgrep -f "tg_panel.server" >/dev/null 2>&1; then
    echo "[run] запущена на 127.0.0.1:$PORT (лог: panel.log)"
  else
    echo "[run] НЕ поднялась — смотри panel.log:"
    tail -n 25 panel.log 2>/dev/null
    exit 1
  fi
fi

# Telegram-бот (если задан токен в настройках)
BOT_TOKEN=$($PY -c "from tg_panel.store import Store; print(Store().get_setting('bot_token') or '')" 2>/dev/null)
if [ -n "$BOT_TOKEN" ]; then
  if pgrep -f "tg_panel.bot" >/dev/null 2>&1; then
    echo "[run] бот уже работает"
  else
    nohup $PY -m tg_panel.bot > bot.log 2>&1 &
    sleep 1
    echo "[run] бот запущен (лог: bot.log)"
  fi
fi
