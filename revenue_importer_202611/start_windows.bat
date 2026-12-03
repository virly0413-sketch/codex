@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    py -3 -m venv .venv
    if errorlevel 1 goto fail
)
"%PYTHON_EXE%" -c "import openpyxl, googleapiclient, google_auth_oauthlib, requests"
if errorlevel 1 (
    "%PYTHON_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 goto fail
)
"%PYTHON_EXE%" app.py
if errorlevel 1 goto fail
exit /b 0
:fail
echo.
echo 启动失败，请保留此窗口并查看上方错误。
echo 请确认已安装 Python 3.11 或更新版本，并已联网。
pause
exit /b 1
