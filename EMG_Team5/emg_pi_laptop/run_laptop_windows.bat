@echo off
setlocal
cd /d "%~dp0"
set OPENBLAS_NUM_THREADS=1
set OMP_NUM_THREADS=1
set "EMG_LAP_PY="
for %%D in (.venv-laptop-v210 .venv314 .venv-laptop-v201 .venv-laptop) do (
  if exist "%%D\Scripts\python.exe" (
    set "EMG_LAP_PY=%%D\Scripts\python.exe"
    goto run_gui
  )
)
echo Run install_laptop_windows.bat first.
pause
exit /b 1
:run_gui
"%EMG_LAP_PY%" -m emgnet.gui %*
if errorlevel 1 pause
