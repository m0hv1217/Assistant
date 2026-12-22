@echo off
chcp 936 >nul
title 家庭助手 - 一键停止
cd /d "%~dp0"
echo.
echo   正在停掉家庭助手的所有进程：
echo   启动器 / 控制器 / 本机大模型 / ASR / CV / TTS / QQ 桥接
echo.
"<PYTHON_EXE>" stop_all.py %*
echo.
pause
