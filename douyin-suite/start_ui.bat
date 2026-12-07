@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
title Douyin Suite - Web UI

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" web_ui.py --takeover
) else (
    python web_ui.py --takeover
)

if errorlevel 1 (
    echo.
    echo [LOI] Khong khoi dong duoc Web UI. Nhan phim bat ky de dong...
    pause >nul
)
