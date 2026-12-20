@echo off
:: Mynoo Web Server — Windows Service Installer (NSSM)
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

cd /d "%~dp0.."
set "REPO_ROOT=%CD%"
set "SERVICE_NAME=Mynoo"
set "PYTHON_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"

echo.
echo  ======================================================
echo    Registering '%SERVICE_NAME%' as a Windows Service
echo  ======================================================
echo.

if not exist "%PYTHON_EXE%" (
    echo  [ERROR] Python not found at: %PYTHON_EXE%
    echo  Please set up your .venv first by running web\start.cmd.
    echo.
    pause
    exit /b 1
)

:: Check for nssm
where nssm >nul 2>&1
if %errorlevel% neq 0 (
    echo  [INFO] NSSM not found in PATH. Trying to install via winget...
    where winget >nul 2>&1
    if !errorlevel! equ 0 (
        winget install NSSM.NSSM --accept-package-agreements --accept-source-agreements
    )
)

where nssm >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo  [ERROR] nssm.exe was not found in PATH.
    echo  Please install NSSM by running:
    echo      winget install NSSM.NSSM
    echo  or download nssm.exe from https://nssm.cc/download and place it in C:\Windows\System32.
    echo.
    pause
    exit /b 1
)

:: Create logs directory
if not exist "%REPO_ROOT%\web\logs" mkdir "%REPO_ROOT%\web\logs"

echo  Installing service '%SERVICE_NAME%'...
nssm install "%SERVICE_NAME%" "%PYTHON_EXE%" "web\server.py"
nssm set "%SERVICE_NAME%" AppDirectory "%REPO_ROOT%"
nssm set "%SERVICE_NAME%" Description "Mynoo Web Companion Assessment Server"
nssm set "%SERVICE_NAME%" Start SERVICE_AUTO_START
nssm set "%SERVICE_NAME%" AppRestartDelay 5000
nssm set "%SERVICE_NAME%" AppStdout "%REPO_ROOT%\web\logs\service.log"
nssm set "%SERVICE_NAME%" AppStderr "%REPO_ROOT%\web\logs\error.log"

echo.
echo  Starting service '%SERVICE_NAME%'...
nssm start "%SERVICE_NAME%"

echo.
echo  ======================================================
echo   SUCCESS: Service '%SERVICE_NAME%' registered and started!
echo   - It will start automatically when the computer boots.
echo   - URL: http://localhost:8080
echo   - Logs: %REPO_ROOT%\web\logs
echo  ======================================================
echo.
pause
