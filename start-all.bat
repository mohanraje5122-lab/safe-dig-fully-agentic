@echo off
rem Start API, worker, frontend dev server and demo client in this window. Ctrl+C stops all.
cd /d "%~dp0"
"backend\.venv\Scripts\python.exe" run_all.py %*
