@echo off
setlocal
pushd "%~dp0" || exit /b 1
title JobPilot
if not exist ".venv\Scripts\python.exe" (
    echo Missing .venv. See README.md for first-time setup.
    pause
    popd
    exit /b 1
)
rem The launcher starts the configured local Embedding service before FastAPI and Streamlit.
".venv\Scripts\python.exe" -X utf8 scripts\start_jobpilot.py %*
set "result=%errorlevel%"
if not "%result%"=="0" pause
popd
exit /b %result%
