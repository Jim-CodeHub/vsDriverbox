$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$auditDir = Join-Path $workspace '_diag\cleanup_20261016'
New-Item -ItemType Directory -Force -Path $auditDir | Out-Null
$stack = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
$stack.Push([IO.DirectoryInfo]::new($workspace))
$files = [Collections.Generic.List[object]]::new()
$links = [Collections.Generic.List[string]]::new()
while ($stack.Count -gt 0) {
    $dir = $stack.Pop()
    foreach ($entry in $dir.EnumerateFileSystemInfos()) {
        if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            $links.Add($entry.FullName)
            continue
        }
        if ($entry -is [IO.DirectoryInfo]) { $stack.Push($entry); continue }
        $rel = $entry.FullName.Substring($workspace.Length + 1)
        $parts = $rel.Split('\')
        $group = ($parts | Select-Object -First ([Math]::Min(2,$parts.Length))) -join '\'
        $files.Add([pscustomobject]@{path=$rel;bytes=$entry.Length;mtime=$entry.LastWriteTimeUtc.ToString('o');group=$group})
    }
}
$inventory = [pscustomobject]@{workspace=$workspace;created_utc=[DateTime]::UtcNow.ToString('o');reparse_points=@($links.ToArray());files=@($files.ToArray())}
[IO.File]::WriteAllText((Join-Path $auditDir 'inventory.json'), ($inventory | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
$summary = $files | Group-Object group | ForEach-Object { [pscustomobject]@{path=$_.Name;files=$_.Count;GiB=[Math]::Round((($_.Group | Measure-Object bytes -Sum).Sum / 1GB),3)} } | Sort-Object GiB -Descending
$summary | Select-Object -First 85 | ConvertTo-Json
