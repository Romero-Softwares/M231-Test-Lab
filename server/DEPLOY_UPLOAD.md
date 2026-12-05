# Implantacao do upload de atualizacoes

Esta pasta e a origem local dos arquivos do servidor. Na maquina que hospeda
`merotec.online`, o conteudo de `server/` deve ser mesclado diretamente na
raiz da aplicacao existente. Nao crie uma pasta `server/` no destino. O
executavel enviado pelo publicador e gravado diretamente em `assets/` e
continua servido publicamente por:

```text
https://merotec.online/download/MTChart_Pro-X.Y.Z.exe
```

## Arquivos a atualizar no servidor

Copie para a raiz da aplicacao FastAPI remota:

```text
routes.py
central_api.py
remote_control_endpoint.py
release_upload_endpoint.py
release_manifest.py
private_files_endpoint.py
```

Importante: copie tambem a pasta `remote_control/` inteira para a mesma raiz
de importacao onde ficam `routes.py` e `remote_control_endpoint.py`. Durante o
boot, `remote_control_endpoint.py` importa `remote_control.location`; sem esse
pacote o processo falha antes de carregar as rotas. A pasta deve permanecer
tanto neste repositorio quanto no servidor remoto, com seus arquivos Python e
`__init__.py` preservados.

O vinculo por QR Code nao exige segredo nem variavel de ambiente. Ao ler o QR,
o app recebe a URL da API, a estacao e o codigo descartavel; o servidor devolve
um token vinculado a essa estacao e guarda somente o hash no SQLite.

Se quiser manter as credenciais administrativas antigas, elas continuam
opcionais:

```powershell
$env:M231_REMOTE_APP_TOKEN = "substitua-por-um-token-seguro-exclusivo-do-app"
$env:M231_REMOTE_STATION_TOKEN = "substitua-por-outro-token-seguro-exclusivo-da-estacao"
$env:M231_REMOTE_PUBLIC_URL = "https://merotec.online/api/m231-remote/v1"
$env:M231_REMOTE_GEOFENCE_RADIUS_M = "150"
```

No PC de cada estacao, o agente obtem automaticamente a coordenada usando o
servico de localizacao do Windows antes de gerar o QR. O heartbeat autenticado
leva essa coordenada ao broker; o comando `start` so e enfileirado quando o
GPS fresco do celular esta dentro da geocerca. Nao e necessario informar
latitude ou longitude manualmente.

`M231_REMOTE_APP_TOKEN`, `M231_REMOTE_STATION_TOKEN` e
`M231_REMOTE_STATION_SECRET` permanecem aceitos apenas para compatibilidade
administrativa. No fluxo normal, a estacao deriva uma credencial do ID fixo da
maquina e o servidor registra somente o hash no primeiro contato. Esse cadastro
fica em `server/data/m231-remote-stations.sqlite3`; nao e necessario configurar
segredo na estacao nem no pareamento. O app recebe sua credencial ao consumir o
QR descartavel, e o vinculo permanece valido apos reiniciar o servidor.

Ela passa a ser servida pelo mesmo FastAPI em
`/api/m231-remote/v1`. O servidor apenas autentica, enfileira e entrega os
comandos; a execucao da receita e os intertravamentos permanecem no agente
M231Pro instalado na estacao.

Para habilitar a API central nova, envie tambem a pasta `server_api/` para
dentro dessa mesma raiz, preservando `server_api/app/`, e mantenha as
dependencias de `server_api/requirements.txt` instaladas no mesmo ambiente
Python do servidor atual. A API e montada em `/api/mtcrart/` e nao substitui
nenhuma rota existente.

Por padrão, ela cria apenas estes novos caminhos locais:

```text
data/mtchart_server.db
data/mtchart-tenants/
assets/mtchart-files/
```

Variáveis `DATABASE_URL` e `FILE_STORAGE_ROOT` já existentes no ambiente têm
precedência e não são sobrescritas.

Mantenha o diretorio remoto `assets/` existente; ele e o destino dos
instaladores. O usuario que executa o processo Python precisa ter permissao de
leitura e escrita nesse diretorio.

Para ativar o manifesto que o aplicativo consulta, defina a URL publica HTTPS
antes de iniciar o processo do servidor:

