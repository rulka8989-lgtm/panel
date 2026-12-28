@echo off
chcp 65001 >nul
rem Открывает окно панели и держит это окно открытым.
rem Всё, что выведет powershell (включая ошибки), пишется в launcher-log.txt.
echo Запускаю окно панели...
echo Если окно не откроется — ошибка будет здесь и в файле launcher-log.txt
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher.ps1" > "%~dp0launcher-log.txt" 2>&1
echo.
echo ---------------------------------------------------------------
echo Готово. Если панель не открылась, вот что записалось:
echo ---------------------------------------------------------------
type "%~dp0launcher-log.txt"
echo ---------------------------------------------------------------
echo Этот текст также сохранён в файл launcher-log.txt (можешь прислать его).
echo.
pause
