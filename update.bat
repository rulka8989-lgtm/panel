@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "SSHOPTS=-o StrictHostKeyChecking=accept-new -o ConnectTimeout=20"
if not exist "panel.cfg" (
  echo Сначала запусти start.bat (нет panel.cfg).
  pause
  exit /b 1
)
for /f "usebackq tokens=1,2 delims==" %%a in ("panel.cfg") do set "%%a=%%b"

echo Обновляю код панели на сервере %SRV_HOST% (аккаунты и данные не трогаю)...
scp %SSHOPTS% -P %SRV_PORT% -r tg_panel requirements.txt server_setup.sh server_run.sh server_stop.sh %SRV_USER%@%SRV_HOST%:%REMOTE_DIR%/
if errorlevel 1 ( echo [!] Ошибка копирования. & pause & exit /b 1 )
ssh %SSHOPTS% -p %SRV_PORT% %SRV_USER%@%SRV_HOST% "cd %REMOTE_DIR% && sh server_setup.sh && sh server_stop.sh && sh server_run.sh %APP_PORT%"
echo Готово. Запусти start.bat, чтобы открыть панель.
pause
