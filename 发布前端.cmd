@echo off
cd /d "%~dp0"
start "" /wait "%~dp0StrataLauncher.exe" --publish-ui
exit /b %errorlevel%
