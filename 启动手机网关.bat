@echo off
chcp 936 >nul
title 手机网关 - 目MU
cd /d "%~dp0"
"<PYTHON_EXE>" "phone\run_gateway.py"
echo.
echo 网关已退出。按任意键关闭窗口。
pause >nul
