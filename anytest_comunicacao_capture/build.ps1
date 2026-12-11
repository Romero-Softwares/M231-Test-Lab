$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $MyInvocation.MyCommand.Path
& (Join-Path $project "build_proxy.ps1")
if ($LASTEXITCODE -ne 0) { throw "Falha na proxy D2XX." }
pyinstaller --noconfirm --clean --distpath (Join-Path $project "dist") --workpath (Join-Path $project "build") (Join-Path $project "capture_launcher.spec")
if ($LASTEXITCODE -ne 0) { throw "Falha no executável do launcher." }
$zip = Join-Path $project "dist\AnyTestComunicacaoCapture-Windows-x86.zip"
Copy-Item -Force (Join-Path $project "executar_capturador.bat") (Join-Path $project "dist\executar_capturador.bat")
Compress-Archive -Force -Path (Join-Path $project "dist\CapturadorAnyTest.exe"), (Join-Path $project "dist\executar_capturador.bat"), (Join-Path $project "README.md") -DestinationPath $zip
Write-Host "Executável gerado em $project\dist\CapturadorAnyTest.exe"
Write-Host "Pacote gerado em $zip"
