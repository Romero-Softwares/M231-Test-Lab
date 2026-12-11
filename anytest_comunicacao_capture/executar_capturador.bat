@echo off
setlocal

rem Edite somente a linha abaixo com o caminho do TESTPro.exe da maquina.
set "ANYTEST_LEGACY=C:\CAMINHO\DO\ANYTEST\TESTPro.exe"

set "CAPTURADOR=%~dp0CapturadorAnyTest.exe"
if not exist "%CAPTURADOR%" (
    echo ERRO: CapturadorAnyTest.exe nao encontrado em:
    echo       "%~dp0"
    pause
    exit /b 2
)

if not exist "%ANYTEST_LEGACY%" (
    echo ERRO: TESTPro.exe nao encontrado. Edite a variavel ANYTEST_LEGACY neste arquivo:
    echo       "%~f0"
    echo Caminho informado: "%ANYTEST_LEGACY%"
    pause
    exit /b 2
)

pushd "%~dp0"
echo Iniciando a captura do AnyTest...
echo Feche o AnyTest ao terminar o ensaio para salvar o log.
"%CAPTURADOR%" --anytest "%ANYTEST_LEGACY%" %*
set "EXIT_CODE=%ERRORLEVEL%"
popd

if not "%EXIT_CODE%"=="0" (
    echo Capturador encerrado com codigo %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
