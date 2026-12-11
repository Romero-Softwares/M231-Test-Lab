param(
    [ValidateSet("Release", "Debug")]
    [string]$Configuration = "Release"
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$source = Join-Path $PSScriptRoot "proxy\ftd2xx_capture_proxy.c"
$definition = Join-Path $PSScriptRoot "proxy\ftd2xx_capture_proxy.def"
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vcvars = & $vswhere -latest -products "*" -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -find "VC\Auxiliary\Build\vcvarsall.bat" | Select-Object -First 1
if (-not $vcvars) { throw "Visual C++ x86/x64 não foi localizado." }

$outRoot = Join-Path $PSScriptRoot "proxy"
New-Item -ItemType Directory -Force -Path (Join-Path $outRoot "x86"), (Join-Path $outRoot "x64") | Out-Null
$optimization = if ($Configuration -eq "Release") { "/O2" } else { "/Od /Zi" }

function Build-Proxy([string]$arch) {
    $targetDir = Join-Path $outRoot $arch
    $object = Join-Path $targetDir "proxy.obj"
    $target = Join-Path $targetDir "FTD2XX.DLL"
    if ($arch -eq "x86") {
        $command = 'call "{0}" {1} >nul && cl.exe /nologo /LD /W4 /WX /MT {2} /Fo"{3}" "{4}" /link /DEF:"{5}" /OUT:"{6}"' -f $vcvars, $arch, $optimization, $object, $source, $definition, $target
    } else {
        $command = 'call "{0}" {1} >nul && cl.exe /nologo /LD /W4 /WX /MT {2} /Fo"{3}" "{4}" /link /OUT:"{5}"' -f $vcvars, $arch, $optimization, $object, $source, $target
    }
    & cmd.exe /d /c $command
    if ($LASTEXITCODE -ne 0) { throw "Falha ao compilar a proxy $arch." }
}

Build-Proxy "x86"
Build-Proxy "x64"
Write-Host "Proxies D2XX de captura geradas em $outRoot."
