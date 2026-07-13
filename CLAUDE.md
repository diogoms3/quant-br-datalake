# CLAUDE.md — quant-br-datalake

Contrato permanente do projeto. Estas regras valem para **toda sessão futura** e não são
negociáveis. Em caso de conflito entre uma instrução pontual e este documento, pergunte
antes de violar uma regra daqui.

## 1. Contexto e propósito

Data lake / motor de ETL para séries financeiras brasileiras (BACEN, CVM, ANBIMA, B3).
Dois objetivos simultâneos:

1. **Produto**: resolver automação de coleta de séries para clientes reais.
2. **Vitrine**: repositório público — o código é lido por terceiros. Qualidade de leitura
   importa tanto quanto corretude.

## 2. Stack e estilo

- **Python 3.11+**. Use recursos modernos (`X | None`, `match`, `dataclasses`).
- **PEP 8 estrito**. Linha máx. 100 chars. Formatação via `black`, lint via `ruff`.
- **Type hinting obrigatório em toda função** — parâmetros e retorno, sem exceção.
  Módulos públicos devem passar em `mypy` sem `Any` implícito.
- **Docstrings estilo Google** em todo módulo, classe e função pública:
  `Args:`, `Returns:`, `Raises:`.
- Nomes de funções/variáveis em inglês; docstrings e comentários podem ser em PT-BR.

## 3. Realidade do dado brasileiro (a fonte de quase todo bug)

O mercado BR entrega dado sujo por padrão. Assuma sempre o pior:

- **Decimal com vírgula** (`"1.234,56"`) e milhar com ponto. Nunca use `float()` direto
  numa string vinda de API/CSV brasileiro — passe pelo parser do projeto.
- **Datas `dd/MM/aaaa`**. Nunca deixe o pandas inferir formato (`dayfirst` implícito é
  fonte de silent bug: 03/04 vira 4 de março). Sempre `format="%d/%m/%Y"` explícito.
- **Mas não presuma o formato BR: verifique.** Nem toda fonte brasileira usa vírgula
  decimal. O SGS devolve `"0.055131"` (ponto) e a CVM publica `2025-06-02` (ISO). Aplicar
  a regra BR nesses casos corrompe tudo em silêncio. **Sonde a fonte real antes de codar**
  e escolha o parser pelo formato observado, nunca pela nacionalidade da fonte.
- **Schema de fonte pública muda.** A CVM trocou o cabeçalho inteiro na Resolução 175.
  Detecte o schema **pelo conteúdo** (cabeçalho), nunca por uma data de corte hardcoded:
  a fonte pode republicar histórico, e o corte quebraria sem aviso.
- **Feriados**: o calendário BR (ANBIMA) não é o `BDay` do pandas. Feriado ≠ fim de semana
  e move-se por ano (Carnaval, Sexta-feira Santa e Corpus Christi seguem a Páscoa).
  **Nunca use `BDay`, `bdate_range` ou `freq="B"`** — eles só conhecem fim de semana e
  tratariam a Sexta-feira Santa como dia útil. Todo cálculo de dia útil passa por
  `quant_br/utils/calendar_br.py`, que lê a lista oficial versionada em
  `quant_br/config/calendars/` (dentro do pacote: precisa viajar no wheel).
  Fora da cobertura da planilha (2001–2099), a API **levanta erro** em vez de assumir
  "não é feriado": contagem errada de dias úteis é um bug sem sintoma visível.
- **Base 252**: CDI e Selic são anualizados sobre **dias úteis**, não dias corridos. O
  calendário de saída padrão das séries é o de dia útil, por isso.
- **Taxa diária compõe, não soma.** O acumulado é `∏(1 + taxa/100)` sobre dias úteis, nunca
  a soma das taxas. E jamais capitalize sobre calendário corrido: o fim de semana carrega
  valor replicado por `ffill`, e compor esses fatores inventa retorno que nunca existiu.
  `quant_br/processors/rates.py` valida o índice e se recusa a rodar sobre dia não-útil.
- Só faz sentido capitalizar o que é **taxa** (`% a.d.`). Câmbio é preço; IPCA é variação
  mensal. Compor qualquer um dos dois produz número sem significado.
- **DI futuro**: o código do contrato carrega o vencimento (`DI1F27` = janeiro/2027, pela
  convenção de letras F..Z), o vencimento é o **1º dia útil do mês** (não o dia 1º), e a
  contagem de dias úteis **inclui a data de referência e exclui o vencimento**. Errar
  qualquer uma das três produz PU errado. Sempre que houver identidade entre grandezas
  publicadas (PU e taxa), **use-a para auditar a fonte e o próprio código** — foi ela que
  confirmou a convenção de contagem e valida o calendário ao longo de 14 anos.
- **`NaN` é ausência, não número.** Um campo vazio de CSV chega ao parser como `NaN`;
  devolvê-lo como float deixa o buraco passar por valor válido, e passa em silêncio —
  toda comparação com `NaN` é falsa, então nenhuma validação o pega.
- **APIs instáveis**: BACEN/CVM caem, retornam 200 com corpo vazio, ou devolvem HTML de
  erro com `Content-Type: application/json`. Trate o conteúdo, não só o status code.
- **Séries podem não existir** ou vir vazias para o intervalo pedido. Isso é um caso
  esperado, não uma exceção fatal.

## 4. Rede — regra dura

**TODA chamada de rede** obrigatoriamente tem:

