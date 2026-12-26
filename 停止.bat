@echo off
title 停止结构选股台
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"
echo.
echo 服务已停止。重新启动：双击「启动.bat」或桌面图标。
ping -n 3 127.0.0.1 >nul
