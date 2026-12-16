$ErrorActionPreference = 'Stop'

$tokenPath = Join-Path $env:LOCALAPPDATA 'CheckinScheduler\token.clixml'
$logDir = Join-Path $env:LOCALAPPDATA 'CheckinScheduler\logs'
$logPath = Join-Path $logDir 'dispatch.log'
$pythonPath = 'E:\Anaconda\python.exe'

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Write-SchedulerLog([string]$Message) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz') $Message"
    Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
}

try {
    if (-not (Test-Path -LiteralPath $tokenPath)) {
        throw 'Saved GitHub token file is missing'
    }
    if (-not (Test-Path -LiteralPath $pythonPath)) {
        $pythonCommand = Get-Command python.exe -ErrorAction Stop
        $pythonPath = $pythonCommand.Source
    }

    $secureToken = Import-Clixml -LiteralPath $tokenPath
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    try {
        $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
        $env:CHECKIN_DISPATCH_TOKEN = $token
        $output = & $pythonPath (Join-Path $PSScriptRoot 'dispatch_checkin.py') 2>&1
        $exitCode = $LASTEXITCODE
        $output | ForEach-Object { Write-SchedulerLog ([string]$_) }
        exit $exitCode
    }
    finally {
        Remove-Item Env:CHECKIN_DISPATCH_TOKEN -ErrorAction SilentlyContinue
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}
catch {
    Write-SchedulerLog "[FAILED] $($_.Exception.Message)"
    exit 1
}
