@echo off
setlocal
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "HERE=%~dp0"
if exist "%HERE%.venv\Scripts\python.exe" (
  set "PY=%HERE%.venv\Scripts\python.exe"
) else (
  set "PY=python"
)
"%PY%" "%HERE%zx.py" %*
