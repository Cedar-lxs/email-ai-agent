@echo off
setlocal EnableExtensions
chcp 65001 >nul

cd /d "%~dp0"
if errorlevel 1 (
    echo [错误] 无法进入项目目录：%~dp0
    pause
    exit /b 1
)

set "LAUNCHER=%~dp0scripts\start_web.ps1"
if not exist "%LAUNCHER%" (
    echo [错误] 缺少启动文件：%LAUNCHER%
    pause
    exit /b 1
)

set "POWERSHELL_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%POWERSHELL_EXE%" set "POWERSHELL_EXE=powershell.exe"

"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%LAUNCHER%"
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" pause
exit /b %EXIT_CODE%
