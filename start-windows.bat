@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv (
  echo Первый запуск: устанавливаю зависимости...
  python -m venv .venv || (echo Нужен Python 3.10+ с python.org, при установке отметьте "Add to PATH" & pause & exit /b)
  .venv\Scripts\pip install -q -r requirements.txt
)
.venv\Scripts\python app.py
pause
