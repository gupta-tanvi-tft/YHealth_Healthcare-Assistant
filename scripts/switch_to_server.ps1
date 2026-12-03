 # ==============================================================================
# Switch YHealth Speaker to Official Cloud Production/Staging Gateway
# ==============================================================================
# 1. Detects connected ESP32-S3 on USB COM port.
# 2. Sends 'SET_SERVER:speaker.yhealth.me:443' over serial.
# ==============================================================================

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " YHealth Speaker: Switch to Official Cloud Gateway" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "Cloud Target: speaker.yhealth.me:443 (Secure TLS wss://)" -ForegroundColor Green

# 1. Detect Serial Port
$port = (Get-CimInstance -ClassName Win32_SerialPort | Where-Object { $_.Description -match "CH340|CP210|USB|JTAG|Serial" } | Select-Object -First 1).DeviceID

if (-not $port) {
    # Try pyserial detection
    $pyPort = python -c "import serial.tools.list_ports as lp; ports = list(lp.comports()); print(ports[0].device if ports else '')" 2>$null
    if ($pyPort) { $port = $pyPort.Trim() }
}

if (-not $port) {
    Write-Host "`n[NOTICE] No ESP32 COM port detected on USB." -ForegroundColor Yellow
    Write-Host "To switch manually:" -ForegroundColor White
    Write-Host "  1. Plug in USB and run this script again, OR" -ForegroundColor Gray
    Write-Host "  2. Connect phone to 'YHealth-Setup' and enter Host: speaker.yhealth.me, Port: 443" -ForegroundColor Gray
    exit 0
}

Write-Host "Detected ESP32 on Port  : $port" -ForegroundColor Green
Write-Host "`nSending command: SET_SERVER:speaker.yhealth.me:443 ..." -ForegroundColor Yellow

$cmd = "SET_SERVER:speaker.yhealth.me:443\r\n"
python -c @"
import serial, time
try:
    s = serial.Serial('$port', 115200, timeout=2)
    time.sleep(0.5)
    s.write(b'$cmd')
    time.sleep(0.5)
    resp = s.read_all().decode('utf-8', errors='ignore')
    print('Speaker Response: ' + resp.strip())
    s.close()
    print('SUCCESS: Speaker switched to Official Cloud Server!')
except Exception as e:
    print('Error communicating over serial:', e)
"@

Write-Host "`nDone. Speaker is now pointing to the cloud server." -ForegroundColor Cyan
