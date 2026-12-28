@echo off
rem Start anime-voice-collector from the Windows download: double-click this file.
rem The first start downloads Python and the libraries, about 5 GB, into this folder.
rem The workspace is the folder "workspace" here. To use another, drag that folder onto this file,
rem or run: start.bat D:\my-workspace. What follows the folder goes to "avoc app", such as --port.
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "AVOC_LAUNCHER=start.bat"

:run
call "%~dp0scripts\release\env.bat"

if not exist ".venv\Scripts\python.exe" (
    echo First start: downloading Python and the libraries, about 5 GB. This takes a while.
    echo.
)
uv sync
if errorlevel 1 goto failed

echo.
echo The app opens in your browser. Keep this window open while you use it; close it to stop.
echo.
if "%~1"=="" (uv run avoc app workspace) else (uv run avoc app %*)
set "EXIT_CODE=%ERRORLEVEL%"

if "%EXIT_CODE%"=="42" goto apply_update
if not "%EXIT_CODE%"=="0" goto failed
goto :eof

:apply_update
echo.
echo Applying downloaded update...
echo.
set "UPDATER_TMP=%TEMP%\avoc-apply-update-%RANDOM%.ps1"
copy /y "%~dp0scripts\release\apply_update.ps1" "%UPDATER_TMP%" >nul
if errorlevel 1 goto failed
powershell -NoProfile -ExecutionPolicy Bypass -File "%UPDATER_TMP%" -Root "%AVOC_ROOT%" -Pending "%AVOC_ROOT%\.runtime\updates\pending.json" -NoRestart
set "UPD_CODE=%ERRORLEVEL%"
del /q "%UPDATER_TMP%" >nul 2>&1
if not "%UPD_CODE%"=="0" (
    echo.
    echo Update failed and was rolled back. Starting the previous version...
    echo.
)
goto run

:failed
echo.
echo It stopped with an error; see the lines above. Run terminal.bat, then "uv run avoc doctor",
echo and include its output when you report the problem:
echo https://github.com/RainZL0/anime-voice-collector/issues
pause
exit /b 1
