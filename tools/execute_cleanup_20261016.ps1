param([switch]$Execute)
$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path.TrimEnd('\')
$auditDir = Join-Path $workspace '_diag\cleanup_20261016'
$plan = Get-Content -LiteralPath (Join-Path $auditDir 'plan.json') -Raw | ConvertFrom-Json
if ($plan.workspace -ne $workspace) { throw 'Workspace mismatch' }
$protectedRoots = @('delivery_20261016_CLOCK', 'dist_machine_y_1008', 'daodaiji1-feature-x_predict/dist_out_machine_y_1008', 'build/machine_y_1008', 'daodaiji1-feature-x_predict/build/machine_y_1008', 'testdata/diagnostic_machine_anchor_continuous_full57_20261007')
$checked = [Collections.Generic.List[object]]::new()
foreach ($target in $plan.targets) {
    $rel = $target.path.Replace('\','/').TrimEnd('/')
    if ($rel -match '(^|/)\.\.(/|$)' -or [IO.Path]::IsPathRooted($rel)) { throw "Unsafe path: $rel" }
    foreach ($protected in $protectedRoots) {
        if ($rel -eq $protected -or $rel.StartsWith($protected + '/') -or $protected.StartsWith($rel + '/')) { throw "Protected path: $rel" }
    }
    if ($rel -match '1008') { throw "1008 is protected: $rel" }
    $resolved = (Resolve-Path -LiteralPath (Join-Path $workspace $rel)).Path
    if (-not $resolved.StartsWith($workspace + '\', [StringComparison]::OrdinalIgnoreCase)) { throw "Outside workspace: $resolved" }
    $item = Get-Item -LiteralPath $resolved -Force
    $ancestor = $item
    while ($null -ne $ancestor -and $ancestor.FullName -ne $workspace) {
        if (($ancestor.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "Reparse point: $($ancestor.FullName)" }
        if ($ancestor -is [IO.DirectoryInfo]) { $ancestor = $ancestor.Parent } else { $ancestor = $ancestor.Directory }
    }
    if ($target.kind -eq 'directory') {
        if (-not $item.PSIsContainer) { throw "Not directory: $resolved" }
        $descendants = @(Get-ChildItem -LiteralPath $resolved -Recurse -Force)
        if ($descendants | Where-Object { ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 }) { throw "Nested reparse point: $resolved" }
        $dataFiles = @($descendants | Where-Object { -not $_.PSIsContainer })
        $length = ($dataFiles | Measure-Object Length -Sum).Sum
        if ($dataFiles.Count -ne $target.files -or $length -ne $target.bytes) { throw "Directory changed since inventory: $resolved" }
    } elseif ($item.PSIsContainer -or $item.Length -ne $target.bytes) { throw "File changed: $resolved" }
    $checked.Add([pscustomobject]@{path=$resolved;relative=$rel;kind=$target.kind;bytes=$target.bytes;files=$target.files;reason=$target.reason})
}
Write-Output "Validated $($checked.Count) exact targets; $($plan.total_files) files; $([Math]::Round($plan.total_bytes/1GB,3)) GiB."
if (-not $Execute) { exit 0 }
$guardFiles = @(
    'setup_exe/vsDriverBox_Setup_1.2.1_Beta_03_1008_MACHINE_Y.exe',
    'dist_machine_y_1008/vsDriverBox/vsDriverBox.exe',
    'daodaiji1-feature-x_predict/dist_out_machine_y_1008/DigitalPrinter_1008_MACHINE_Y_TRIAL/DigitalPrinter_1008_MACHINE_Y_TRIAL.exe',
    'delivery_20261016_CLOCK/programs/Box/vsDriverBox_Setup_1.2.1_Beta_05_1016_CLOCK.exe',
    'delivery_20261016_CLOCK/programs/Printer/DigitalPrinter_1016_CLOCK/DigitalPrinter_1016_CLOCK.exe'
)
$before = @($guardFiles | ForEach-Object { [pscustomobject]@{path=$_;sha256=(Get-FileHash -LiteralPath (Join-Path $workspace $_) -Algorithm SHA256).Hash} })
$freeBefore = (Get-PSDrive -Name D).Free
$journalPath = Join-Path $auditDir 'deleted.jsonl'
if (Test-Path -LiteralPath $journalPath) { throw 'Deletion journal exists; inspect before retrying' }
$writer = [IO.StreamWriter]::new($journalPath, $false, [Text.UTF8Encoding]::new($false))
$deletedBytes = 0L
$deletedFiles = 0L
try {
    foreach ($target in $checked) {
        if ($target.kind -eq 'directory') { Remove-Item -LiteralPath $target.path -Recurse -Force }
        else { Remove-Item -LiteralPath $target.path -Force }
        if (Test-Path -LiteralPath $target.path) { throw "Deletion incomplete: $($target.path)" }
        $writer.WriteLine(($target | ConvertTo-Json -Compress))
        $writer.Flush()
        $deletedBytes += $target.bytes
        $deletedFiles += $target.files
        if ($target.kind -eq 'directory') { Write-Output "Removed $($target.relative)" }
    }
} finally { $writer.Dispose() }
$guards = @($before | ForEach-Object {
    $after = (Get-FileHash -LiteralPath (Join-Path $workspace $_.path) -Algorithm SHA256).Hash
    [pscustomobject]@{path=$_.path;before_sha256=$_.sha256;after_sha256=$after;unchanged=($after -eq $_.sha256)}
})
$summary = [pscustomobject]@{finished_utc=[DateTime]::UtcNow.ToString('o');deleted_files=$deletedFiles;deleted_bytes=$deletedBytes;deleted_GiB=[Math]::Round($deletedBytes/1GB,3);drive_free_before=$freeBefore;drive_free_after=(Get-PSDrive -Name D).Free;protected_checks=$guards;recycle_bin=$false;policy=$plan.protected_policy}
[IO.File]::WriteAllText((Join-Path $auditDir 'summary.json'), ($summary | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
$summary | ConvertTo-Json -Depth 6
if ($guards | Where-Object { -not $_.unchanged }) { throw 'Protected artifact hash mismatch' }
