@echo off
setlocal
cd /d "%~dp0.." || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONPATH=%CD%\data\local\wp4b\deps;%CD%"
set "target=data\local\wp4b\target"
if not exist "%target%" mkdir "%target%"
if /i "%~1"=="status" goto status
set "minutes=180"
if /i "%~1"=="initial" set "minutes=600"
if not "%~1"=="" if /i not "%~1"=="initial" exit /b 2
call conda run --no-capture-output -n pytorch-gpu python -B -m backend.scripts.refresh_rents --collect --minutes %minutes% >>"%target%\refresh.log" 2>&1
exit /b %ERRORLEVEL%
:status
call conda run --no-capture-output -n pytorch-gpu python -B -m backend.scripts.refresh_rents --status
exit /b %ERRORLEVEL%