- `timeout` explícito (nunca `requests.get(url)` sem timeout — trava o pipeline p/ sempre).
- **retry com backoff exponencial** via o decorator de `quant_br/utils/retry.py`.
- Jitter no backoff, para não sincronizar retentativas de múltiplas séries.
- Retry **apenas** em falhas transitórias (timeout, conexão, 5xx, 429).
  **Nunca** retentar 4xx determinístico (404 = série inexistente; retentar é desperdício).

Uma falha de rede numa série **não pode** derrubar o pipeline inteiro. Isole por série,
logue o erro e siga; ao final, reporte o que falhou.

## 5. Séries temporais — regra dura

- **NUNCA preencher faltantes com média, mediana, zero ou interpolação.** Isso inventa
  dado que não existiu e contamina backtest com viés (look-ahead / suavização artificial).
- O gap de fim de semana/feriado significa "o mercado estava fechado, o último valor
  observado continua valendo". A operação correta é **`.ffill()`** (last observation
  carried forward), após reamostrar para frequência diária.
- **Nunca `.bfill()`**: propagaria valor do futuro para o passado = look-ahead bias.
- Essa escolha deve estar **documentada no código**, na docstring da função que a aplica.
- **Todo dado preenchido deve ser rastreável.** Ao reamostrar, emita a coluna booleana
  `<serie>_is_observed`: `True` = a fonte publicou aquele valor naquela data; `False` = a
  linha veio do `ffill`. Sem essa marca, quem consome o Parquet não distingue observação de
  replicação, e uma soma ingênua sobre série mensal reamostrada conta o mesmo print 30x.
- Preserve a série bruta em `data/raw/` antes de qualquer transformação. Todo processamento
  é reproduzível a partir do raw.

## 6. Logging

- Módulo `logging` da stdlib, via `quant_br/utils/logger.py`. **`print()` é proibido** em
  código de produção (aceitável apenas em `notebooks/`).
- Logs estruturados e acionáveis: incluam **qual série, qual intervalo, qual tentativa**.
  `logger.error("falhou")` é inútil.
- Níveis: `DEBUG` (payload/URL), `INFO` (progresso do pipeline), `WARNING` (degradação
  recuperada: retry, série vazia), `ERROR` (falha que perde dado).
- Bibliotecas nunca configuram o root logger; só a CLI chama `setup_logging()`. A API
  pública (`api.py`) é biblioteca: **não** configura logging, só emite.

## 7. Exportação

Todo dataset tratado deve poder sair em 4 formatos, em `data/processed/`:

| Formato   | Destino                | Regra                                          |
|-----------|------------------------|------------------------------------------------|
| `csv`     | sistemas / integração  | UTF-8 com BOM (`utf-8-sig`) p/ abrir no Excel BR |
| `json`    | APIs / front           | datas em ISO-8601, `orient="records"`          |
| `parquet` | volume / analytics     | compressão snappy, tipagem preservada          |
| `xlsx`    | **cliente de negócio** | formatado: cabeçalho, freeze panes, largura, data e número em formato BR |

O `.xlsx` é entregável de cliente — feio não serve.

## 8. Arquitetura

Nada de script gigante. Camadas com fronteira clara e dependência unidirecional:

```
quant_br/api.py       -> CONTRATO PÚBLICO. Fachada para quem usa como biblioteca.
quant_br/cli.py       -> CLI (argparse). Orquestra, como a api.py.
quant_br/config/      -> constantes, catálogo de séries, paths, calendário. Sem lógica.
quant_br/fetchers/    -> só fala com a rede. Devolve dado BRUTO. Não limpa, não tipa.
quant_br/storage/     -> só disco. Cache do bruto. Não fala com a rede, não transforma.
quant_br/processors/  -> só transforma. Recebe bruto, devolve DataFrame. Sem I/O de rede.
quant_br/exporters/   -> só escreve. Recebe DataFrame tratado. Não transforma.
quant_br/utils/       -> logger, retry, parsing BR, calendário. Sem dependência das acima.
```

`api.py` e `cli.py` são as únicas camadas que conhecem todas as outras.

**`api.py` é contrato público**: outros projetos dependem dele. Mudança que quebra a
assinatura de `serie()`, `fundo()`, `retorno_acumulado()` ou `retorno_anualizado()` é
breaking change — versione. O que está abaixo pode mudar de forma livremente.

**Nunca derive path de escrita da localização do pacote.** Instalado via `pip`, isso
apontaria para dentro do `site-packages`. Todo caminho de dado sai de `DATA_DIR`, que é
`./data` do processo que chama, sobrescrito por `QBR_DATA_DIR`.

O cache **não** vive dentro do fetcher: quem decide o que já se tem é o orquestrador, e o
fetcher continua sendo uma função pura de rede. Isso mantém o fetcher testável sem disco e
o cache testável sem rede.

Regra: um `fetcher` nunca importa um `exporter`. Um `processor` nunca faz `requests.get`.
Se você precisar violar isso, a abstração está errada — pare e repense.

## 9. Testes

- `pytest`. Testes de `fetchers` **nunca** batem na rede real: mocke a resposta HTTP.
- Todo parser de dado BR (data, decimal) precisa de teste com o caso patológico real
  (`"1.234,56"`, `"31/12/2024"`, valor vazio, `null`).
- Todo bug corrigido vira um teste de regressão.

## 10. Git / higiene

- `data/`, `.venv/`, `__pycache__/`, `*.xlsx` locais e `.env` **nunca** entram no repo.
- Segredos só via variável de ambiente / `.env`. Nenhuma credencial hardcoded, jamais.
