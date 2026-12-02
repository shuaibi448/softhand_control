@echo off
setlocal
cd /d "%~dp0.."
set "GESTURE_PYTHON=.venv\Scripts\python.exe"
set "GESTURE_CONDA_ROOT=%USERPROFILE%\miniconda3"
if not exist "%GESTURE_CONDA_ROOT%\envs\shoushi\python.exe" goto legacy_venv
call "%GESTURE_CONDA_ROOT%\condabin\conda.bat" activate shoushi
if errorlevel 1 goto failed
set "GESTURE_PYTHON=%CONDA_PREFIX%\python.exe"
goto install

:legacy_venv
if not exist ".venv\Scripts\python.exe" (
  py -3.11 -X utf8 -B -m venv .venv
  if errorlevel 1 goto failed
)

:install
set "PYTHONNOUSERSITE=1"
rem 2026-10-26: downloads/ wheels removed; install from online mirrors (Tsinghua first, USTC fallback).
"%GESTURE_PYTHON%" -s -X utf8 -B -m pip install --no-cache-dir --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
if not errorlevel 1 goto install_ok
"%GESTURE_PYTHON%" -s -X utf8 -B -m pip install --no-cache-dir --disable-pip-version-check -i https://pypi.mirrors.ustc.edu.cn/simple -r requirements.txt
if errorlevel 1 goto failed
:install_ok
"%GESTURE_PYTHON%" -s -X utf8 -B main.py --check
if errorlevel 1 goto failed
if not "%~1"=="--from-launcher" pause
exit /b 0

:failed
echo Dependency setup failed. Python 3.11 x64 and network access (Tsinghua/USTC mirror) are required.
if not "%~1"=="--from-launcher" pause
exit /b 1
