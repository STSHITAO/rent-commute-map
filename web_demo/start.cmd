@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONPATH=%CD%\data\local\wp4b\deps;%CD%"
echo Starting the local demo on http://127.0.0.1:8787/
call conda run --no-capture-output -n pytorch-gpu python -B -m uvicorn web_demo.server:app --host 127.0.0.1 --port 8787 --no-access-log
if errorlevel 1 pause
