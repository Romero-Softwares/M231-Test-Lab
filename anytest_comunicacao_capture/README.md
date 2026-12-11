# Capturador de comunicacao AnyTest <-> M231

Este capturador observa o AnyTest original instalado no PC e registra as
chamadas D2XX feitas por ele. Ele nao inicia o software novo M231Pro, nao abre
uma segunda conexao com a maquina e nao altera a instalacao do AnyTest.

## Uso no PC da maquina

1. Feche o AnyTest se ele ja estiver aberto.
2. Extraia a pasta inteira do pacote.
3. Edite `executar_capturador.bat` com o caminho real do `TESTPro.exe`.
4. Execute `executar_capturador.bat`.
5. Use o AnyTest normalmente, faca os mesmos comandos que deseja investigar e
   feche o AnyTest para finalizar o arquivo.

Por padrao, o launcher inicia o `TESTPro.exe` original, com o diretorio de
trabalho original. Ele cria apenas uma sessao em `captures\sessions` contendo:

- a proxy `FTD2XX.DLL`;
- a DLL FTDI real renomeada para `FTD2XX_real.dll`;
- o log temporario e o manifesto da sessao.

Esse runtime e fornecido ao processo original pela busca de DLL do Windows,
sem copiar ou renomear arquivos dentro da pasta do AnyTest. Para manter a
mesma biblioteca do sistema, o launcher procura primeiro a DLL FTDI instalada
no Windows conforme a arquitetura do `TESTPro.exe`. A DLL real pode ser
informada explicitamente quando necessario:

```powershell
CapturadorAnyTest.exe --real-dll "C:\caminho\ftd2xx.dll" --anytest "C:\caminho\do\AnyTest\TESTPro.exe"
```

Se nao houver DLL FTDI instalada no sistema, o pacote usa a copia de fallback
incluida em `driver`; nesse caso, prefira informar a DLL real com `--real-dll`.

O AnyTest precisa ser fechado antes de iniciar a captura porque a DLL e
selecionada durante a inicializacao do processo. O capturador nao consegue
anexar retroativamente a uma instancia ja aberta.

## Arquivo capturado

O resultado fica em `captures\YYYYMMDD-HHMMSS.jsonl` e contem horario, PID/TID,
chamada D2XX, status, parametros e bytes de `FT_Read`/`FT_Write` em hexadecimal.

Para analisar um arquivo:

```powershell
CapturadorAnyTest.exe --summarize captures\20261210-090000.jsonl
```

## Modo legado

`--mode staged` ainda esta disponivel para diagnostico, mas executa uma copia
temporaria da pasta do AnyTest. Esse modo nao deve ser usado para descobrir o
protocolo da instalacao original quando ela depende de caminho, licenca ou
configuracao local.

## Limites

- A captura observa a camada D2XX no processo do AnyTest, que e onde os bytes
  sao entregues ao driver FTDI.
- Se o AnyTest carregar a DLL por um caminho absoluto ou usar uma API que
  ignore a busca normal de DLL, sera necessario um ponto de instrumentacao
  diferente; o manifesto e o log devem ser verificados nesse caso.
- O arquivo pode conter dados de ensaio e deve ser tratado como diagnostico
  interno.

## Compilacao

```powershell
powershell -ExecutionPolicy Bypass -File anytest_comunicacao_capture\build.ps1
```

O executavel fica em `anytest_comunicacao_capture\dist\CapturadorAnyTest.exe`.
