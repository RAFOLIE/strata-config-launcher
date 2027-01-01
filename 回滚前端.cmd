@echo off
cd /d "%~dp0"
start "" /wait "%~dp0StrataLauncher.exe" --rollback-ui
exit /b %errorlevel%
