@echo off
setlocal
cd /d "%~dp0"
set "URL=http://127.0.0.1:8787"
call :ready && goto open
if not exist "%~dp0StrataLauncher.exe" goto failed
start "" "%~dp0StrataLauncher.exe" --background
for /l %%i in (1,1,12) do (
    call :ready && goto open
    timeout /t 1 /nobreak >nul
)
:failed
echo StrataLauncher is unavailable on port 8787.
pause
exit /b 1
:ready
curl.exe --noproxy "*" -fs --max-time 2 "%URL%/api/health" >nul
exit /b %errorlevel%
:open
start "" "%URL%/index.html"
exit /b 0
