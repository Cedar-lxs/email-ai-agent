[CmdletBinding()]
param(
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Message)
    Write-Host $Message -ForegroundColor Cyan
}

function Assert-NativeSuccess {
    param([string]$Operation)
    if ($LASTEXITCODE -ne 0) {
        throw "$Operation failed with exit code $LASTEXITCODE."
    }
}

function Get-ListeningProcessIds {
    param([int]$LocalPort)

    $netstat = Join-Path $env:SystemRoot "System32\netstat.exe"
    $processIds = @()
    foreach ($line in (& $netstat -ano -p tcp)) {
        $columns = @($line.Trim() -split "\s+")
        if ($columns.Count -lt 5 -or $columns[3] -ne "LISTENING") {
            continue
        }
        if ($columns[1] -notmatch ":(\d+)$" -or [int]$Matches[1] -ne $LocalPort) {
            continue
        }
        $processIds += [int]$columns[4]
    }
    return @($processIds | Sort-Object -Unique)
}

try {
    $projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
    $webApp = Join-Path $projectRoot "web_app.py"
    $requirements = Join-Path $projectRoot "requirements.txt"
    $frontendRoot = Join-Path $projectRoot "frontend"
    $distIndex = Join-Path $projectRoot "src\email_agent\web\dist\index.html"
    Set-Location $projectRoot

    if ($Port -le 0) {
        $parsedPort = 0
        if ($env:WEB_PORT -and [int]::TryParse($env:WEB_PORT, [ref]$parsedPort)) {
            $Port = $parsedPort
        } else {
            $Port = 8765
        }
    }
    if ($Port -lt 1 -or $Port -gt 65535) {
        throw "WEB_PORT must be between 1 and 65535."
    }
    $webUrl = "http://127.0.0.1:$Port"

    Write-Host "========================================"
    Write-Host "Email AI Agent - Starting latest version"
    Write-Host "========================================"
    Write-Host

    $pythonCandidates = @()
    if ($env:EMAIL_AGENT_PYTHON) {
        $pythonCandidates += $env:EMAIL_AGENT_PYTHON
    }
    $pythonCandidates += Join-Path $projectRoot ".venv\Scripts\python.exe"
    $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($pythonCommand) {
        $pythonCandidates += $pythonCommand.Source
    }
    $pythonExe = $pythonCandidates |
        Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } |
        Select-Object -First 1
    if (-not $pythonExe) {
        throw "Python was not found. Install Python 3.10+ or set EMAIL_AGENT_PYTHON."
    }

    Write-Step "[1/4] Checking Python environment..."
    & $pythonExe -c "import flask, yaml, httpx, dotenv, docx, openpyxl, pypdf" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[Info] Installing Python dependencies..."
        & $pythonExe -m pip install -r $requirements
        Assert-NativeSuccess "Python dependency installation"
    }

    Write-Step "[2/4] Checking frontend version..."
    $needsFrontendBuild = -not (Test-Path -LiteralPath $distIndex -PathType Leaf)
    if (-not $needsFrontendBuild) {
        $distTime = (Get-Item -LiteralPath $distIndex).LastWriteTimeUtc
        $frontendInputs = @(
            Get-ChildItem -LiteralPath (Join-Path $frontendRoot "src") -Recurse -File -ErrorAction SilentlyContinue
        )
        foreach ($name in @("index.html", "package.json", "package-lock.json", "vite.config.js")) {
            $inputPath = Join-Path $frontendRoot $name
            if (Test-Path -LiteralPath $inputPath -PathType Leaf) {
                $frontendInputs += Get-Item -LiteralPath $inputPath
            }
        }
        foreach ($inputFile in $frontendInputs) {
            if ($inputFile.LastWriteTimeUtc -gt $distTime) {
                $needsFrontendBuild = $true
                break
            }
        }
    }

    if ($needsFrontendBuild) {
        Write-Host "[Info] Frontend changes detected. Rebuilding..."
        $nodeCommand = Get-Command node.exe -ErrorAction SilentlyContinue
        if (-not $nodeCommand) {
            throw "The frontend must be rebuilt, but Node.js was not found."
        }

        $viteCli = Join-Path $frontendRoot "node_modules\vite\bin\vite.js"
        Push-Location $frontendRoot
        try {
            if (Test-Path -LiteralPath $viteCli -PathType Leaf) {
                & $nodeCommand.Source $viteCli "build"
                Assert-NativeSuccess "Frontend build"
            } else {
                $npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue
                if (-not $npmCommand) {
                    throw "npm was not found, so frontend dependencies cannot be installed."
                }
                & $npmCommand.Source "ci"
                Assert-NativeSuccess "Frontend dependency installation"
                $npmBuildArgs = @("run", "build")
                & $npmCommand.Source @npmBuildArgs
                Assert-NativeSuccess "Frontend build"
            }
        } finally {
            Pop-Location
        }
    }

    Write-Step "[3/4] Checking for an existing service..."
    $listenerProcessIds = @(Get-ListeningProcessIds -LocalPort $Port)
    if ($listenerProcessIds.Count -gt 0) {
        $isProjectServer = $false
        try {
            $status = Invoke-RestMethod -Uri "$webUrl/api/auth/status" -TimeoutSec 3
            $isProjectServer = $status.PSObject.Properties.Name -contains "setup_required"
        } catch {
            $isProjectServer = $false
        }

        if (-not $isProjectServer) {
            $ownerList = $listenerProcessIds -join ", "
            throw "Port $Port is used by another program with PID $ownerList. Stop it or set another WEB_PORT."
        }

        $ownerList = $listenerProcessIds -join ", "
        Write-Host "[Info] Stopping previous project service PID(s): $ownerList..."
        foreach ($processId in $listenerProcessIds) {
            Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
        }
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            Start-Sleep -Milliseconds 150
            $remainingProcessIds = @(Get-ListeningProcessIds -LocalPort $Port)
            if ($remainingProcessIds.Count -eq 0) {
                break
            }
        }
        if (@(Get-ListeningProcessIds -LocalPort $Port).Count -gt 0) {
            throw "The previous service did not stop in time. Try again shortly."
        }
    }

    Write-Step "[4/4] Starting Web service..."
    Write-Host
    Write-Host "========================================"
    Write-Host "Latest Web address: $webUrl"
    Write-Host "Create the administrator account in the browser on first use."
    Write-Host "Press Ctrl+C to stop the service."
    Write-Host "========================================"
    Write-Host

    $env:WEB_PORT = [string]$Port
    & $pythonExe $webApp
    if ($LASTEXITCODE -eq -1) {
        exit 0
    }
    Assert-NativeSuccess "Web service"
    exit 0
} catch {
    Write-Host "[Error] $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
