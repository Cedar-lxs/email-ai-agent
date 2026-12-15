@echo off
call "%~dp0scripts\frontend.bat" build
exit /b %errorlevel%
