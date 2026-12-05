@echo off
setlocal EnableExtensions DisableDelayedExpansion

set /p "FILES_USERNAME=Usuario: "
if not defined FILES_USERNAME (
    echo O usuario e obrigatorio.
    exit /b 1
)

for /f "delims=" %%P in ('powershell.exe -NoProfile -Command "$secure = Read-Host 'Senha' -AsSecureString; $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure); try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }"') do set "FILES_PASSWORD=%%P"
if not defined FILES_PASSWORD (
    echo A senha e obrigatoria.
    exit /b 1
)

rem Persiste a configuracao para novos processos do servidor sem expor a senha
rem na linha de comando. O servidor em execucao precisa ser reiniciado.
powershell.exe -NoProfile -Command "[Environment]::SetEnvironmentVariable('FILES_USERNAME',$env:FILES_USERNAME,'User'); [Environment]::SetEnvironmentVariable('FILES_PASSWORD',$env:FILES_PASSWORD,'User')"
if errorlevel 1 (
    echo Nao foi possivel salvar a configuracao do usuario.
    exit /b 1
)

rem Mantem as variaveis disponiveis para o inicializador chamador.
endlocal & set "FILES_USERNAME=%FILES_USERNAME%" & set "FILES_PASSWORD=%FILES_PASSWORD%"
