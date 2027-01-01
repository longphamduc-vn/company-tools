@echo off
setlocal
title Mail Rule Studio
cd /d "%~dp0"

echo [Mail Rule Studio] Starting local server...

where py >nul 2>nul
if %ERRORLEVEL% equ 0 (
    py -3.12 main.py %*
    if %ERRORLEVEL% equ 0 goto :eof
    py -3 main.py %*
    goto :check_err
)

python main.py %*

:check_err
if %ERRORLEVEL% neq 0 (
    echo.
    echo ========================================================
    echo Khong the khoi chay Mail Rule Studio.
    echo Hay cai dat thu vien bang lenh:
    echo     py -3.12 -m pip install -r requirements.txt
    echo ========================================================
    pause
)
