param(
    [string]$ManagerUrl = "",
    [switch]$GuiLaunch
)

$ErrorActionPreference = "Stop"

try {
    function Show-LauncherError {
        param([Parameter(Mandatory = $true)][string]$Message)

        if ($GuiLaunch) {
            Add-Type -AssemblyName System.Windows.Forms
            [void][System.Windows.Forms.MessageBox]::Show(
                $Message,
                "Warehouse Remote Manager",
                [System.Windows.Forms.MessageBoxButtons]::OK,
                [System.Windows.Forms.MessageBoxIcon]::Error
            )
        } else {
            Write-Host ""
            Write-Host "Warehouse Remote Manager failed:" -ForegroundColor Red
            Write-Host $Message
            Write-Host ""
            Read-Host "Press Enter to close"
        }
    }

    function Invoke-CheckedCommand {
        param(
            [Parameter(Mandatory = $true)]
            [string]$FilePath,
            [Parameter(Mandatory = $true)]
            [string[]]$Arguments
        )

        & $FilePath @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed: $FilePath $($Arguments -join ' ')"
        }
    }

    $ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
    $ProjectDir = Split-Path -Parent $ScriptDir
    $VenvDir = Join-Path $ProjectDir ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"
    $VenvPythonw = Join-Path $VenvDir "Scripts\pythonw.exe"
    $RequirementsPath = Join-Path $ProjectDir "requirements.txt"
    $LogDir = Join-Path $ProjectDir "manager_data"
    $LauncherLog = Join-Path $LogDir "remote_launcher.log"
    $StartupLog = Join-Path $LogDir "remote_manager_startup.log"

    function Write-LauncherLog {
        param([string]$Message)
        try {
            New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
            Add-Content -LiteralPath $LauncherLog -Value "$(Get-Date -Format o) $Message" -Encoding UTF8
        } catch {
            # Logging must not prevent the manager from starting.
        }
    }

    Set-Location $ProjectDir

    $Git = Get-Command git -ErrorAction SilentlyContinue
    if ($Git) {
        $PreviousErrorAction = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            $Changes = @(& $Git.Source -C $ProjectDir status --porcelain 2>&1)
            $StatusCode = $LASTEXITCODE
            if ($StatusCode -ne 0) {
                Write-LauncherLog "Git status failed; launching the existing checkout."
            } elseif ($Changes.Count -gt 0) {
                Write-LauncherLog "Skipped Git update because the checkout has local changes."
            } else {
                $null = & $Git.Source -C $ProjectDir pull --ff-only 2>&1
                if ($LASTEXITCODE -ne 0) {
                    Write-LauncherLog "Git update failed; launching the existing checkout."
                }
            }
        } catch {
            Write-LauncherLog "Git update check failed; launching the existing checkout."
        } finally {
            $ErrorActionPreference = $PreviousErrorAction
        }
    }

    if (-not (Test-Path $VenvPython)) {
        $PyLauncher = Get-Command py -ErrorAction SilentlyContinue
        if ($PyLauncher) {
            Invoke-CheckedCommand $PyLauncher.Source @("-3", "-m", "venv", $VenvDir)
        } else {
            $Python = Get-Command python -ErrorAction SilentlyContinue
            if (-not $Python) {
                throw "Python was not found. Install Python and tick 'Add python.exe to PATH'."
            }
            Invoke-CheckedCommand $Python.Source @("-m", "venv", $VenvDir)
        }
    }

    & $VenvPython -c "import flask, PySide6, requests" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Invoke-CheckedCommand $VenvPython @("-m", "pip", "install", "--upgrade", "pip")
        Invoke-CheckedCommand $VenvPython @("-m", "pip", "install", "-r", $RequirementsPath)
    }

    $RemoteArgs = @("-m", "manager_app.remote_launcher")
    if (-not [string]::IsNullOrWhiteSpace($ManagerUrl)) {
        $RemoteArgs += $ManagerUrl
    }

    if ($GuiLaunch -and (Test-Path $VenvPythonw)) {
        $Process = Start-Process -FilePath $VenvPythonw -ArgumentList $RemoteArgs -WorkingDirectory $ProjectDir -Wait -PassThru -WindowStyle Hidden
        if ($Process.ExitCode -ne 0) {
            throw "Remote manager exited with code $($Process.ExitCode). See $StartupLog for details."
        }
    } else {
        & $VenvPython @RemoteArgs
        if ($LASTEXITCODE -ne 0) {
            throw "Remote manager exited with code $LASTEXITCODE. See $StartupLog for details."
        }
    }
} catch {
    Show-LauncherError $_.Exception.Message
    exit 1
}
