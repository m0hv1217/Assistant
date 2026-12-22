@echo off
title 家庭助手 - 启动设置
cd /d "%~dp0"
echo.
echo   正在打开启动设置页面：http://127.0.0.1:8090/
echo   关闭这个窗口即停止启动器（已经启动的服务不受影响）
echo.
"<PYTHON_EXE>" launcher\run_launcher.py
pause
