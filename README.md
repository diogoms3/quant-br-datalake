# quant-br-datalake

[![CI](https://github.com/<seu-usuario>/quant-br-datalake/actions/workflows/ci.yml/badge.svg)](https://github.com/<seu-usuario>/quant-br-datalake/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue?logo=python&logoColor=white)](https://www.python.org/)
[![Testes](https://img.shields.io/badge/testes-186%20passing-brightgreen)](./tests)
[![Cobertura](https://img.shields.io/badge/cobertura-89%25-brightgreen)](./tests)
[![Lint](https://img.shields.io/badge/lint-ruff%20%2B%20black-000000?logo=ruff&logoColor=white)](https://docs.astral.sh/ruff/)
[![Type checked](https://img.shields.io/badge/mypy-strict-blue)](https://mypy-lang.org/)
[![Fontes](https://img.shields.io/badge/fontes-BACEN%20%C2%B7%20CVM%20%C2%B7%20B3-005c9e)](https://arquivos.b3.com.br/)
[![Licença](https://img.shields.io/badge/licen%C3%A7a-MIT-lightgrey)](./LICENSE)

> **Coleta resiliente de séries financeiras brasileiras.** Um comando, e a Selic, o CDI e o
> dólar chegam limpos, alinhados no calendário e prontos para o Excel do cliente ou o
> Parquet do backtest.

---

## O problema

Quem trabalha com dado macro-financeiro brasileiro conhece a rotina: abrir o site do
BACEN, escolher a série, baixar um CSV, arrumar a vírgula decimal no Excel, corrigir as
datas que viraram mês/dia, colar numa planilha, repetir para a próxima série — toda
semana, para sempre. É trabalho manual, silenciosamente sujeito a erro, e não escala.

Automatizar parece trivial até você tentar. As APIs públicas brasileiras têm um
comportamento que quebra o script ingênuo. **Estes quatro casos não são hipotéticos: foram
capturados da API do BACEN em produção durante a construção deste projeto**, e cada um
virou um teste de regressão:

| O que a API faz | O que o script ingênuo faz | O que este projeto faz |
|---|---|---|
| Série inexistente responde **HTTP 200 com HTML** | Aceita o lixo como se fosse dado | Valida o **corpo**, não o status; aborta sem retry |
| Intervalo sem dado responde **HTTP 404** | Trata como erro fatal e morre | Reconhece "sem observações"; resultado vazio é legítimo |
| Devolve **502 sem motivo** e funciona 1s depois | Perde a série | Retenta com backoff exponencial + jitter |
| Devolve valor como `"0.055131"` (ponto decimal) | Aplica regra BR e lê **55131,0** | Detecta o formato; a série não se corrompe |

O último é o mais perigoso: não levanta exceção nenhuma. Sua Selic vira 55.131% ao dia e
o backtest só vai contar a verdade meses depois.

## O valor

- **Zero trabalho manual.** `quant-br bacen --series selic,cdi,usd ...` e acabou.
- **Responde a pergunta do cliente.** Não entrega só a série: capitaliza Selic e CDI em
  base 252 e diz quanto rendeu no período — recusando-se a compor sobre fim de semana.
- **Não morre.** Timeout explícito, retry com backoff exponencial e jitter, e isolamento
  por série: uma série que falha não derruba as outras. O processo sai com exit code
  `0` (tudo certo), `1` (parcial) ou `2` (falha total) — pronto para cron e CI.
- **Dado correto por construção.** Datas `dd/MM/aaaa` parseadas com formato explícito,
  decimais tratados pelo formato real da fonte, e séries reamostradas sobre os **dias úteis
  reais da ANBIMA** — feriado móvel incluído. Gaps preenchidos por `ffill`, **nunca por
  média**, que fabricaria preço que nunca existiu.
- **Sai no formato de cada consumidor.** CSV para sistemas, JSON para APIs, Parquet para
  volume, e **XLSX formatado** (cabeçalho, freeze panes, filtro, data em `dd/mm/aaaa`)
  para o cliente de negócio que só quer abrir e olhar.

## Arquitetura

Camadas com fronteira rígida e dependência unidirecional. Um `fetcher` nunca escreve
arquivo; um `processor` nunca toca a rede. Trocar o BACEN pela CVM significa escrever um
fetcher novo — nada mais muda.

```
        from quant_br import serie, fundo      <- contrato público, estável
                  ┌──────────────┐
   api.py  ·  cli │  orquestram  │  isolam falhas, definem o exit code
                  └──────┬───────┘
       ┌─────────────────┼─────────────────┐
       ▼                 ▼                 ▼
┌─────────────┐  ┌───────────┐  ┌─────────────┐  ┌─────────────┐
│  fetchers/  │  │ storage/  │  │ processors/ │  │  exporters/ │
│             │  │           │  │             │  │             │
│ só rede.    │─▶│ só disco. │─▶│ só transfor-│─▶│ só escrita. │
│ retry, time-│  │ cache do  │  │ mação. parse│  │ csv · json  │
│ out, valida │  │ bruto: só │  │ BR, ffill,  │  │ parquet·xlsx│
│ o corpo.    │  │ o delta.  │  │ base 252.   │  │             │
└─────────────┘  └───────────┘  └─────────────┘  └─────────────┘
                       │                               │
                       ▼                               ▼
                  data/cache/                   data/processed/
                  data/raw/                     (painel tratado,
                  (bruto, reprocessável          pronto para uso)
                   offline)

          ┌────────────────────────────────────────────────┐
 utils/   │ logger · retry+backoff · parsing BR · calendário│  transversal
          └────────────────────────────────────────────────┘
```

O payload bruto é preservado em `data/raw/` **antes** de qualquer transformação: todo o
processamento é reproduzível offline, sem bater na API de novo.

## Instalação

```bash
pip install git+https://github.com/<seu-usuario>/quant-br-datalake.git
```

Ou, para desenvolver:

```bash
git clone https://github.com/<seu-usuario>/quant-br-datalake.git
cd quant-br-datalake
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Uso como biblioteca

É para isso que ele existe: ser a camada de dados dos **seus outros projetos**. Uma linha, e
o dado chega tratado em memória — sem CSV intermediário, sem subprocess.

```python
from quant_br import serie, fundo, curva_di, retorno_acumulado, retorno_anualizado

cdi = serie("cdi", "01/01/2025", "30/06/2025", acumular=True)
retorno_acumulado(cdi)      # 6.4194  (%)
retorno_anualizado(cdi)     # 13.71   (% a.a., base 252)
cdi["cdi_diario_indice_100"].iloc[-1]    # 106.42 — R$100 viraram isso

fii = fundo("00.017.024/0001-53", "01/05/2025", "30/06/2025")
retorno_acumulado(fii)      # 1.8462  (%) — pela razão entre cotas

curva = curva_di("10/07/2026")           # a curva de juros do Brasil
curva[["contrato", "du", "taxa"]].head(3)
#             contrato   du    taxa
# vencimento
# 2026-08-03    DI1Q26   16  14.152
# 2026-09-01    DI1U26   37  14.045
# 2026-10-01    DI1V26   58  13.981
```

O que vem de graça em toda chamada: reamostragem nos **dias úteis da ANBIMA**, `ffill` nos
gaps com a coluna `_is_observed` marcando o que é observação real, **cache incremental**
(a segunda chamada não vai à rede), retry com backoff, e parsing correto do dado BR.

O cache é escrito em `./data` do projeto que chama — nunca dentro do pacote instalado.
`QBR_DATA_DIR` aponta para outro lugar, se você quiser um lago compartilhado entre projetos.

`quant_br.api` é o **contrato público**: o que está abaixo dele (`fetchers`, `processors`,
`storage`) pode mudar de forma; a fachada, não.

## Uso como CLI

```bash
# Selic, CDI e dólar no 1º semestre de 2025, em quatro formatos
quant-br bacen --series selic,cdi,usd \
               --inicio 01/01/2025 --fim 30/06/2025 \
               --formato csv,json,parquet,xlsx
```

```
INFO | quant_br    | Pipeline iniciado | 3 série(s): selic_diaria(11), cdi_diario(12),
                     usd_brl(1) | calendário: util | formatos: csv, json, parquet, xlsx
INFO | bacen_sgs   | SGS 11 (selic_diaria): 122 observações brutas coletadas.
INFO | bacen_sgs   | SGS 12 (cdi_diario): 122 observações brutas coletadas.
INFO | bacen_sgs   | SGS 1 (usd_brl): 122 observações brutas coletadas.
INFO | timeseries  | Série selic_diaria: 122 observações -> 122 dias (calendário útil);
                     0 gaps preenchidos com ffill. Coluna selic_diaria_is_observed marca
                     o que é observação real.
INFO | timeseries  | Painel montado: 6 colunas x 122 datas (2025-01-02 a 2025-06-30).
INFO | writers     | XLSX escrito: data/processed/..._20250101_20250630.xlsx (122 linhas)
INFO | quant_br    | Pipeline concluído: 4 arquivo(s) em data/processed
```

Repare no `0 gaps`: no calendário de dias úteis da ANBIMA, as 122 observações do semestre
caem exatamente nos 122 dias em que houve pregão. Nenhuma linha precisou ser inventada —
que é como uma série financeira brasileira deveria ser.

Cada série vem acompanhada de uma coluna `_is_observed`, que diz se aquela linha é dado
publicado pela fonte ou preenchimento por `ffill`:

| data | usd_brl | usd_brl_is_observed |
|------------|--------|-------|
| 2025-01-02 | 6.2086 | true |
| 2025-01-03 | 6.1563 | true |
| 2025-01-06 | 6.1119 | true |

Isso importa mais do que parece. Uma série mensal reamostrada para diário — o IPCA, por
exemplo — repete o mesmo print ao longo de todo o mês. Somar a coluna crua daria `6.27`
onde o valor verdadeiro é `1.47`. Com a flag, o dado certo está a um filtro de distância:

```python
df.loc[df["ipca_mensal_is_observed"], "ipca_mensal"].sum()   # 1.47, o IPCA real
```

### Da série ao número que o cliente pediu

Ninguém liga para a coluna do CDI. A pergunta é *"quanto rendeu?"*. Com `--acumular`, o
pipeline capitaliza a taxa diária sobre os dias úteis do período — em base 252, a convenção
brasileira — e devolve o fator acumulado e o índice base 100:

```bash
quant-br bacen --series cdi --inicio 01/01/2025 --fim 30/06/2025 --formato xlsx --acumular
```

```
INFO | rates | Série cdi_diario: acumulado de 122 dias úteis = 6.4194% (fator 1.06419407).
```

| data | cdi_diario | cdi_diario_fator_acum | cdi_diario_indice_100 |
|------------|----------|----------|-----------|
| 2025-06-30 | 0.055131 | 1.064194 | **106.42** |

R$ 100 aplicados a 100% do CDI viraram R$ 106,42 no semestre.

Taxa diária **compõe, não soma**: 1% ao dia por dois dias é 2,01%, não 2%. E compõe sobre
**dias úteis**: se a série vier em calendário corrido, o fim de semana carrega a taxa de
sexta replicada pelo `ffill`, e o produto passa a incluir fatores de dias em que não houve
pregão. No exemplo de 4 a 7 de julho, isso levaria 2,01% a 4,06% — o dobro, do nada. Por
isso a capitalização **valida o índice contra o calendário da ANBIMA e se recusa a rodar**
sobre dias não-úteis, em vez de devolver um número bonito e errado.

Uma honestidade sobre precisão: o SGS publica a taxa diária arredondada em 6 casas, e esse
arredondamento se acumula. Nosso CDI composto do 1S25 dá 6,4194%, contra 6,4254% da série
de CDI acumulado que o próprio BACEN publica — 0,006 p.p., exatamente a ordem de grandeza
do arredondamento sobre 122 dias. Para valor contratual, use a série oficial acumulada;
para análise, a composição diária é fiel.

### Cache incremental: pronto para o cron

Sem cache, um cron diário que acompanha séries desde 2020 rebaixa cinco anos de histórico
toda madrugada só para descobrir a linha de ontem. O pipeline guarda o payload bruto e, na
execução seguinte, pede à API **apenas o que falta**:

```
1ª rodada  | 4 séries, 5 anos | 4.131 observações baixadas | 23s
2ª rodada  | mesmo pedido     |    16 observações baixadas |  2s
```

E o resultado é bit a bit idêntico ao de uma coleta sem cache — verificado com
`assert_frame_equal` sobre o painel inteiro.

Duas decisões sustentam a corretude:

**A cobertura é metadado explícito, não inferida do dado.** Se o cache olhasse apenas as
datas presentes para deduzir o que já baixou, todo fim de semana e feriado — em que a fonte
legitimamente não publica — pareceria um buraco, e seria rebaixado eternamente. O cache
registra "pedi de X a Y e a fonte respondeu isto", separando **"não existe" de "não
busquei"**.

**A cauda é sempre revalidada.** Séries do BACEN são publicadas com atraso: pedir hoje o
dado de hoje devolve vazio, mas o valor aparece amanhã. Sem revalidar o fim do intervalo,
aquele dia ficaria permanentemente vazio no cache. Os últimos 7 dias (`--refresh-tail`) são
sempre reconsultados, e o que voltar sobrescreve o que estava guardado — o que também pega
revisões de valor pela fonte.

De brinde, o cache dá **resiliência**: se a API cair mas o intervalo pedido já estiver
guardado, a série é entregue do disco e o pipeline nem percebe a queda. Se o cache não
cobrir o pedido, a série falha honestamente, em vez de entregar dado parcial fingindo estar
completo.

### Opções

| Flag | Descrição |
|---|---|
| `--series` | Apelidos (`selic,cdi,usd,ipca...`) ou códigos SGS diretos (`--series 433,11`) |
| `--inicio` / `--fim` | Período em `dd/MM/aaaa`. `--fim` é opcional (padrão: hoje) |
| `--formato` | `csv`, `json`, `parquet`, `xlsx` — combináveis |
| `--calendario` | `util` (padrão): dias úteis da ANBIMA. `corrido`: inclui fim de semana e feriado. `nativo`: sem reamostragem, ideal para IPCA/IGP-M |
| `--acumular` | Capitaliza as taxas diárias (Selic, CDI) em base 252 e acrescenta fator acumulado e índice base 100 |
| `--output-dir` | Destino da exportação (padrão: `data/processed/`) |
| `--no-cache` | Ignora o cache e rebaixa o intervalo inteiro |
| `--refresh-tail` | Dias no fim do intervalo sempre reconsultados na fonte (padrão: 7) |
| `--log-level` | `DEBUG` mostra cada URL chamada |

`quant-br bacen --help` lista o catálogo completo de séries.

## A curva de juros (B3)

O DI1 é o contrato mais líquido do país e **é** a curva de juros brasileira: cada vencimento
é uma taxa pré-fixada em base 252. É o insumo de marcação de renda fixa, inflação implícita,
risco de carrego e precificação de swap.

```bash
quant-br b3 --dia 10/07/2026 --formato xlsx
```

```
INFO | b3_di | B3 2026-07-10: curva de DI com 46 vencimentos (2026-08-03 a 2041-01-02);
               taxas de 13.856% a 14.267% a.a.
```

| vencimento | contrato | du | taxa | pu |
|------------|----------|------|--------|----------|
| 2026-08-03 | DI1Q26 | 16 | 14.152 | 99163.14 |
| 2027-01-04 | DI1F27 | 120 | 13.906 | 93988.14 |
| 2041-01-02 | DI1F41 | 3626 | 14.196 | 14807.02 |

Três regras de domínio que **não estão no arquivo** e sem as quais a curva sai errada:

**O código carrega o vencimento.** `DI1F27` = mês `F` (janeiro), ano 2027, pela convenção de
futuros (F=jan, G=fev, H=mar, J=abr, K=mai, M=jun, N=jul, Q=ago, U=set, V=out, X=nov, Z=dez).

**O vencimento é o 1º dia útil do mês**, não o dia 1º. Em 2027, 01/01 é feriado e 02–03/01 é
fim de semana: o `DI1F27` vence em **04/01/2027**. Sem o calendário da ANBIMA, essa data sai
errada e todo o resto desaba.

**A contagem de dias úteis inclui a data de referência e exclui o vencimento.** Errar por um
único dia é visível: contar 119 em vez de 120 no `DI1F27` produzia um PU R$ 48 acima do
publicado pela B3. Foi assim que a convenção foi confirmada aqui.

### A curva audita a si mesma

Com as três regras, o PU se reconstrói a partir da taxa:

```
PU = 100.000 / (1 + taxa/100) ** (du / 252)
```

O pipeline faz essa conta em **todos** os vencimentos e confere contra o PU publicado pela
B3. No pregão de 10/07/2026, o erro máximo foi de **meio centavo** — em 46 contratos, um
deles a 3.626 dias úteis (14 anos) de distância. É puro arredondamento das duas casas
decimais da B3.

Isso não valida só o parser: valida o **calendário da ANBIMA ao longo de 14 anos de
contagem** e a convenção de dias úteis. Se qualquer um dos dois estiver errado, a identidade
não fecha e o pipeline levanta erro em vez de entregar uma curva torta.

## Fundos da CVM

```bash
quant-br cvm --cnpj 00.017.024/0001-53 \
                   --inicio 01/05/2025 --fim 30/06/2025 --formato xlsx
```

```
INFO | cvm_fundos | CVM 05/2025: 10.8 MB baixados.
INFO | cvm_fundos | Fundo 00.017.024/0001-53: 1 linha duplicada da migração Res. 175
                    removida (mesmo dia sob 'FI' e 'CLASSES - FIF', valores idênticos).
INFO | quant_br   | Fundo 00.017.024/0001-53: cota de 38.483191 a 39.193675 —
                    retorno acumulado de 1.8462% em 41 observações.
```

A CVM não tem API: publica um ZIP de 11 MB por mês, com um CSV de 50 MB contendo **todos**
os fundos — meio milhão de linhas. Não há filtro por CNPJ na origem. Os meses fechados são
imutáveis e ficam em cache; o mês corrente é sempre rebaixado, porque a CVM ainda está
escrevendo nele.

E, de novo, o formato desmente a intuição. **Este CSV brasileiro usa ponto decimal e data
ISO** (`38.852959`, `2025-06-02`) — aplicar a regra BR aqui corromperia todos os valores.
Foi por isso que o `parse_numeric` decide o formato pelo conteúdo, em vez de assumir.

### As duas armadilhas da Resolução 175

**O schema mudou.** Até meados de 2023 o cabeçalho era `TP_FUNDO;CNPJ_FUNDO;DT_COMPTC`;
depois virou `TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC`. O pipeline detecta
**pelo cabeçalho**, nunca por uma data de corte — a CVM pode republicar histórico, e um
corte hardcoded quebraria em silêncio. Durante a migração, o mesmo fundo-dia aparece
duplicado sob os dois tipos; a duplicata é removida, mas só depois de conferir que os
valores realmente batem. Se divergirem, isso é conflito da fonte e o pipeline **grita** em
vez de escolher um.

**Um CNPJ pode ter várias subclasses, cada uma com cota própria.** No fundo
`00.888.897/0001-31`, no mesmo dia, convivem as cotas 61,647 e 61,762. Nesse caso **não
existe "a cota do fundo"** — devolver uma delas ao acaso daria um número plausível e errado.
O pipeline se recusa a adivinhar:

```
ERROR | Fundo 00.888.897/0001-31 tem 2 subclasses, cada uma com cota própria:
        ['MZMRC1747322915', 'RBMFN1747320951']. Informe qual usar com --subclasse.
```

### Catálogo de séries

Todos os códigos abaixo foram **validados contra a API em produção**:

| Apelido | SGS | Série | Unidade |
|---|---|---|---|
| `selic` | 11 | Selic efetiva diária | % a.d. |
| `selic_meta` | 432 | Meta Selic (Copom) | % a.a. |
| `selic_252` | 1178 | Selic anualizada base 252 | % a.a. |
| `cdi` | 12 | CDI efetivo diário | % a.d. |
| `cdi_252` | 4389 | CDI anualizado base 252 | % a.a. |
| `usd` | 1 | Câmbio USD/BRL (venda) | BRL |
| `eur` | 21619 | Câmbio EUR/BRL (venda) | BRL |
| `ipca` | 433 | IPCA — variação mensal | % a.m. |
| `igpm` | 189 | IGP-M — variação mensal | % a.m. |
| `poupanca` | 195 | Rendimento da poupança | % a.m. |

Qualquer outra série do SGS funciona pelo código numérico, mesmo fora do catálogo.

## Decisões de engenharia

**`ffill`, nunca média.** Um gap na série não é dado perdido — é o mercado fechado. A
leitura correta é "o último valor observado continua valendo até o próximo pregão", que é
*last observation carried forward*. Preencher com média inventa um valor que nunca existiu;
`bfill` seria pior, trazendo informação do futuro para o passado (look-ahead bias) e
inflando artificialmente qualquer backtest.

**Dia útil de verdade, não `BDay`.** O `BDay` do pandas conhece apenas fim de semana. O
calendário bancário brasileiro tem ~13 feriados nacionais por ano, e vários deles são
móveis — Carnaval, Sexta-feira Santa e Corpus Christi seguem a Páscoa e mudam de data todo
ano. O projeto carrega a lista oficial da ANBIMA (`config/calendars/`, 2001–2099) e
reamostra as séries sobre os dias úteis reais.

A diferença aparece na primeira semana santa que você encontrar. Entre 14 e 25/04/2025, o
BACEN publicou **8 observações — exatamente os 8 dias úteis**. No calendário corrido, essas
8 viram 12 linhas, e 4 delas são replicação pura: Sexta-feira Santa, sábado, domingo e
Tiradentes. Capitalizar um CDI diário sobre essas 12 linhas produz um retorno que nunca
existiu. É por isso que a convenção brasileira é base 252, e 252 é a contagem de dias
**úteis** — não uma constante mágica: 2025 tem 252, mas 2024 teve 253 e 2026 terá 249.

Fora da cobertura do calendário, a API levanta erro em vez de assumir "não é feriado".
Contagem errada de dias úteis é um bug que não deixa rastro.

**Retry só no que é transitório.** 5xx, 429 e timeout retentam. Um 404 ou 400 aborta na
primeira tentativa: erro determinístico não melhora com repetição, só queima cota. O
backoff usa *full jitter* — sem ele, dez séries coletadas em paralelo retentam no mesmo
instante e batem de novo no rate limit que as derrubou.

**Ausência não é zero.** Um valor faltante vira `NaN`, jamais `0.0`. Zero é um valor de
mercado legítimo (variação nula de índice) e confundir os dois corrompe a série em silêncio.

## Desenvolvimento

Todo push roda no CI (GitHub Actions) a mesma bateria abaixo, em Python 3.11, 3.12 e 3.13,
mais uma verificação de que o pacote instalado importa fora da árvore do repositório — com
a planilha de feriados embutida no wheel.

```bash
pip install -e ".[dev]"

pytest -q          # 186 testes; nenhum bate na rede real
ruff check .       # lint estrito: type hints e docstrings obrigatórios, print() proibido
black .
mypy quant_br
```

As regras permanentes do projeto estão em [`CLAUDE.md`](./CLAUDE.md).

## Roadmap

- [x] BACEN SGS — fatia vertical completa
- [x] Calendário de feriados ANBIMA (dias úteis reais, não `BDay` genérico)
- [x] CVM — informes diários de fundos
- [x] B3 — curva de juros DI futuro
- [x] Capitalização em base 252 (fator acumulado, índice base 100)
- [x] Cache incremental (só baixar o delta desde a última coleta)

## Licença

MIT.
