@echo off
chcp 936 >nul
title 家庭助手 - QQ 桥接
cd /d "%~dp0"
echo 正在启动桥接服务（QQ 里用 /家 找助手）...
"<PYTHON_EXE>" bridge\assistant_bridge.py
pause