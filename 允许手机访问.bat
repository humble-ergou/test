@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title Allow Phone Access
echo Requesting administrator permission to allow TCP 8765-8784 on this PC...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','%~dp0allow_firewall.ps1'"
echo.
echo If a User Account Control window appeared, click Yes and wait a few seconds.
pause
endlocal
