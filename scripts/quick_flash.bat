@echo off
setlocal enabledelayedexpansion
title YHealth Speaker Quick Flasher
echo ========================================================
echo  YHealth Speaker: Quick Flasher (High Speed 460800 baud)
echo ========================================================
echo.

set SCRIPT_DIR=%~dp0
set ROOT_DIR=%SCRIPT_DIR%..\
set BIN_FILE=%ROOT_DIR%hardware\build\gemini_voice_assistant.bin

if not exist "%BIN_FILE%" (
    echo [ERROR] Firmware binary not found at:
    echo   %BIN_FILE%
    echo Please make sure the project is compiled.
    echo.
    pause
    exit /b 1
)

echo [OK] Found firmware binary: %BIN_FILE%

:: Find best Python executable (IDF python has esptool + pyserial guaranteed)
set PYTHON_EXE=
if exist "C:\Users\tanvi-admin\.espressif\python_env\idf5.5_py3.11_env\Scripts\python.exe" (
    set PYTHON_EXE=C:\Users\tanvi-admin\.espressif\python_env\idf5.5_py3.11_env\Scripts\python.exe
) else if exist "C:\Espressif\tools\python\python.exe" (
    set PYTHON_EXE=C:\Espressif\tools\python\python.exe
) else (
    set PYTHON_EXE=python
)

echo [INFO] Using Python: %PYTHON_EXE%
echo [INFO] Scanning for connected ESP32-S3 speaker...

set COM_PORT=
for /f "tokens=*" %%i in ('"%PYTHON_EXE%" -c "import serial.tools.list_ports as lp; ports = list(lp.comports()); print(ports[0].device if ports else '')" 2^>nul') do set COM_PORT=%%i

if "%COM_PORT%"=="" (
    echo.
    echo ========================================================
    echo  [ERROR] No ESP32-S3 detected on USB!
    echo ========================================================
    echo  1. Please plug the speaker into your laptop via USB.
    echo  2. If already plugged in, try another USB cable or port.
    echo  3. Make sure no other serial monitor (PuTTY/VSCode) is open.
    echo.
    pause
    exit /b 1
)

echo [OK] Detected ESP32-S3 on %COM_PORT%!
echo.
echo ========================================================
echo  Flashing firmware to %COM_PORT% at 460800 baud...
echo ========================================================
echo.

"%PYTHON_EXE%" -m esptool --chip esp32s3 -p %COM_PORT% -b 460800 write_flash 0x10000 "%BIN_FILE%"

if %ERRORLEVEL% equ 0 (
    echo.
    echo ========================================================
    echo  [SUCCESS] Flashed successfully!
    echo  The speaker is restarting and connecting now.
    echo ========================================================
) else (
    echo.
    echo ========================================================
    echo  [ERROR] Flashing failed!
    echo  Check if another program is using %COM_PORT%.
    echo ========================================================
)

echo.
pause
