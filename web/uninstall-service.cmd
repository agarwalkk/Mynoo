@echo off
:: Mynoo Web Server — Windows Service Uninstaller (NSSM)
:: Must be run as Administrator!
setlocal enabledelayedexpansion

net session >nul 2>&1
if %errorLevel% neq 0 (
    echo.
    echo  [ERROR] This script must be run as Administrator!
    echo  Please right-click this file and select 'Run as administrator'.
    echo.
    pause
    exit /b 1
)

set "SERVICE_NAME=Mynoo"

echo.
echo  ======================================================
echo    Removing '%SERVICE_NAME%' Windows Service
echo  ======================================================
echo.

where nssm >nul 2>&1
if %errorlevel% neq 0 (
    echo  [ERROR] nssm.exe is not found in PATH.
    pause
    exit /b 1
)

echo  Stopping '%SERVICE_NAME%'...
nssm stop "%SERVICE_NAME%"

echo  Removing '%SERVICE_NAME%'...
nssm remove "%SERVICE_NAME%" confirm

echo.
echo  Service '%SERVICE_NAME%' removed successfully.
echo.
pause
