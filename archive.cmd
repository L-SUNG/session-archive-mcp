@echo off
setlocal
for %%c in (start stop restart status autostart remove-autostart) do if /i "%~1"=="%%c" goto manage
set "runtime=%~dp0.venv\Scripts\python.exe"
if exist "%runtime%" goto run
python -m venv "%~dp0.venv"
if errorlevel 1 exit /b 1
"%runtime%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 exit /b 1
:run
if "%~1"=="" goto serve
"%runtime%" "%~dp0server.py" %*
exit /b %errorlevel%
:serve
"%runtime%" "%~dp0server.py" serve
exit /b %errorlevel%
:manage
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0archive.ps1" %*
exit /b %errorlevel%
