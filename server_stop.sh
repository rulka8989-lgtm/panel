#!/bin/sh
# Остановить панель и бота НА СЕРВЕРЕ.
stopped=0
if pkill -f "tg_panel.server" 2>/dev/null; then stopped=1; fi
if pkill -f "tg_panel.bot" 2>/dev/null; then stopped=1; fi
if [ "$stopped" = "1" ]; then
  echo "[stop] остановлено"
else
  echo "[stop] не было запущено"
fi
