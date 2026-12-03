@echo off
chcp 65001 >nul
title XJTU Reimbursement Assistant
cd /d "%~dp0"

set "PYEXE="
where python >nul 2>nul
if not errorlevel 1 set "PYEXE=python"
if not defined PYEXE if exist "E:\Python\python.exe" set "PYEXE=E:\Python\python.exe"
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"

if not defined PYEXE (
  echo.
  echo [ERROR] Python not found.
  echo Please install Python 3.10+ or edit PYEXE in this file.
  echo.
  pause
  exit /b 1
)

echo Starting XJTU Reimbursement Assistant ...
"%PYEXE%" "app\server.py"
echo.
echo Server stopped.
pause
