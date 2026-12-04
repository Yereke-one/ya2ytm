#!/bin/bash
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "Первый запуск: устанавливаю зависимости..."
  python3 -m venv .venv && ./.venv/bin/pip install -q -r requirements.txt || { echo "Нужен Python 3.10+: https://www.python.org/downloads/"; read; exit 1; }
fi
./.venv/bin/python app.py
