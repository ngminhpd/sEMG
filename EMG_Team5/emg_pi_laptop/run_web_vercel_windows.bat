@echo off
setlocal
set "EMG_SITE=https://emg-team5.vercel.app"
if not "%~1"=="" set "EMG_SITE=%~1"
call "%~dp0run_web_windows.bat" --port 8094 --site-url "%EMG_SITE%"
exit /b %errorlevel%
