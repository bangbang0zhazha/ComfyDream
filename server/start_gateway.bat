@echo off
chcp 65001 >nul
cd /d "%~dp0"
if "%COMFY_PYTHON%"=="" set "COMFY_PYTHON=python"
echo Starting ComfyDream gateway on port 8189 (COMFY_GATEWAY_KEY %COMFY_GATEWAY_KEY%)
echo ComfyUI backend: %COMFY_BASE% (default http://127.0.0.1:8188)
"%COMFY_PYTHON%" gateway.py
pause
