@echo off
REM CarSense - one-click demo for Windows
cd /d "%~dp0"
title CarSense

REM ---- 1. find Python (python or the py launcher)
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY goto nopython
%PY% -c "import sys; assert sys.version_info >= (3,10)" 2>nul || goto nopython

REM ---- 2. first run: create the environment and install packages
if exist ".venv\Scripts\python.exe" goto update
echo First run: installing packages. This takes 2-3 minutes and needs internet once.
%PY% -m venv .venv || goto fail
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto fail

:update
REM ---- 2b. one-time update for this version (newer packages + database encryption); needs internet once
if exist ".venv\carsense_v3.ok" goto run
echo Updating CarSense packages (one time, needs internet)...
".venv\Scripts\python.exe" -m pip install -U -r requirements.txt || goto fail
".venv\Scripts\python.exe" -m pitwall.security --setup
echo ok> ".venv\carsense_v3.ok"

:run
REM ---- 3. open the browser after 15 s and start CarSense
start "" cmd /c "timeout /t 15 >nul & start http://localhost:8000"
".venv\Scripts\python.exe" -m pitwall.app
echo.
echo CarSense stopped. If you see an error above, take a screenshot of this window.
pause
exit /b

:nopython
echo.
echo Python 3.10 or newer was not found.
echo Install Python 3.11 from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" on the first screen of the installer.
pause
exit /b

:fail
echo.
echo Setup failed. Take a screenshot of this window and send it to Claude.
echo To retry from scratch, delete the .venv folder and run this file again.
pause
exit /b
