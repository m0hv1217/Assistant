@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo  CV 服务启动器
echo ============================================================
echo.

REM 检查 Python 是否可用
python --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 未找到 python，请先激活虚拟环境
    pause
    exit /b 1
)

echo [启动] 运行 CV 服务...
echo [提示] 服务停止请按 Ctrl+C
echo.

python run_cv_service.py %*

echo.
echo [退出] CV 服务已停止
pause