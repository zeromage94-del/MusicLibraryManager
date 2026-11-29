@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m unittest discover -s . -p "test_*.py" -v
) else (
  where py >nul 2>&1
  if %ERRORLEVEL% EQU 0 (
    py -3 -m unittest discover -s . -p "test_*.py" -v
  ) else (
    python -m unittest discover -s . -p "test_*.py" -v
  )
)
pause
