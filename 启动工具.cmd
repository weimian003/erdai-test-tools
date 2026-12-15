@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "dist\v1.5.0\ROS测试工具.exe" (
    start "" "dist\v1.5.0\ROS测试工具.exe"
) else (
    python main.py
    if errorlevel 1 pause
)
