@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python Launcher not found. Enable the launcher in the Python installer.
  pause
  exit /b 1
)
set "EMG_PY_TAG="
for %%V in (3.14 3.13 3.12 3.11 3.10) do (
  py -%%V -c "import struct; raise SystemExit(0 if struct.calcsize('P') == 8 else 1)" >nul 2>nul
  if not errorlevel 1 (
    set "EMG_PY_TAG=%%V"
    goto python_found
  )
)
echo No supported 64-bit Python found. Supported: 3.10 through 3.14.
py --list
pause
exit /b 1
:python_found
echo Using Python %EMG_PY_TAG% 64-bit.
rem Use a new environment name so partial installs of older releases are not reused.
py -%EMG_PY_TAG% -m venv .venv-laptop-v210
if errorlevel 1 goto failed
".venv-laptop-v210\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto failed
".venv-laptop-v210\Scripts\python.exe" -m pip install --only-binary=:all: -r requirements-laptop.txt
if errorlevel 1 goto failed
".venv-laptop-v210\Scripts\python.exe" -c "import numpy, scipy; from PySide6 import QtCore, QtWidgets; import pyqtgraph; print('Library imports OK; Qt', QtCore.qVersion())"
if errorlevel 1 goto failed
echo Installed. Open run_laptop_windows.bat.
pause
exit /b 0
:failed
echo Install failed. Read the message above. Internet access is required.
pause
exit /b 1
