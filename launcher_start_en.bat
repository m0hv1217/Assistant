@echo off
title Assistant - Launcher
cd /d "%~dp0"
echo.
echo   Opening launcher page: http://127.0.0.1:8090/
echo   Close this window to stop the launcher (services keep running)
echo.
"<PYTHON_EXE>" launcher\run_launcher.py
pause
