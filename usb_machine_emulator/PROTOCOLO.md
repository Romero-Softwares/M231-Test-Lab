# Protocolo do TESTPro na bancada virtual

## Escopo da identificação

Em 12/12/2026, a leitura dos metadados e das instruções .NET de
`anyTestPro2/TESTPro.exe` encontrou 21 métodos da classe `bo` que chamam
o transmissor `100669081`. Esses métodos e os chamadores do painel
produzem 34 códigos distintos. Dez apareceram nas capturas do TESTPro.
O inventário abrange essa versão e esse caminho de escrita.

O executável original e a cópia de trabalho tinham o mesmo SHA-256
`4C8F49F14ACC07DD257F853E1E9ED797D53F91E709152EDF0263FB386D25C1D1`.
Os identificadores de método abaixo são tokens decimais desse binário.

## Formato

O primeiro byte é o código. Cada grupo de quatro bytes de dados ocupa
cinco bytes no fio. Os quatro primeiros contêm sete bits por byte, com
o bit alto ligado. O último guarda os quatro bits restantes em 0x80–0x8F.
O terminador é 0x0D. Uma transferência USB pode juntar ou dividir quadros.
Os números usam ordem little-endian. Os tamanhos incluem código e terminador.

Cada código de movimento de 0 a 9 tem um espelho com código ASCII acrescido
de 40 decimal. Os dois transportam os mesmos dados. As duas colunas de
evidência distinguem observação no TESTPro e efeito no modelo virtual.

