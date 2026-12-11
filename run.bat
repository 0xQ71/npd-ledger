@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Первый запуск: создаю окружение...
  python -m venv .venv || goto :err
  .venv\Scripts\python -m pip install -q -r requirements.txt || goto :err
)
if not exist .env (
  echo Нет файла .env - скопируйте .env.example в .env и заполните.
  pause
  exit /b 1
)
.venv\Scripts\python -m npd_ledger
pause
exit /b 0
:err
echo Ошибка установки. Нужен Python 3.12+ ^(python.org^).
pause
