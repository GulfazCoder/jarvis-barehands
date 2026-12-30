@echo off
cd /d "%~dp0"
start "" /min cmd /c run.bat
timeout /t 2 /nobreak >nul
start "" chrome --app=http://127.0.0.1:8794/stage.html
