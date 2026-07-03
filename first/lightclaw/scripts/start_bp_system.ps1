<#
.SYNOPSIS
    一键启动血压计 + LightClaw 系统
.EXAMPLE
    .\start_bp_system.ps1 -DryRun
    .\start_bp_system.ps1 -DeviceName FSRKB_BT-001
#>

param(
    [switch]$DryRun,
    [string]$DeviceName = "FSRKB_BT-001",
    [string]$DeviceAddr = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$ServicesDir = Join-Path $ProjectRoot "services"

$PythonExe = "python"
$Processes = @()

function Start-Service {
    param(
        [string]$Name,
        [string]$FilePath,
        [string[]]$Arguments
    )
    Write-Host "[launcher] starting $Name ..." -ForegroundColor Cyan
    $argStr = $Arguments -join " "
    Write-Host "[launcher]   $PythonExe $FilePath $argStr" -ForegroundColor Gray

    $proc = Start-Process -FilePath $PythonExe `
        -ArgumentList (@($FilePath) + $Arguments) `
        -NoNewWindow `
        -PassThru

    $script:Processes += $proc
    Write-Host "[launcher]   PID=$($proc.Id)" -ForegroundColor Green
    Start-Sleep -Seconds 2
    return $proc
}

function Stop-AllServices {
    Write-Host "[launcher] stopping all services..." -ForegroundColor Yellow
    foreach ($proc in $script:Processes) {
        if (-not $proc.HasExited) {
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        }
    }
    Write-Host "[launcher] done." -ForegroundColor Green
}

Write-Host ""
Write-Host "========================================" -ForegroundColor Yellow
Write-Host "  Blood Pressure + LightClaw System" -ForegroundColor Yellow
Write-Host "========================================" -ForegroundColor Yellow
Write-Host ""

# 1. BP BLE Bridge
$bpArgs = @("--device-name", $DeviceName)
if ($DeviceAddr) {
    $bpArgs += @("--device-addr", $DeviceAddr)
}
if ($DryRun) {
    $bpArgs += "--dry-run"
    Write-Host "[launcher] DRY-RUN mode: no real BLE device needed" -ForegroundColor Magenta
}
$bpScript = Join-Path $ServicesDir "bp_ble_bridge.py"
Start-Service -Name "bp_ble_bridge" -FilePath $bpScript -Arguments $bpArgs

# 2. Robot Gateway
$gwScript = Join-Path $ServicesDir "robot_gateway.py"
Start-Service -Name "robot_gateway" -FilePath $gwScript -Arguments @()

# 3. LightClaw Bridge (optional)
$bridgeScript = Join-Path $ServicesDir "lightclaw_bridge.py"
if (Test-Path $bridgeScript) {
    Start-Service -Name "lightclaw_bridge" -FilePath $bridgeScript -Arguments @()
}

Write-Host ""
Write-Host "========================================" -ForegroundColor Green
Write-Host "  All services started!" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Green
Write-Host ""
Write-Host "  BP BLE Bridge:    http://127.0.0.1:5033" -ForegroundColor White
Write-Host "  Robot Gateway:    http://127.0.0.1:5022" -ForegroundColor White
Write-Host "  LightClaw Bridge: http://127.0.0.1:5011" -ForegroundColor White
Write-Host ""
Write-Host "  Test commands:" -ForegroundColor Yellow
Write-Host "    curl http://127.0.0.1:5033/health" -ForegroundColor Gray
Write-Host "    curl http://127.0.0.1:5022/health" -ForegroundColor Gray
Write-Host "    curl -X POST http://127.0.0.1:5033/start" -ForegroundColor Gray
Write-Host "    curl http://127.0.0.1:5033/latest" -ForegroundColor Gray
Write-Host ""
Write-Host "  Press Ctrl+C to stop all services." -ForegroundColor Yellow
Write-Host ""

# 等待 Ctrl+C
# PS 5.1: trap 捕获 Ctrl+C 的 PipelineStoppedException，确保清理子进程
trap {
    Stop-AllServices
    break
}
while ($true) { Start-Sleep -Seconds 1 }
