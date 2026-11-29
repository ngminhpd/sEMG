@echo off
setlocal
cd /d "%~dp0"
if exist ".venv-emg-web\Scripts\python.exe" goto installed
py -3.14 -m venv .venv-emg-web
if errorlevel 1 goto failed
:installed
".venv-emg-web\Scripts\python.exe" -c "import numpy, scipy, aiohttp" 2>nul
if not errorlevel 1 goto run
".venv-emg-web\Scripts\python.exe" -m pip install --only-binary=:all: -r requirements-web.txt
if errorlevel 1 goto failed
:run
echo Open the address shown below in your browser. Ctrl+C stops the service.
".venv-emg-web\Scripts\python.exe" -m emgweb.server %*
if errorlevel 1 goto run_failed
exit /b 0
:run_failed
echo EMG stopped. Read the specific error above.
pause
exit /b 1
:failed
echo Setup or server start failed. Check Python 3.14 and the error above.
pause
exit /b 1
