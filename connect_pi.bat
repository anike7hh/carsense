@echo off
REM CarSense - connect to the Raspberry Pi. Usage: connect_pi.bat yourusername
set U=%1
if "%U%"=="" set /p U=Pi username: 
powershell -ExecutionPolicy Bypass -File "%~dp0connect_pi.ps1" -User %U%
pause
