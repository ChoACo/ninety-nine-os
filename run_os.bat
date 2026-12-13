@echo off
setlocal
cd /d "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" -m nnos.hud.app
endlocal
exit /b 0
