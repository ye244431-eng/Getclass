param(
    [string]$OutputDir = "",
    [string]$AppVersion = "1.0.1",
    [switch]$SkipElectron
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
if (-not $OutputDir) {
    $OutputDir = Join-Path $ProjectRoot "release-artifacts"
}
$BuildRoot = Join-Path $env:TEMP "hnfnu-monitor-build"
$VenvDir = Join-Path $BuildRoot "venv"
$PyiBuild = Join-Path $BuildRoot "pyi-build"
$PyiDist = Join-Path $BuildRoot "pyi-dist"
$ElecOut = Join-Path $BuildRoot "electron-dist"

if (-not (Test-Path $VenvDir)) {
    uv venv $VenvDir
    uv pip install --python "$VenvDir\Scripts\python.exe" -r (Join-Path $ProjectRoot "requirements.txt") pyinstaller
}

& "$VenvDir\Scripts\pyinstaller.exe" --noconfirm --clean `
    --workpath $PyiBuild `
    --distpath $PyiDist `
    (Join-Path $PSScriptRoot "hnfnu-monitor.spec")

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

# 1. Portable core dynamic zip
$CoreZip = Join-Path $OutputDir "hnfnu-monitor-windows-amd64-dynamic.zip"
if (Test-Path $CoreZip) { Remove-Item -Force $CoreZip }
Compress-Archive -Path "$PyiDist\hnfnu-monitor" -DestinationPath $CoreZip -CompressionLevel Optimal

# 2. Inno Setup installer helper
$IsccCandidates = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
)
$Iscc = $IsccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($Iscc) {
    & $Iscc "/DDistDir=$PyiDist\hnfnu-monitor" "/DOutputDir=$OutputDir" "/DAppVersion=$AppVersion" "/DExeName=hnfnu-monitor.exe" "/DInstallSubDir=hnfnu-monitor" "/DAppId={{7B64C5A1-9E3A-4C7D-8D51-6A9F08E3E210}" "/DOutputBase=hnfnu-monitor-windows-amd64-Setup-$AppVersion" (Join-Path $PSScriptRoot "hnfnu-monitor.iss")
}

# 3. Electron standalone desktop zip + installer
if (-not $SkipElectron) {
    if (-not $env:ELECTRON_MIRROR) {
        $env:ELECTRON_MIRROR = "https://npmmirror.com/mirrors/electron/"
    }
    Push-Location (Join-Path $ProjectRoot "electron")
    try {
        if (-not (Test-Path "node_modules")) {
            npm install --no-audit --no-fund
        }
        if (Test-Path $ElecOut) { Remove-Item -Recurse -Force $ElecOut }
        node package-electron.mjs --platform win32 --arch x64 --version $AppVersion --backend "$PyiDist\hnfnu-monitor" --out $ElecOut
    } finally {
        Pop-Location
    }
    $ElecAppDir = (Get-ChildItem -Directory "$ElecOut\hnfnu-monitor-electron-*" | Select-Object -First 1).FullName
    $ElecZip = Join-Path $OutputDir "hnfnu-monitor-electron-windows-amd64.zip"
    if (Test-Path $ElecZip) { Remove-Item -Force $ElecZip }
    Compress-Archive -Path $ElecAppDir -DestinationPath $ElecZip -CompressionLevel Optimal
    if ($Iscc) {
        & $Iscc "/DDistDir=$ElecAppDir" "/DOutputDir=$OutputDir" "/DAppVersion=$AppVersion" "/DExeName=hnfnu-monitor-electron.exe" "/DAppTitle=HNFNU 选课监控工作台 (Electron)" "/DInstallSubDir=hnfnu-monitor-electron" "/DAppId={{9C2F1E4B-5A78-4D22-B390-3E8F64A1D729}" "/DOutputBase=hnfnu-monitor-electron-windows-amd64-Setup-$AppVersion" (Join-Path $PSScriptRoot "hnfnu-monitor.iss")
    }
}

# 4. Generate SHA256SUMS.txt
$HashLines = Get-ChildItem -File $OutputDir | Where-Object { $_.Name -ne "SHA256SUMS.txt" } | Sort-Object Name | ForEach-Object {
    $hash = (Get-FileHash -Algorithm SHA256 -Path $_.FullName).Hash.ToLowerInvariant()
    "$hash  $($_.Name)"
}
Set-Content -Path (Join-Path $OutputDir "SHA256SUMS.txt") -Value $HashLines -Encoding ASCII
Write-Host "所有安装包已更新到: $OutputDir"
