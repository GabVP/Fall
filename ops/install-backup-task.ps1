param(
    [Parameter(Mandatory = $true)][string]$PythonPath,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
if ((Get-TimeZone).Id -ne 'E. South America Standard Time') {
    throw 'Configure a tarefa em um computador no fuso de Brasilia.'
}
$resolvedPython = (Resolve-Path -LiteralPath $PythonPath).Path
$resolvedConfig = (Resolve-Path -LiteralPath $ConfigPath).Path
$backupScript = Join-Path $PSScriptRoot 'backup_local.py'
foreach ($taskFile in @($resolvedPython, $resolvedConfig, $backupScript)) {
    if ($taskFile.Contains('"') -or $taskFile.Contains("`n") -or $taskFile.Contains("`r")) {
        throw 'Caminho invalido para a tarefa.'
    }
}
$taskName = 'Fall-BackupWeekly'
$taskUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskAction = New-ScheduledTaskAction -Execute $resolvedPython -Argument ('-B "{0}" --config "{1}"' -f $backupScript, $resolvedConfig) -WorkingDirectory $PSScriptRoot
$taskTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At ([DateTime]::Today.AddHours(20))
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $taskUser -LogonType Interactive -RunLevel Limited
$taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 15)
$taskDefinition = New-ScheduledTask -Action $taskAction -Trigger $taskTrigger -Principal $taskPrincipal -Settings $taskSettings -Description 'Backup cifrado Fall, domingo 20h Brasilia; requer usuario conectado; preserva todos os pontos.'
if ($ValidateOnly) {
    [pscustomobject]@{ TaskName = $taskName; Sunday = $true; Hour = 20; User = $taskUser; StartWhenAvailable = $taskDefinition.Settings.StartWhenAvailable; Registered = $false } | ConvertTo-Json -Compress
    exit 0
}
if (Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue) {
    throw 'A tarefa ja existe; confira antes de substitui-la.'
}
Register-ScheduledTask -TaskName $taskName -TaskPath '\' -InputObject $taskDefinition | Out-Null
Get-ScheduledTask -TaskName $taskName -TaskPath '\' | Select-Object TaskName, State
