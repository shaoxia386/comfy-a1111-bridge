@echo off
rem ComfyUI -> A1111 (/sdapi/v1) bridge. Double-click to run.
rem Looks for ComfyUI (COMFYUI_ROOT env var, or the usual install places) and
rem starts it if needed, then serves the A1111-compatible API on port 7860.
rem Point your client at http://127.0.0.1:7860
rem Extra args pass through, e.g.:
rem   start.bat --port 7861 --comfy http://192.168.1.10:8188 --no-spawn
rem NOTE: this file must keep CRLF line endings (.gitattributes enforces that).
rem ASCII only here, to avoid codepage trouble inside the batch file itself.

title ComfyUI A1111 bridge
cd /d "%~dp0"
chcp 65001 >nul 2>nul
set "PYTHONIOENCODING=utf-8"

set "PY=python"
where %PY% >nul 2>nul
if errorlevel 1 (
  echo Python 3.9+ not found in PATH. Install it from python.org first.
  echo An Anaconda / ComfyUI bundle python.exe also works - set PY to its full path.
  pause
  exit /b 1
)

%PY% "%~dp0comfy_a1111.py" %*

echo.
echo bridge stopped.
pause
