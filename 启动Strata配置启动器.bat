@echo off
chcp 65001 >nul
title Strata配置启动器
cd /d "%~dp0"

netstat -ano | findstr ":8787" | findstr "LISTENING" >nul
if %errorlevel%==0 (
    start "" "http://127.0.0.1:8787/"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0server.py"
    exit /b 0
)

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 python，请先安装 Python 3 并加入 PATH。
    pause
    exit /b 1
)

start "" /min python "%~dp0server.py"
exit /b 0
