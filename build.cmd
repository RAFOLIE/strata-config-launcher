@echo off
setlocal
cd /d "%~dp0"
cargo build --release --locked || exit /b 1
copy /Y "target\release\launcher_core.dll" "launcher_core.pyd" >nul || exit /b 1
