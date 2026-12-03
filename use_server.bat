@echo off
setlocal
title Switch Speaker to CLOUD Server
echo ========================================================
echo  YHealth Speaker: Switch to CLOUD Server (speaker.yhealth.me)
echo ========================================================

set PYTHON_EXE=
if exist "C:\Users\tanvi-admin\.espressif\python_env\idf5.5_py3.11_env\Scripts\python.exe" (
    set PYTHON_EXE=C:\Users\tanvi-admin\.espressif\python_env\idf5.5_py3.11_env\Scripts\python.exe
) else if exist "C:\Espressif\tools\python\python.exe" (
    set PYTHON_EXE=C:\Espressif\tools\python\python.exe
) else (
    set PYTHON_EXE=python
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\switch_to_server.ps1"
if %ERRORLEVEL% neq 0 (
    echo.
    pause
    exit /b %ERRORLEVEL%
)

echo.
echo Rebooting speaker to apply CLOUD Server mode...
"%PYTHON_EXE%" -c "import serial, serial.tools.list_ports as lp, time; ports = list(lp.comports()); p = ports[0].device if ports else ''; s = serial.Serial(p, 115200, timeout=1) if p else None; (setattr(s, 'dtr', False), setattr(s, 'rts', True), time.sleep(0.1), setattr(s, 'rts', False), s.close(), print('[OK] Speaker rebooted on ' + p)) if s else None"
echo.
pause
