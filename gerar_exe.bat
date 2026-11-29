@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Preparando ambiente Python para compilacao local...
  where py >nul 2>&1
  if %ERRORLEVEL% EQU 0 (
    py -3.13 -m venv .venv 2>nul || py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if errorlevel 1 (
    echo Erro: instale Python 3.11 ou superior e tente novamente.
    pause
    exit /b 1
  )
)
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt "pyinstaller>=6.16,<7"
if errorlevel 1 goto error
set "PATH=%CD%\.venv\Scripts;%PATH%"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_windows.ps1
if errorlevel 1 goto error
echo Arquivos gerados na pasta release.
pause
exit /b 0
:error
echo Nao foi possivel compilar. Consulte o erro acima.
pause
exit /b 1
