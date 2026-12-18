# Registers the bot as a Windows Scheduled Task so it starts at logon and
# restarts itself if it ever stops.
#
#   powershell -ExecutionPolicy Bypass -File .\install-task.ps1
#   powershell -ExecutionPolicy Bypass -File .\install-task.ps1 -Mode live
#
# Remove it later with:
#   Unregister-ScheduledTask -TaskName CryptoBot -Confirm:$false

param(
    [string]$Name = "CryptoBot",
    [ValidateSet("paper", "live")]
    [string]$Mode = "paper"
)

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = if ($Mode -eq "live") {
    Join-Path $root "run-live.bat"
} else {
    Join-Path $root "run-paper.bat"
}

if (-not (Test-Path $script)) {
    Write-Error "Launcher not found: $script"
    exit 1
}

$action = New-ScheduledTaskAction `
    -Execute "cmd.exe" `
    -Argument "/c `"$script`"" `
    -WorkingDirectory $root

$trigger = New-ScheduledTaskTrigger -AtLogOn

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 3650) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $Name `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "MEXC crypto trading bot ($Mode mode)" `
    -Force | Out-Null

Write-Host ""
Write-Host "Registered scheduled task '$Name' ($Mode mode)." -ForegroundColor Green
Write-Host "It will start automatically the next time you log in."
Write-Host ""
Write-Host "Start it now:   Start-ScheduledTask -TaskName $Name"
Write-Host "Stop it:        Stop-ScheduledTask -TaskName $Name"
Write-Host "Remove it:      Unregister-ScheduledTask -TaskName $Name -Confirm:`$false"
Write-Host ""
Write-Host "Logs:           $root\logs\bot.log"
Write-Host "State:          $root\state\"
