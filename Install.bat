@echo off
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel% equ 0 (
  py -3 install_mathbank.py %*
) else (
  python install_mathbank.py %*
)
if errorlevel 1 pause