| Código e espelho | Bytes | Conteúdo | Captura do TESTPro | Emulador |
|---|---:|---|---|---|
| `0` / `X` | 7 | Velocidade float32 em mm/min, zero para parar | Sim | Movimento |
| `1` / `Y`, `2` / `Z` | 12 | Velocidade e posição int32 com referência ou contagem direta | Não | Decodifica |
| `3` / `[`, `4` / `\` | 12 | Velocidade e posição int32 sem soma da referência | Não | Decodifica |
| `5` / `]`, `6` / `^` | 12 | Velocidade e alvo int32 com escala de grande deformação | Não | Decodifica |
| `7` / `_`, `8` / 0x60 | 12 | Velocidade e alvo de força em contagens int32 | Apenas 7 e _ com campos zero | Contato linear simulado |
| `9` / `a` | 47 | Velocidade e quatro pares de alvos int32 | Não | Decodifica |
| `:` | 22 | Dois valores de posição e dois de força em contagens | Não | Decodifica |
| `<`, `=`, `>`, `?` | 7 | Int32 com escala de posição, grande deformação, força ou outro sensor | Não | Decodifica |
| `@` | 7 | Máscara de saídas digitais e seletor de operação | Sim | Registra |
| `A` | 7 | Identificação | Sim | Responde |
| `B` | 7 | Pedido de leitura de blocos de configuração | Sim | Registra |
| `C` | 87 | Cabeçalho de 4 bytes e bloco de 64 bytes para gravação | Não | Registra sem gravar |
| `F` | 22 | Consulta de perfil | Sim | Responde com perfil simulado |
| `G`, `H` | 42 | Valores de texto e unidades do painel | Sim | Exibe texto e identifica unidade |
| `I`, `J` | 42 | Blocos de imagem do painel | Não | Reconstrói bitmap de 128 × 64 |

Os campos de movimento sem modelo físico implementado são preservados.
O emulador interrompe a velocidade anterior ao receber essas modalidades.
O firmware pode aplicar outros limites, polaridades ou condições de parada.
Os códigos virtuais `P`, `R`, `U` e o `F` curto ficam fora dos 34 códigos.
A conexão nativa usa o reset da D2XX e não envia `R` nem `U` à FTDI física.

## Evidências relevantes

- **Força.** O método 100665686 usa `Ret2ForceZero` e alvo zero na chamada
  a 100668928. A rotina converte o alvo pela escala da célula, aplica
  direção e referência, escolhe 7 ou 8 e repete o quadro com o espelho.
  O primeiro bloco é float32 e o segundo é int32. A rotina termina com
  velocidade zero. A polaridade da máquina instalada ainda exige conferência.
- **Saídas digitais.** O evento `OutIOEventHandler` liga 100665784 a
  100665786. Os métodos 100668938 e 100668939 enviam a máscara de oito
  bits com ou sem 0x100 via 100668937. Valores capturados de 511, 1,
  257, 4 e 268. O efeito elétrico de cada bit permanece desconhecido.
- **Configuração.** Os métodos 100665805 e 100665804 enviam `B` com
  seletor 0x7E ou 0xFF e aguardam blocos de 64 bytes. A captura anterior
  registrou seis tentativas de cada. 100665810 e 100665812 usam 100668943
  para enviar `C` e depois conferem a leitura. O emulador não fornece
  blocos fictícios nem confirma gravações.
- **Telemetria.** No quadro 0x7F, 100668910 usa os bytes decodificados
  12–15 para posição e 16–19 para grande deformação. As telas
  `PositionAdjForm` e `LargeDeformAdjForm` configuram, respectivamente,
  as escalas 67112236 e 67112235. A interface seleciona
  `M231Calibration(m223_layout=True)` pela descrição exata `M223Pro`.
  Tanto a DLL virtual quanto o USB virtual recebem o encoder no quarto
  inteiro. O modelo interno usa o quinto antes da conversão por
  `for_m223_usb`.

## Sessão nativa do M231Pro

Na DLL virtual, o M231Pro envia `R` seguido de `A` e só aceita telemetria
com checksum válido após a resposta de identificação. O painel gráfico
usa o medidor 3. Essa sessão mantém a escala nativa de 65.000 contagens
por kN e −0,01 mm por contagem do encoder, inclusive em tração. A opção
`--ensaio` do painel altera o contato mecânico do corpo de prova. O modo 2
do TESTPro Compress e suas escalas são independentes dessa escolha.
As DLLs físicas conservam a calibração da máquina instalada.

## Conexão ao trocar de ensaio

No TESTPro analisado, o método 100668916 passa 34 (0x22) ao setter
100669085. O leitor 100669087 compara a fila D2XX com esse limite antes
da leitura normal. Uma resposta de identificação `A` tem 7 bytes e uma
resposta de perfil `F` tem 22. Se a fila estiver abaixo de 34 bytes depois
das respostas, o próximo ciclo acrescenta uma amostra de 37 bytes. Assim,
uma única consulta basta para o cliente ler 44 ou 59 bytes, respectivamente.

Em `anyTestPro2/m231_shim.log`, às 19:04:17 o cliente leu duas respostas
`F` juntas (44 bytes). Na reabertura às 19:21:24, a identificação terminou,
mas houve apenas uma consulta `F`, às 19:21:25.585, sem leitura posterior.
Ambas as sessões pediram o modo 2. O modo indica o perfil de comunicação
e não basta para identificar o ensaio selecionado na interface.

A frequência de atendimento do painel vale para todos os modos. As escalas
observadas em Compress continuam associadas ao modo 2. Os testes varrem o
byte de modo de 0 a 255 para conferir o transporte, sem atribuir nomes de
ensaio ou calibrações aos demais valores.

## Zeragem no painel do TESTPro Compress

Na captura de 12/12/2026, as máscaras `@257`, `@4` e `@268` acompanham
a parada. O visor continua mostrando carga e posição após as três.
Em `anyTestPro2/m231_shim.log`, os campos de oito caracteres de `G`
registram mudanças independentes.

| Hora | Carga (kN) | Posição (mm) |
|---|---:|---:|
| 16:38:50.916 | 2,482 | 50,018 |
| 16:38:52.460 | 1,600 | 0,0000 |
| 16:38:53.991 | 0,000 | 0,0000 |

O painel virtual acompanha a passagem de cada campo de um valor diferente
de zero para zero em dois quadros válidos com a máquina parada e os oito
bytes finais nulos. A primeira leitura serve de referência para comparar
as seguintes. A mudança afeta apenas a indicação local. A telemetria
preserva a carga e o encoder brutos para o TESTPro aplicar a própria tara.
O movimento seguinte aparece como variação a partir da referência local.
Os comandos virtuais explícitos `P` e `F` curto continuam atuando no modelo.

Essa detecção depende de o TESTPro enviar zero no visor. Uma passagem
apenas por valores próximos de zero pode atrasar ou impedir a atualização.
Na sessão das 16:14, por exemplo, o primeiro zero exato de carga após a
parada aparece às 16:14:57.724, com a posição mantida em 52,221 mm.

## Validação reproduzível

Na raiz do projeto, com os registros locais da bancada, execute

```powershell
python -m usb_machine_emulator.audit usb_machine_emulator/.runtime/usb-20261212T134030633734Z.jsonl usb_machine_emulator/.runtime/usb-20261212T135807301361Z.jsonl
```

A auditoria opera offline e confere a estrutura dos quadros, os espelhos,
a codificação de velocidade do M231Pro e as respostas A/F enfileiradas.
Um registro incompleto, um quadro rejeitado ou uma divergência produz
saída diferente de zero. O auditor não verifica o efeito físico dos comandos.

As duas capturas históricas têm o último bloco zerado em amostras com
soma diferente de zero. Com a verificação atual, a auditoria dos arquivos
originais retorna erro de checksum em 23.764 e 320 amostras, respectivamente.
As quatro respostas A/F de cada arquivo conferem. Reproduzir somente os
pedidos do host no emulador atual gera novas amostras com checksum válido.

| Registro | Resultado histórico da captura |
|---|---|
| TESTPro, final 134030633734Z | 63 quadros, 19 pares 0/X, 2 pares 7/_, 4 respostas A/F coincidentes e 24.663 telemetrias enfileiradas |
| Bancada atualizada, final 135807301361Z | 91 quadros, 912 telemetrias enfileiradas, 4 respostas A/F coincidentes, nenhuma rejeição ou fragmento pendente |

O segundo registro combina o backend nativo, a reprodução acelerada de
63 quadros do primeiro registro e 12 pedidos B anteriores, dois pares
sintéticos de força e uma parada final. A árvore PnP confirmou o controlador
virtual Merotec antes do ensaio. Pelo driver FTDI do Windows, o backend
desceu a −2,05 mm, registrou 0,0518 kN simulados, voltou a 0,00 mm e
parou. O quinto campo permaneceu zero no teste de alvos. A posição atingiu
−200 e −100 contagens com carga de 3.250 e zero contagens, respectivamente.
São medições da simulação. Calibração, sensores, saídas e comportamento
do controlador físico permanecem sem validação.
