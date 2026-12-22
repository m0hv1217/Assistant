@echo off
chcp 936 >nul
title 蜂群 HiveLink - 停止
cd /d "%~dp0"
echo.
echo   正在停止蜂群 HiveLink 进程...
powershell -NoProfile -Command "$f = 'Name=''python.exe'' OR Name=''pythonw.exe'''; $rx = 'hive[\\/]run_hive\.py'; $p = @(Get-CimInstance Win32_Process -Filter $f | Where-Object { $_.CommandLine -match $rx }); if ($p.Count -eq 0) { exit 0 }; $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Milliseconds 300; $left = @(Get-CimInstance Win32_Process -Filter $f | Where-Object { $_.CommandLine -match $rx }); if ($left.Count -eq 0) { exit 2 } else { exit 3 }"
if "%errorlevel%"=="0" goto :notrunning
if "%errorlevel%"=="2" goto :stopped
echo   停止蜂群失败，请手动关闭「启动蜂群.bat」窗口。
goto :wait
:notrunning
echo   蜂群没在跑。
goto :wait
:stopped
echo   已停止蜂群进程。
:wait
echo.
ping -n 3 127.0.0.1 >nul
pause
