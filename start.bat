@echo off
chcp 65001 >nul
title XJTU Reimbursement Assistant
cd /d "%~dp0"

set "PYEXE="
where python >nul 2>nul && set "PYEXE=python"
if not defined PYEXE (where py >nul 2>nul && set "PYEXE=py -3")

if not defined PYEXE (
  echo.
  echo [ERROR] Python not found. Please install Python 3.10+ from python.org
  echo         and tick "Add Python to PATH" during setup.
  echo.
  pause
  exit /b 1
)

echo Starting XJTU Reimbursement Assistant ...
%PYEXE% "app\server.py"
echo.
echo Server stopped.
pause
