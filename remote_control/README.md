# Controle remoto de ensaios M231Pro

Este pacote implementa a execucao local da receita e os utilitarios de
identidade/pareamento. A API de delegacao instalada no servidor principal fica
em `server/remote_control_endpoint.py`.

## Fronteira de seguranca

- O app envia uma receita completa e apenas comandos de alto nivel.
- A receita e executada e temporizada pelo servico local, mesmo se o app perder
  a conexao.
- O app faz as duas etapas de inicio: prepara a receita e confirma o `digest`
  com o token de confirmacao retornado. Nao existe confirmacao operacional no PC.
- Habilitar ou desabilitar o controle remoto continua sendo uma configuracao
  local anterior ao ensaio; essa operacao nao possui rota HTTP.
- Emergencia, protecao, area livre, sensores, telemetria e limite de carga sao
  verificados localmente durante toda a execucao.
- Uma perda de intertravamento ou excesso de carga chama `emergency_stop` e nao
  permite reinicio automatico.
- O historico JSONL e encadeado por SHA-256 para evidenciar adulteracoes.

`SimulatedStationAdapter` existe somente para desenvolvimento. Para hardware, o
`M231MachineAdapter` exige um provedor local de `SafetySnapshot`; sem sinais de
seguranca reais ele nao deve ser inicializado como estacao de producao.

## Executar em desenvolvimento

No PowerShell:

```powershell
$env:M231_REMOTE_TOKEN = 'troque-por-um-token-aleatorio-de-32-bytes'
python -m remote_control --development --enable-remote
```

O bind padrao e `127.0.0.1:8765`. Para testes em outra maquina da rede, informe
`--host 0.0.0.0` e proteja o servico com HTTPS em um proxy reverso e firewall.
Nao exponha a porta HTTP diretamente na internet.

## Identidade fixa e vinculo por QR Code

O identificador publico da estacao e derivado por SHA-256 do `MachineGuid` do
Windows (ou do identificador persistente equivalente). O valor bruto nunca sai
do PC e nunca aparece no QR Code. A autorizacao da estacao e derivada da
identidade fixa da propria maquina e cadastrada automaticamente no primeiro
contato; nenhum segredo de pareamento precisa ser configurado.

Com a estacao em espera e o servidor publicado, gere o QR descartavel:

```powershell
python -m remote_control.pairing --server https://merotec.online/api/m231-remote/v1 --output m231-pairing.png
```

O QR usa o esquema `m231pro://pair`, expira em cinco minutos e funciona uma
unica vez. Ao escanear, o app envia `station_id`, `pairing_id`, `pairing_code`,
`controller_id` e `operator` para `POST /api/m231-remote/v1/pairing/claim`.
O servidor devolve um Bearer token vinculado somente a essa estacao, valido por
30 dias. Um novo celular precisa de um novo QR gerado pela estacao.

## Intertravamento por localizacao

Ao gerar o QR, o agente da estacao obtem automaticamente a posicao pelo
servico de localizacao do Windows. O Windows usa as fontes disponiveis no PC,
como GPS e redes Wi-Fi; nao e necessario digitar latitude ou longitude. Se o
servico estiver desativado, a permissao for negada ou a precisao nao for
fornecida, a estacao permanece sem geocerca e o inicio e bloqueado.

O app pede permissao de localizacao precisa e envia ao servidor uma posicao
capturada no momento do inicio. Por padrao, ela deve ter no maximo
100 m de erro e 120 s de idade; a tolerancia pode ser ajustada com
`M231_REMOTE_LOCATION_MAX_ACCURACY_M` e `M231_REMOTE_LOCATION_MAX_AGE_S`.
Sem localizacao automatica da estacao, sem GPS, com GPS simulado, posicao antiga
ou fora do raio, o comando `start` e rejeitado.

## Fluxo HTTP

Todas as rotas, exceto `GET /health`, exigem:

```text
Authorization: Bearer TOKEN_DA_ESTACAO
```

Depois da aquisicao, as rotas operacionais tambem exigem:

```text
X-Session-Token: TOKEN_DA_SESSAO
```

Ordem do fluxo:

1. `POST /v1/session/acquire`
2. `POST /v1/recipes/validate`
3. `POST /v1/runs/prepare`
4. confirmacao visual no app dos dados e da area segura
5. `POST /v1/runs/{run_id}/start`
6. `GET /v1/runs/current` para telemetria e progresso
7. comandos opcionais `pause`, `resume`, `cancel` ou `stop`
8. `POST /v1/session/release`

Corpo de aquisicao:

```json
{"controller_id":"app-tablet-01","operator":"operador-01"}
```

Exemplo de receita para `validate` e `prepare`:

```json
{
  "recipe": {
    "name": "Compressao em dois estagios",
    "force_limit_kn": 50,
    "steps": [
      {"action":"move","target_position_mm":25,"speed_mm_min":100,"tolerance_mm":0.1,"max_duration_s":60},
      {"action":"hold","duration_s":5,"max_duration_s":10},
      {"action":"move","target_position_mm":31.2,"speed_mm_min":50,"tolerance_mm":0.1,"max_duration_s":60},
      {"action":"hold","duration_s":5,"max_duration_s":10},
      {"action":"return","speed_mm_min":100,"tolerance_mm":0.1,"max_duration_s":60}
    ]
  }
}
```

O inicio deve reenviar exatamente `recipe_digest` e `confirmation_token`
recebidos em `prepare`, alem de `"operator_confirmed": true`.

## Validacao

```powershell
python -m unittest tests.test_remote_control -v
python -m unittest discover -s tests -v
```
