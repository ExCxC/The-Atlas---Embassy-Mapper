<#
.SYNOPSIS
  Install or remove a Windows Scheduled Task that runs the embassy updater daily.

.DESCRIPTION
  This script registers a scheduled task named 'EmbassyDataUpdater' which runs
  the project's virtualenv python to execute `tools\update_embassy_data.py`.
  By default the task is scheduled to run daily at 03:00 local time. You can
  pass a custom time or remove the task.

USAGE
  # Install scheduled task to run daily at 03:00
  .\install_update_task.ps1 -Action install

  # Install scheduled task to run daily at 02:00
  .\install_update_task.ps1 -Action install -Time '02:00'

  # Remove the task
  .\install_update_task.ps1 -Action remove

#>

param(
    [ValidateSet('install','remove')]
    [string]$Action = 'install',

    # Local time in HH:mm
    [string]$Time = '03:00'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$TaskName = 'EmbassyDataUpdater'
$RepoRoot = (Split-Path -Parent $PSScriptRoot)

# Attempt to locate virtualenv python
$venvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-Not (Test-Path $venvPython)) {
    Write-Host "Warning: virtualenv python not found at $venvPython. Falling back to system python."
    $venvPython = 'python'
}

$ScriptPath = Join-Path $RepoRoot 'tools\update_embassy_data.py'
if (-Not (Test-Path $ScriptPath)) {
    throw "Updater script not found at $ScriptPath"
}

if ($Action -eq 'remove') {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'"
    } else {
        Write-Host "Scheduled task '$TaskName' does not exist"
    }
    Exit 0
}

# Build the action for the scheduled task. Use a simple string argument.
$arg = "`"$ScriptPath`""
try {
    $action = New-ScheduledTaskAction -Execute $venvPython -Argument $arg
}
catch {
    Write-Warning "New-ScheduledTaskAction failed; falling back to schtasks.exe"

    # Build a schtasks command as a fallback. Ensure the TR argument is quoted correctly.
    $pythonExe = $venvPython
    $quotedPython = '"' + $pythonExe + '"'
    $quotedScript = '"' + $ScriptPath + '"'
    $tr = "$quotedPython $quotedScript"
    Write-Host "Running schtasks fallback to create task '$TaskName'"
    try {
        $proc = Start-Process -FilePath schtasks -ArgumentList "/Create","/SC","DAILY","/TN","$TaskName","/TR","$tr","/ST","$Time","/F" -NoNewWindow -Wait -PassThru
        if ($proc.ExitCode -eq 0) {
            Write-Host "Scheduled task '$TaskName' created via schtasks to run daily at $Time."
            Exit 0
        } else {
            Write-Warning "schtasks returned exit code $($proc.ExitCode). You may need to run as Administrator."
            Exit 1
        }
    } catch {
        Write-Error "Failed to create scheduled task via schtasks: $_"
        Exit 1
    }
}

# Trigger daily at the provided time
try {
    $timeParts = $Time -split ':'
    $hour = [int]$timeParts[0]
    $minute = [int]$timeParts[1]
} catch {
    throw "Invalid time format. Provide Time as 'HH:mm' e.g. '03:00'"
}

# Build a DateTime for today's date at the desired hour/minute
$today = [datetime]::Today
$startTime = $today.AddHours($hour).AddMinutes($minute)
$trigger = New-ScheduledTaskTrigger -Daily -At $startTime

# Register the task (overwrite if exists)
try {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }

    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Description "Daily updater for embassy_data.json" -RunLevel Highest
    Write-Host "Scheduled task '$TaskName' registered to run daily at $Time. Script: $ScriptPath"
}
catch {
    Write-Warning "Register-ScheduledTask failed or is unavailable; falling back to schtasks.exe"
    # Build a schtasks command as a fallback. Ensure the TR argument is quoted correctly.
    $pythonExe = $venvPython
    $quotedPython = '"' + $pythonExe + '"'
    $quotedScript = '"' + $ScriptPath + '"'
    $tr = "$quotedPython $quotedScript"
    $schtasksCmd = "schtasks /Create /SC DAILY /TN `"$TaskName`" /TR `"$tr`" /ST $Time /F"
    Write-Host "Running: $schtasksCmd"
    try {
        $proc = Start-Process -FilePath schtasks -ArgumentList "/Create","/SC","DAILY","/TN","$TaskName","/TR","$tr","/ST","$Time","/F" -NoNewWindow -Wait -PassThru
        if ($proc.ExitCode -eq 0) {
            Write-Host "Scheduled task '$TaskName' created via schtasks to run daily at $Time."
        } else {
            Write-Warning "schtasks returned exit code $($proc.ExitCode). You may need to run as Administrator."
        }
    } catch {
        Write-Error "Failed to create scheduled task via schtasks: $_"
    }
}
