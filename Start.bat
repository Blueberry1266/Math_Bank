@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Please run Install.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" start_mathbank.py %*
if errorlevel 1 pause
