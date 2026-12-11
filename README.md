# M231 Test Lab

Programador independente para criar e validar sequências de ensaio de compressão,
tração, manutenção de posição e descompressão/retorno.

## Ensaios disponíveis

O movimento é controlado e validado pela posição/comprimento e pela velocidade de
deslocamento. A carga não é um alvo de controle na compressão: ela funciona como
limite de segurança. Se a leitura ultrapassar o limite configurado, o ensaio é
interrompido para proteger a máquina e o componente.

O teste de tração possui um fluxo próprio, com controle por carga-alvo, duração,
velocidade e intervalo de aquisição. O sistema oferece modelos para:

- tração de pino, com referência ASTM F606/F606M;
- tração de mola, com procedimento configurável;
- retorno automático à posição inicial, quando habilitado;
- parada por limite de carga, perda de telemetria ou condição de segurança.

No modelo padrão de compressão e retorno:

- velocidade de compressão: 100 mm/min;
- limite de carga de segurança: 61 kN;
- compressão até a posição configurada; o alvo é interpretado no sentido da
  compressão, portanto o comando físico desce (encoder negativo), enquanto a
  tração sobe (encoder positivo), independentemente do sinal digitado;
- espera configurável antes de iniciar a descompressão;
- descompressão automática até a posição inicial, na mesma velocidade usada na
  compressão;
- aquisição por deslocamento configurável (por padrão, um ponto a cada 10 mm),
  sem reduzir a frequência interna de verificação da carga de segurança;
- limites mínimo e máximo de posição validados antes da execução.

## Executar

```powershell
python main.py
```

## Estrutura do código

```text
main.py                    entrada da aplicação
m231pro/
  config.py                caminhos compartilhados
  core/simulation.py       regras, modelos e simulação dos ensaios
  core/storage.py          histórico SQLite de execuções e aquisições
  hardware/backend.py      API única da máquina e backend local
  hardware/ftdi.py         descoberta e transporte D2XX
  hardware/m231.py         protocolo e backend M231 nativos em Python
  ui/app.py                interface gráfica e apresentação dos resultados
tests/                     testes automatizados por responsabilidade
driver/                    DLLs D2XX necessárias para a FTDI
```

Os módulos Python da aplicação ficam no pacote `m231pro`; somente o ponto de
entrada permanece na raiz.

## Recursos

- funcionamento offline para criação, edição, simulação, gráficos, arquivos e
  relatórios;
- montagem, edição e reordenação de etapas;
- configuração de posição-alvo, velocidade, duração, espera, intervalo de
  aquisição, limites de posição, carga de segurança, carga-alvo e ciclos;
- simulação de compressão, tração e retorno antes do uso da máquina;
- salvamento e abertura de programas em JSON;
- comandos de subida, descida, tração, parada, retorno e zeragem pela mesma API
  local ou física;
- histórico de ensaios e amostras em `data/m231pro-results.sqlite3`;
- relatório PDF paginado com identificação, configuração, resumo, curva e tabela
  completa das aquisições;
- exportação em CSV de qualquer ensaio salvo no histórico;
- gráfico de posição × tempo e, nos ensaios de tração, carga × tempo;
- registro no CSV do intervalo, da espera, da variação de posição, do tempo entre
  pontos e da velocidade calculada;
- bloqueio da exportação quando a programação foi alterada depois da simulação,
  evitando misturar um resultado antigo com os valores atuais da tela.

## Operação offline e integração M231C

Sem uma máquina conectada, o sistema permanece integralmente utilizável pelo
backend local. Programação, controle manual simulado, execução, gráficos,
importação de métodos, CSV e histórico continuam ativos, e o indicador mostra
**MÁQUINA OFFLINE**.

**Detectar hardware** faz somente enumeração D2XX. **Conectar máquina** abre a
FTDI diretamente no processo Python, configura os parâmetros da M231 e exige uma
telemetria válida antes de habilitar o controle. Movimento, parada, zeragem,
retorno, aquisição e intertravamentos usam o protocolo binário nativo da
controladora.

Na máquina física, a carga não é zerada automaticamente ao conectar: isso
preserva uma pré-carga já aplicada na célula. Use **Zerar carga** somente com a
célula na condição de tara desejada.

## Rastreio da comunicação física

Antes do primeiro ensaio na máquina, a aplicação captura a conversa bruta com a
controladora sem alterar o protocolo. Ao abrir o executável, o arquivo padrão
`m231-comunicacao.log` é criado ao lado dele. Para escolher outro caminho,
defina `M231_PROTOCOL_LOG`, por exemplo:

```powershell
$env:M231_PROTOCOL_LOG = "$PWD\tmp\m231-v6-comunicacao.log"
python main.py
```

O arquivo é intencionalmente enxuto: registra somente os bytes enviados (`TX`)
e recebidos (`RX`) em hexadecimal, com tamanho e operação. O campo `hex` é a
evidência exata para comparar delimitador `0D`, comando, tamanho e codificação
7-bit. Em falhas de transporte ou de conexão, registra também um evento
`ERROR`/`CONNECT_TIMEOUT`; não registra ciclo de vida da aplicação, parâmetros
FTDI nem uma segunda cópia dos valores já presentes no quadro bruto.
O rastreio fica ativo por padrão; a variável apenas redireciona o arquivo.

Para o teste físico, salve também o arquivo inteiro após uma conexão bem-sucedida
e após reproduzir o defeito. Não altere baud, paridade, painel ou cabos entre as
duas capturas; assim é possível separar falha de abertura FTDI, ausência de RX,
quadro incompatível, telemetria válida com escalas incorretas e problema de
atualização do painel.

O codec do protocolo, os quadros de movimento, a telemetria fragmentada, a parada
no alvo, o limite de carga e os fluxos offline são testáveis sem a máquina. A
confirmação final de escalas, polaridade, fins de curso, emergência e resposta dos
sensores exige um ensaio assistido com o equipamento físico conectado.

## Releases Windows

O pacote Windows inclui as DLLs D2XX física e virtual nas arquiteturas x86 (32
bits) e x64 (64 bits). O pacote x86 deve ser gerado com Python/PyInstaller x86;
adicionar uma DLL x86 a um executável x64 não transforma o aplicativo em 32 bits.

Cada nova compilação deve receber uma versão explícita no formato `M231vN`.
A release atual desta linha é a `M231v6`; portanto, a próxima compilação deve
usar `M231v7`. Esse identificador é usado no EXE, na pasta do pacote e no ZIP;
não use mais o nome “Primeira-Versao”. O número deve avançar a cada nova
versão compilada.

O script identifica a arquitetura do interpretador usado e produz, por exemplo,
`release/M231v7-Windows-x64.zip` com Python x64.

Para gerar uma arquitetura específica, execute o script com o interpretador
correspondente:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_release.ps1 -Version M231v7 -Python C:\caminho\python-x86\python.exe
powershell -ExecutionPolicy Bypass -File .\build_release.ps1 -Version M231v7 -Python C:\caminho\python-x64\python.exe
```

O build valida a presença das quatro DLLs e exibe o SHA-256 do ZIP gerado. O
roteiro de execução é: escolher o próximo `M231vN`, compilar cada arquitetura,
validar o pacote e publicar o hash correspondente.

## Testes automatizados

```powershell
python -m unittest discover -s tests -v
```

Os testes cobrem a simulação de compressão e tração, a aquisição temporal, o
retorno, a persistência, os relatórios, o protocolo M231, o backend FTDI e o
emulador USB. O teste físico final deve ser feito sem carga e com procedimento de
segurança definido para o equipamento conectado.
