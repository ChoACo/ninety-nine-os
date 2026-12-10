@echo off
cd /d "%~dp0"
set NNOS_APP_ROOT=D:\OS\data_damine
set NNOS_MODEL_CACHE_ROOT=D:\OS\data\model_cache
set NNOS_PLAIN_DESCRIPTION=1
set PYTHONPATH=%~dp0src
"%~dp0.venv\Scripts\python.exe" -m nnos.hud.damine_uploader_app
