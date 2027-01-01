@echo off
chcp 65001 >nul
cd /d "%~dp0"
python steampy_monitor.py run
pause
