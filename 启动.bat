@echo off
setlocal
cd /d "%~dp0"
set "GESTURE_PYTHON=.venv\Scripts\python.exe"
set "GESTURE_PYTHONW=.venv\Scripts\pythonw.exe"
set "GESTURE_CONDA_ROOT=%USERPROFILE%\miniconda3"
if not exist "%GESTURE_CONDA_ROOT%\envs\shoushi\python.exe" goto legacy_venv
call "%GESTURE_CONDA_ROOT%\condabin\conda.bat" activate shoushi
if errorlevel 1 goto failed
set "GESTURE_PYTHON=%CONDA_PREFIX%\python.exe"
set "GESTURE_PYTHONW=%CONDA_PREFIX%\pythonw.exe"
goto ready

:legacy_venv
if not exist ".venv\Scripts\python.exe" (
  call "tools\install_offline.bat" --from-launcher
  if errorlevel 1 goto failed
)

:ready
set "PYTHONNOUSERSITE=1"
if not "%~1"=="" goto console
"%GESTURE_PYTHON%" -s -X utf8 -B -c "import sys" >nul 2>&1
if errorlevel 1 goto failed
if not exist "%GESTURE_PYTHONW%" goto failed
start "" "%GESTURE_PYTHONW%" -s -X utf8 -B main.py
exit /b 0

:console
"%GESTURE_PYTHON%" -s -X utf8 -B main.py %*
exit /b %errorlevel%

:failed
echo Unable to start. See tools\install_offline.bat and docs for help.
pause
exit /b 1
