@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0"

rem Use the SDK selected for this project and keep Flet/Rich output UTF-8.
set "FLUTTER_ROOT=C:\Users\Merotec\flutter\3.47.9"
set "PATH=%FLUTTER_ROOT%\bin;%PATH%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=apk"
if /I not "%TARGET%"=="apk" if /I not "%TARGET%"=="aab" (
    echo Uso: compilar_apk.bat apk^|aab
    popd
    exit /b 2
)

if not exist ".venv\Scripts\flet.exe" (
    echo Flet nao encontrado em .venv\Scripts\flet.exe
    popd
    exit /b 1
)

echo Limpando o cache do build anterior...
".venv\Scripts\flet.exe" clean
if errorlevel 1 (
    popd
    exit /b 1
)

echo Gerando %TARGET% ARM64...
".venv\Scripts\flet.exe" build %TARGET% -o "build\%TARGET%" --arch arm64-v8a --log-format plain --verbose
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%
