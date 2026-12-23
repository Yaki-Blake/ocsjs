@echo off
chcp 65001 >nul
title OCS Answer Service - Log Edition
cd /d "%~dp0"
echo ============================================================
echo   OCS Answer Service - Log Enhanced
echo   Prints: Question / Options / Your Choice / Correct Answer
echo   Log file: %~dp0log\answer_detail.log
echo   Close this window to stop the service.
echo ============================================================
echo.
python "%~dp0answer_service.py"
if errorlevel 1 (
  echo.
  echo [ERROR] Service failed to start. Make sure Python is in PATH.
  pause
)
