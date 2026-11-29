@echo off
setlocal
call "%~dp0run_web_windows.bat" --station emg
exit /b %errorlevel%
