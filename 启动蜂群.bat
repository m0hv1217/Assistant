@echo off
chcp 936 >nul
title 蜂群 HiveLink - 家庭助手
cd /d "%~dp0"
echo.
echo   正在启动蜂群 HiveLink...
echo   管理页：http://127.0.0.1:8941/  （第一次使用请在管理页与手机/平板配对）
echo   关闭这个窗口即停止蜂群；想优雅停服请按 Ctrl+C。
echo.
if exist "hive_data\identity.json" (
  "<PYTHON_EXE>" "hive\run_hive.py" --data-dir hive_data
) else (
  "<PYTHON_EXE>" "hive\run_hive.py"
)
echo.
echo 蜂群已退出。按任意键关闭窗口。
pause >nul
