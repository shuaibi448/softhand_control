@echo off
setlocal
cd /d "%~dp0"
set "PYTHONNOUSERSITE=1"
set "GRASP_PYTHON=%USERPROFILE%\miniconda3\envs\shoushi\python.exe"
set "GRASP_PYTHONW=%USERPROFILE%\miniconda3\envs\shoushi\pythonw.exe"
if exist "%GRASP_PYTHON%" goto ready
set "GRASP_PYTHON=%~dp0.venv\Scripts\python.exe"
set "GRASP_PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
if exist "%GRASP_PYTHON%" goto ready
echo Python environment missing. See docs or tools\install_offline.bat.
pause
exit /b 1
:ready
if not "%~1"=="" goto console
"%GRASP_PYTHON%" -s -X utf8 -B -c "import cv2,numpy,webview" >nul 2>&1
if errorlevel 1 goto failed
start "" "%GRASP_PYTHONW%" -s -X utf8 -B -m object_grasp.app
exit /b 0
:console
"%GRASP_PYTHON%" -s -X utf8 -B -m object_grasp.app %*
exit /b %errorlevel%
:failed
echo Unable to start. Check shoushi dependencies and logs\object_grasp.
pause
exit /b 1
