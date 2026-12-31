# Run on the production computer while its printing software is open.
# Does not connect to ports, start/stop programs, send print jobs, or change settings.
# Writes ONLY this diagnostic report beside the script.
param([string]$ReportDirectory = $PSScriptRoot)
$ErrorActionPreference = 'SilentlyContinue'
if (-not $ReportDirectory) { $ReportDirectory = (Get-Location).Path }
if (-not (Test-Path -LiteralPath $ReportDirectory -PathType Container)) {
    Write-Error 'Report directory must already exist.'
    exit 1
}
$taskProcesses = @(Get-CimInstance Win32_Process)
$taskConnections = @(Get-NetTCPConnection | Where-Object {
    $_.LocalPort -in @(9100, 9120) -or $_.RemotePort -in @(9100, 9120)
})
$taskOwners = @($taskConnections | Select-Object -ExpandProperty OwningProcess -Unique)
$taskCandidates = @($taskProcesses | Where-Object {
    $_.ProcessId -in $taskOwners -or
    $_.Name -match '(?i)(rip|photoprint|maintop|print|driverbox)'
})
$taskRoots = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
$taskDetails = @($taskCandidates | ForEach-Object {
    $taskVersion = $null
    if ($_.ExecutablePath -and (Test-Path -LiteralPath $_.ExecutablePath)) {
        $taskVersion = (Get-Item -LiteralPath $_.ExecutablePath).VersionInfo
        [void]$taskRoots.Add((Split-Path -LiteralPath $_.ExecutablePath))
    }
    [pscustomobject]@{
        PID = $_.ProcessId; Name = $_.Name; ExecutablePath = $_.ExecutablePath
        Product = $taskVersion.ProductName; Description = $taskVersion.FileDescription
        FileVersion = $taskVersion.FileVersion
        OwnsObservedPort = ($_.ProcessId -in $taskOwners)
    }
})
$taskListeners = @($taskConnections | Where-Object {
    $_.LocalPort -eq 9100 -and $_.State -eq 'Listen'
})
$taskServices = @(Get-CimInstance Win32_Service | Where-Object {
    $_.ProcessId -in @($taskListeners | Select-Object -ExpandProperty OwningProcess)
} | Select-Object Name, DisplayName, ProcessId, State)
# File names/times only. Do not read config contents or copy private logs.
$taskLogs = [System.Collections.Generic.List[object]]::new()
$taskSeen = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
foreach ($taskRoot in $taskRoots) {
    $taskDirs = @($taskRoot, (Join-Path $taskRoot 'log'), (Join-Path $taskRoot 'logs'))
    foreach ($taskDir in $taskDirs) {
        if (-not (Test-Path -LiteralPath $taskDir -PathType Container)) { continue }
        $taskFiles = if ($taskDir -eq $taskRoot) {
            @(Get-ChildItem -LiteralPath $taskDir -File)
        } else {
            @(Get-ChildItem -LiteralPath $taskDir -File -Recurse)
        }
        foreach ($taskFile in $taskFiles) {
            if ($taskFile.Extension -in @('.log', '.jsonl', '.txt', '.ini', '.cfg', '.xml') -and
                $taskSeen.Add($taskFile.FullName)) {
                $taskLogs.Add([pscustomobject]@{
                    Path=$taskFile.FullName; LastWriteTime=$taskFile.LastWriteTime
                    Bytes=$taskFile.Length
                })
            }
        }
    }
}
$taskReport = [ordered]@{
    CapturedAt = (Get-Date).ToString('o')
    Computer = $env:COMPUTERNAME
    Port9100ListenerFound = ($taskListeners.Count -gt 0)
    Connections = @($taskConnections | Select-Object LocalAddress, LocalPort, RemoteAddress, RemotePort, State, OwningProcess)
    Processes = $taskDetails
    ListenerServices = $taskServices
    CandidateFiles = @($taskLogs | Sort-Object LastWriteTime -Descending)
    Notes = @(
        'No print job or network probe was sent. No process or setting was changed.'
        'Only the report was written. Config/log contents were NOT collected.'
        'Missing paths may indicate insufficient privileges; an absent listener may mean the software is closed.'
        'File discovery covers executable folders and their log/logs subfolders, not all disks.'
    )
}
$taskOutput = Join-Path $ReportDirectory ('PrintEndpoint_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '.json')
$taskReport | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $taskOutput -Encoding UTF8
Write-Host 'Port 9100 listeners:' -ForegroundColor Cyan
$taskListeners | Format-Table LocalAddress, LocalPort, State, OwningProcess -AutoSize
Write-Host 'Related programs:' -ForegroundColor Cyan
$taskDetails | Format-List
Write-Host ('Report saved: ' + $taskOutput) -ForegroundColor Green
Write-Host 'Send this JSON report back. No new printing is required.'
