# M231Pro Controle Remoto

Aplicativo Flet para tablet e celular Android/iOS. Ele lê o QR Code descartável
gerado pelo M231Pro, vincula o dispositivo ao servidor e envia comandos de alto
nível para a estação, mantendo a confirmação e a execução local no PC.

## Ambiente

O ambiente virtual fica em `.venv` dentro desta pasta. A instalação inclui Flet
1.1.4, `flet-camera`, OpenCV headless para decodificar o QR localmente,
`flet-permission-handler` para solicitar a câmera e `flet-secure-storage` para
guardar o token do vínculo.

A estrutura segue o aplicativo `AppMTC_Cloud`: o ponto de entrada fica em
`src/main.py`, o cliente HTTP em `src/api/client.py` e a câmera em
`src/gui/qr_camera.py`. O APK leva esses módulos consigo e não importa
`main.py`, banco, DLL ou código do projeto Windows.

## Executar no PC (desenvolvimento)

`flet run` é um modo de desenvolvimento: o Python fica sendo executado no PC e
o dispositivo/emulador recebe apenas a interface. Ele não representa o APK
autônomo.

```powershell
.venv\Scripts\Activate.ps1
flet run src\main.py
```

Para executar o aplicativo em si no Android, gere e instale o APK. Não use
`flet run` para validar o APK:

```powershell
.\compilar_apk.bat apk
adb install -r .\build\apk\flutter\build\app\outputs\flutter-apk\app-release.apk
```

Para gerar o bundle de publicação, use `.\compilar_apk.bat aab`.

O APK contém o `src\main.py` e as dependências declaradas no `pyproject.toml`;
ele não importa o código do projeto Windows em tempo de execução. O app móvel
continua falando com a API do M231Pro para enviar comandos à estação autorizada.
O script usa `build\rebuild` para não reutilizar caches de builds anteriores.

Para testar a câmera em Android/iOS, use o cliente nativo do Flet:

```powershell
flet debug android -d ID_DO_DISPOSITIVO
flet debug ios -d ID_DO_DISPOSITIVO
```

O `pyproject.toml` declara `flet-camera`, OpenCV e as permissões de câmera e
internet. A leitura do QR acontece no dispositivo; nenhuma imagem é enviada a
um serviço externo.

## Localizacao no inicio

Antes de enviar o comando de inicio, o app solicita localizacao precisa e
captura um GPS fresco pelo `flet-geolocator`. O servidor compara a posicao com
a coordenada fixa da estacao; sem permissao, GPS valido ou coincidencia dentro
da geocerca, o ensaio nao inicia. A localizacao nao e obtida por IP e a
posicao marcada como simulada tambem e rejeitada.

## Fluxo

1. Informe o operador.
2. Toque em **Ler QR Code da estação** e conceda acesso à câmera.
3. Leia o QR descartável exibido pelo M231Pro.
4. Adquira a sessão exclusiva, valide, prepare a receita e confirme o início.

O token fica no armazenamento seguro do sistema operacional. O QR é de uso
único e não é salvo pelo app.
