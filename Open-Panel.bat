@echo off
chcp 65001 >nul
rem Запуск графического окна панели (если .vbs заблокирован политикой).
start "" powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0launcher.ps1"
