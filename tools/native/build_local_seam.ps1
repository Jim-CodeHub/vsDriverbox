param([string]$Compiler='zig')
$ErrorActionPreference='Stop'
$boxRoot=(Get-Item -LiteralPath $PSScriptRoot).Parent.Parent.FullName
$out=Join-Path $boxRoot 'drivers/camera/DLL/local_seam_sample.dll'
$source=Join-Path $PSScriptRoot 'local_seam_sample.c'
$obj=Join-Path ([System.IO.Path]::GetTempPath()) ("local_seam_"+[guid]::NewGuid()+".obj")
try {
    & $Compiler cc -target x86_64-windows-gnu -std=c11 -ffreestanding -fno-stack-protector -O3 -ffp-contract=off -msse2 -c $source -o $obj
    if ($LASTEXITCODE -ne 0) { throw "CPU sampler compile failed ($LASTEXITCODE)" }
    & $Compiler lld-link /dll /noentry /nodefaultlib /noimplib /timestamp:0 "/out:$out" $obj
    if ($LASTEXITCODE -ne 0) { throw "CPU sampler link failed ($LASTEXITCODE)" }
} finally {
    if (Test-Path -LiteralPath $obj) { Remove-Item -LiteralPath $obj }
}
Get-FileHash -Algorithm SHA256 -LiteralPath $out
