@echo off
chcp 65001 >nul
cd /d "%~dp0.."

echo [1/2] 安装打包工具 PyInstaller ...
python -m pip install --upgrade pyinstaller
if errorlevel 1 (
  echo 安装失败，请检查网络或 Python 环境。
  pause
  exit /b 1
)

echo [2/2] 开始打包 ...
python -m PyInstaller --noconfirm --clean --onedir --windowed --name XJTU-Reimburse ^
  --add-data "app\static;static" ^
  --icon "app\static\icon.png" ^
  --hidden-import fitz --hidden-import openpyxl --hidden-import sqlite3 ^
  --exclude-module pandas --exclude-module numpy --exclude-module PIL ^
  --exclude-module matplotlib --exclude-module scipy ^
  "app\server.py"
if errorlevel 1 (
  echo 打包失败。
  pause
  exit /b 1
)

echo.
echo 完成：dist\XJTU-Reimburse\XJTU-Reimburse.exe
echo 把 dist\XJTU-Reimburse 整个文件夹改名压缩，就是免安装版。
pause