```powershell
$env:RELEASE_PUBLIC_BASE_URL = "https://merotec.online"
```

Depois de cada upload de `MTChart_Pro-X.Y.Z.exe`, o servidor calcula o
SHA-256 e substitui `assets/mtchart-latest.json` atomicamente. O manifesto
publico fica em `GET /api/releases/mtchart/latest`; sem essa variavel, o
upload continua aceito, mas nenhum manifesto e publicado.

## Publicacao direta

O upload de instaladores continua sendo feito pelo publicador, sem alteração,
por `/api/releases/upload`. A página privada de arquivos fica disponível em:

```text
GET /files
GET /api/files
GET /api/files/download/{nome_ou_subpasta/arquivo}
```

Coloque os arquivos que devem aparecer nessa página em `assets/files/`. Esse
diretorio nao e servido pela rota publica `/download`.

Configure as credenciais no ambiente do processo do servidor, sem gravá-las no
repositorio:

```powershell
$env:FILES_USERNAME = "seu-usuario"
$env:FILES_PASSWORD = "uma-senha-longa-e-unica"
```

Essas rotas respondem `401` para credenciais ausentes ou incorretas e `503` se
o servidor estiver sem configuracao. Use HTTPS no dominio publico, pois a
autenticacao Basic envia as credenciais em cada requisicao. Depois de acessar
`https://merotec.online/files`, o navegador exibira a janela de usuario e
senha; os links da pagina fazem o download dos arquivos autenticados.

## API central por estação

Envie também `server_api/` e mantenha as dependências de
`server_api/requirements.txt` no mesmo ambiente Python. A URL preferencial é:

```text
https://merotec.online/api/mtcrart/v1
```

O alias `/api/mtchart/v1` permanece ativo. Configure no servidor:

```text
DATABASE_URL=sqlite:///./data/mtchart_server.db
TENANT_DATABASE_ROOT=./data/mtchart-tenants
FILE_STORAGE_ROOT=./assets/mtchart-files
MTCHART_BOOTSTRAP_TOKEN=<segredo-fora-do-repositorio>
```

No cadastro, envie `physical_address` com o mesmo endereço físico usado pelo
vínculo do app mobile. O servidor cria `station-<sha256>.db` em
`data/mtchart-tenants/`; nenhuma leitura ou arquivo e consultado fora do
banco da estação autenticada. O painel deve enviar
`X-MTChart-Terminal-ID` e a chave da própria estação; o mobile deve usar o
token de leitura da mesma estação.

## Proxy reverso

Se `merotec.online` usa Nginx, o bloco que encaminha a aplicacao deve aceitar
o tamanho do instalador e substituir qualquer IP informado pelo cliente:

```nginx
client_max_body_size 500m;
proxy_set_header X-Forwarded-For $remote_addr;
```

O metodo `PUT` deve ser repassado sem filtros para `/api/releases/upload`.

## Verificacao apos a implantacao

Inicie o mesmo processo HTTP que ja atende o servidor, a partir da raiz
remota, por exemplo:

```bash
uvicorn routes:app --host 0.0.0.0 --port 8550
```

Nao inicie `server_api/app/main.py` como um segundo servidor: esse modulo e
apenas o modo standalone do pacote e nao carrega as rotas legadas. Se o
servidor atual usa outro comando ou porta, mantenha esse comando e apenas
substitua os arquivos acima.

Na maquina publicadora, envie o instalador versionado com o endpoint de
upload. O servidor deve responder `201 Created` e `manifest_published: true`:

```powershell
$headers = @{
  "x-release-filename" = "MTChart_Pro-2.2.0.exe"
  "x-release-notes" = "Release 2.2.0"
}
Invoke-WebRequest -Method Put -ContentType "application/octet-stream" -Headers $headers -InFile "dist_installer\MTChart_Pro-2.2.0.exe" -Uri "https://merotec.online/api/releases/upload"
```

O arquivo deve aparecer no diretorio remoto `assets/`, responder em
`/download/MTChart_Pro-2.2.0.exe` e o manifesto deve ser conferido em
`/api/releases/mtchart/latest`. Use uma versao ainda nao publicada e mantenha
o pacote anterior para rollback controlado.
