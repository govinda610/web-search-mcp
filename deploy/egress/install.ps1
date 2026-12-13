# Client side of the exit on Windows (PowerShell; OpenSSH client is built in to Windows 10+).
#   .\install.ps1 -VpsHost <vps-host> [-Port 22] [-LocalPort 1081]
# Creates a key, prints the line to give the VPS (exit-server.sh), and registers a logon task that keeps the tunnel up.
param([Parameter(Mandatory = $true)][string]$VpsHost, [int]$Port = 22, [int]$LocalPort = 1081)
$key = Join-Path $env:USERPROFILE ".ssh\wsm-egress"
if (-not (Test-Path $key)) { ssh-keygen -q -t ed25519 -N '""' -C "wsm-egress" -f $key }
Write-Host "Give the VPS this key (run on the VPS as root):  sudo ./exit-server.sh `"$(Get-Content "$key.pub")`""
$args = "-N -D 127.0.0.1:$LocalPort -i `"$key`" -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o StrictHostKeyChecking=accept-new -p $Port wsexit@$VpsHost"
$action = New-ScheduledTaskAction -Execute "ssh.exe" -Argument $args
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
Register-ScheduledTask -TaskName "wsm-egress" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName "wsm-egress"
Write-Host "Add to .env:  EGRESS_PROXY=socks5h://127.0.0.1:$LocalPort   then restart the server"
