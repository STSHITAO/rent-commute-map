# Windows Task Scheduler. Only Install and Remove change the current user's task.
[CmdletBinding()]
param(
    [ValidateSet('Status', 'Install', 'Remove', 'Preview')]
    [string]$Action = 'Status',
    [ValidatePattern('^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$At = '09:00',
    [ValidateRange(1, 365)]
    [int]$EveryDays = 1
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot 'refresh_rents.cmd'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$hash = [Security.Cryptography.SHA256]::Create()
try {
    $key = [Text.Encoding]::UTF8.GetBytes($sid + '|' + $root.ToUpperInvariant())
    $tag = [BitConverter]::ToString($hash.ComputeHash($key)).Replace('-', '').Substring(0, 16)
} finally {
    $hash.Dispose()
}
$name = "RentCommuteMap-Refresh-$tag"
$description = "Rent Commute Map local rent refresh ($tag)"
$exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -Command "$ErrorActionPreference = ''Stop''; & ''.\web_demo\refresh_rents.cmd''; exit $LASTEXITCODE"'

function Get-RentRefreshTask {
    try {
        $task = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction Stop
    } catch {
        if ($_.CategoryInfo.Category -eq 'ObjectNotFound') { return $null }
        throw
    }
    $owner = $task.Principal.UserId
    if ($owner -notlike 'S-1-*') {
        $owner = [Security.Principal.NTAccount]::new($owner).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($owner -ne $sid -or $task.Description -ne $description -or $task.Actions.Count -ne 1 -or
        $task.Actions[0].WorkingDirectory -ne $root -or $task.Actions[0].Execute -ne $exe -or
        $task.Actions[0].Arguments -cne $arguments) {
        throw "Refusing to manage a different task with the same name ($name)."
    }
    return $task
}

if ($Action -eq 'Install' -or $Action -eq 'Preview') {
    $first = [datetime]::Today.Add([timespan]::ParseExact($At, 'hh\:mm', [cultureinfo]::InvariantCulture))
    if ($first -le (Get-Date)) { $first = $first.AddDays(1) }
    $definition = @{
        Action = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $root
        Principal = New-ScheduledTaskPrincipal -UserId $sid -LogonType Interactive -RunLevel Limited
        Trigger = New-ScheduledTaskTrigger -Daily -DaysInterval $EveryDays -At $first
        Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -RunOnlyIfNetworkAvailable
    }
    if ($Action -eq 'Preview') {
        New-ScheduledTask @definition -Description $description
        return
    }
    if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw "Missing runner $runner" }
    $existing = Get-RentRefreshTask
    if (-not $existing) {
        Register-ScheduledTask -TaskPath '\' -TaskName $name -Description $description @definition | Out-Null
    } elseif ($existing.Triggers.Count -ne 1 -or $existing.Triggers[0].DaysInterval -ne $EveryDays -or
        ([datetime]$existing.Triggers[0].StartBoundary).TimeOfDay -ne $first.TimeOfDay) {
        Set-ScheduledTask -TaskPath '\' -TaskName $name @definition | Out-Null
    }
}

$current = Get-RentRefreshTask
if ($Action -eq 'Remove' -and $current) {
    Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
    $current = Get-RentRefreshTask
}
if (-not $current) {
    [pscustomobject]@{ Name = $name; State = 'NotInstalled' }
    return
}
$info = Get-ScheduledTaskInfo -TaskName $name -TaskPath '\'
[pscustomobject]@{
    Name = $name
    State = $current.State
    EveryDays = $current.Triggers[0].DaysInterval
    NextRunTime = $info.NextRunTime
    LastRunTime = $info.LastRunTime
    LastResult = $info.LastTaskResult
}
