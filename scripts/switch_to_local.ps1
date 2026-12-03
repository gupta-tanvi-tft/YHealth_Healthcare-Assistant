# ==============================================================================
# Switch YHealth Speaker to Local Development Backend
# ==============================================================================
# 1. Finds your computer's active Wi-Fi IPv4 address.
# 2. Detects connected ESP32-S3 on USB COM port.
# 3. Sends 'SET_SERVER:<IP>:8008' over serial without recompiling firmware.
# ==============================================================================

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " YHealth Speaker: Switch to Local Development Gateway" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

# 1. Detect Wi-Fi IP
$wifiIp = (Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias "*Wi-Fi*", "*Wireless*" -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike "169.254*" } | Select-Object -First 1).IPAddress

if (-not $wifiIp) {
    # Fallback to any active non-loopback IPv4
    $wifiIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254*" } | Select-Object -First 1).IPAddress
}

if (-not $wifiIp) {
    Write-Host "[ERROR] Could not determine local IP address. Please check your Wi-Fi connection." -ForegroundColor Red
    exit 1
}

Write-Host "Detected Local Wi-Fi IP : $wifiIp" -ForegroundColor Green
Write-Host "Local Target            : ${wifiIp}:8008 (Plain ws://)" -ForegroundColor Green

# 2. Detect Serial Port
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
    Write-Host "  2. Connect phone to 'YHealth-Setup' and enter Host: $wifiIp, Port: 8008" -ForegroundColor Gray
    exit 0
}

Write-Host "Detected ESP32 on Port  : $port" -ForegroundColor Green
Write-Host "`nSending command: SET_SERVER:${wifiIp}:8008 ..." -ForegroundColor Yellow

$cmd = "SET_SERVER:${wifiIp}:8008\r\n"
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
    print('SUCCESS: Speaker switched to Local Dev Backend!')
except Exception as e:
    print('Error communicating over serial:', e)
"@

Write-Host "`nDone. Start your local server with: cd speaker-backend && python server.py" -ForegroundColor Cyan
