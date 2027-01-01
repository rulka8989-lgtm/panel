#!/bin/sh
# Ставится и запускается НА СЕРВЕРЕ. Готовит окружение и зависимости.
# Стек чисто-питоновый (Flask + Pyrogram) — компилятор НЕ нужен, работает
# даже на свежих Python (3.14) и голых VPS без gcc.
set -e
cd "$(dirname "$0")"
echo ">> server_setup сборка 39 (ИИ-режим агента: Claude API подбирает запросы и оценивает каналы)"
echo ">> Каталог: $(pwd)"
mkdir -p data

PYVER=$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || echo "")

apt_one() {
  if DEBIAN_FRONTEND=noninteractive apt-get install -y "$1" >/dev/null 2>&1; then
    echo ">> поставил $1"
  else
    echo ">> пропустил $1 (нет такого пакета — не страшно)"
  fi
}

if command -v apt-get >/dev/null 2>&1; then
  echo ">> Обновляю списки пакетов..."
  apt-get update -y >/dev/null 2>&1 || true
  echo ">> Доставляю Python-окружение (venv, pip)..."
  apt_one python3
  apt_one python3-full
  apt_one python3-venv
  [ -n "$PYVER" ] && apt_one "python${PYVER}-venv"
  apt_one python3-pip
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y python3 python3-pip >/dev/null 2>&1 || true
fi

echo ">> Python:"; python3 --version || { echo "!! нет python3"; exit 1; }

echo ">> Пересоздаю виртуальное окружение..."
rm -rf .venv
if python3 -m venv .venv && [ -x .venv/bin/python ]; then
  echo ">> venv готов. Ставлю зависимости (чисто-питоновые колёса, без сборки)..."
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  PYBIN=.venv/bin/python
else
  echo ">> venv не создался, ставлю системно (--break-system-packages)..."
  python3 -m pip install --break-system-packages --upgrade pip || true
  python3 -m pip install --break-system-packages -r requirements.txt
  PYBIN=python3
fi

echo ">> Проверяю flask и pyrogram..."
$PYBIN -c "import flask, pyrogram" || { echo "!! flask/pyrogram не установились"; exit 1; }
echo ">> Готово — зависимости на месте."
