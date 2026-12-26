@echo off
title structure-scan
cd /d "%~dp0"
start "" pythonw "%~dp0app.py"
ping -n 3 127.0.0.1 >nul
