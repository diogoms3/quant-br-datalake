"""Curva de juros DI futuro, a partir do arquivo consolidado da B3.

Camada pura (CLAUDE.md §8): recebe o CSV bruto, devolve a curva tratada. Sem rede, sem disco.

O DI1 é o contrato mais líquido do mercado brasileiro e **é** a curva de juros do país: cada
vencimento é uma taxa pré-fixada em base 252. É o insumo de tudo — marcação de renda fixa,
inflação implícita (contra a NTN-B), risco de carrego, precificação de swap.

Três regras de domínio que o parser precisa saber, e que nenhuma delas está no arquivo:

**O código carrega o vencimento.** `DI1F27` = contrato DI1, mês `F` (janeiro), ano 2027. As
letras seguem a convenção de futuros: F=jan, G=fev, H=mar, J=abr, K=mai, M=jun, N=jul,
Q=ago, U=set, V=out, X=nov, Z=dez.

**O vencimento é o 1º dia útil do mês** — não o dia 1º. Em 2027, janeiro começa numa
sexta-feira, mas 01/01 é feriado: o vencimento do `DI1F27` é 04/01/2027. Sem o calendário da
ANBIMA, essa data sai errada e todo o resto desaba.

**A contagem de dias úteis inclui a data de referência e exclui o vencimento.** Errar isso
por um único dia produz um PU visivelmente errado — foi assim que a convenção foi
descoberta e confirmada aqui.

Com as três, o PU se reconstrói a partir da taxa:

    PU = 100.000 / (1 + taxa/100) ** (du / 252)

E é essa identidade que o módulo usa para **auditar a própria fonte**: reconstruído contra
o PU publicado pela B3 em 10/07/2026, o erro máximo foi de meio centavo em 48 mil reais —
puro arredondamento das duas casas decimais da B3.
"""

from __future__ import annotations

import io
import re
from datetime import date, timedelta

import pandas as pd

from quant_br.utils.br_parsing import parse_numeric
from quant_br.utils.calendar_br import business_days, is_business_day
from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

#: Convenção de códigos de mês dos futuros. `F` = janeiro, e assim por diante.
MONTH_CODES: dict[str, int] = {
    "F": 1,
    "G": 2,
    "H": 3,
    "J": 4,
    "K": 5,
    "M": 6,
    "N": 7,
    "Q": 8,
    "U": 9,
    "V": 10,
    "X": 11,
    "Z": 12,
}

#: `DI1` + letra do mês + dois dígitos do ano. Ex.: `DI1F27`.
DI_TICKER = re.compile(r"^DI1(?P<mes>[FGHJKMNQUVXZ])(?P<ano>\d{2})$")

#: Valor de face do contrato de DI: 100.000 pontos no vencimento.
FACE_VALUE = 100_000.0

#: Base de dias úteis por ano — a convenção brasileira.
DAY_COUNT = 252

#: Tolerância da auditoria PU vs taxa. A B3 publica o PU com 2 casas; o erro de
#: reconstrução tem de caber no arredondamento, com folga.
PU_TOLERANCE = 0.05

_STATUS_ROWS = 1
_SEPARATOR = ";"


class InconsistentCurveError(ValueError):
    """O PU e a taxa publicados pela B3 não se reconciliam. A fonte se contradiz."""


def maturity_of(ticker: str, reference: date) -> date:
    """Deduz a data de vencimento de um contrato de DI a partir do seu código.

    O vencimento é o **primeiro dia útil** do mês codificado — não o dia 1º. Em 2027,
    01/01 é feriado e 02-03/01 é fim de semana: o `DI1F27` vence em 04/01/2027.

    O ano vem com dois dígitos e é resolvido para a janela de 100 anos que começa no século
    da data de referência (`27` em 2026 é 2027, não 1927).

    Args:
        ticker: Código do contrato, ex.: `"DI1F27"`.
        reference: Data do pregão, usada para desambiguar o ano de dois dígitos.

    Returns:
        Data de vencimento do contrato.

    Raises:
        ValueError: Se o código não for um contrato de DI reconhecível.

    Example:
        >>> maturity_of("DI1F27", date(2026, 7, 10))
        datetime.date(2027, 1, 4)
    """
    match = DI_TICKER.match(ticker.strip().upper())
    if match is None:
        raise ValueError(f"Código de DI irreconhecível: {ticker!r}. Esperado algo como 'DI1F27'.")

    month = MONTH_CODES[match.group("mes")]
    year = (reference.year // 100) * 100 + int(match.group("ano"))

    day = date(year, month, 1)
    while not is_business_day(day):
        day += timedelta(days=1)
    return day


def business_days_to(reference: date, maturity: date) -> int:
    """Conta os dias úteis do prazo do contrato, na convenção do DI.

    A contagem **inclui** a data de referência e **exclui** o vencimento. Não é uma escolha
    estética: errar por um dia desloca o PU de forma visível — em 10/07/2026, contar 119 em
    vez de 120 dias úteis no `DI1F27` produzia um PU 48 reais acima do publicado pela B3.

    Args:
        reference: Data do pregão.
        maturity: Data de vencimento.

    Returns:
        Quantidade de dias úteis do prazo. `0` se o vencimento for igual à referência.

    Raises:
        ValueError: Se o vencimento for anterior à referência.
    """
    if maturity < reference:
        raise ValueError(f"Vencimento {maturity} é anterior à referência {reference}.")
    if maturity == reference:
        return 0

    return len([d for d in business_days(reference, maturity) if d != maturity])


def price_from_rate(rate: float, days: int) -> float:
    """Calcula o PU do contrato a partir da taxa, na convenção base 252.

    Args:
        rate: Taxa anual em %, base 252 (ex.: `13.906`).
        days: Dias úteis até o vencimento.

    Returns:
        O preço unitário, em pontos (100.000 no vencimento).
    """
    discount: float = (1.0 + rate / 100.0) ** (days / DAY_COUNT)
    return FACE_VALUE / discount


def parse_curve(csv_text: str, reference: date, audit: bool = True) -> pd.DataFrame:
    """Extrai a curva de DI do arquivo consolidado da B3.

    Args:
        csv_text: Conteúdo bruto do CSV do pregão.
        reference: Data do pregão.
        audit: Se `True` (padrão), reconstrói o PU a partir da taxa e confere contra o PU
            publicado. Divergência acima da tolerância é erro, não aviso.

    Returns:
        `DataFrame` indexado pelo vencimento, com as colunas `contrato`, `du` (dias úteis),
        `taxa` (% a.a., base 252), `pu` (preço de ajuste) e `pu_teorico`. Ordenado do
        vencimento mais curto ao mais longo.

    Raises:
        InconsistentCurveError: Se o PU publicado não reconciliar com a taxa publicada.
        ValueError: Se o arquivo não tiver as colunas esperadas.
    """
    # A primeira linha é "Status do Arquivo: Final" — não o cabeçalho. Ler sem pular
    # desalinha o arquivo inteiro.
    frame = pd.read_csv(
        io.StringIO(csv_text),
        sep=_SEPARATOR,
        skiprows=_STATUS_ROWS,
        dtype=str,
        encoding_errors="replace",
    )

    required = {"TckrSymb", "AdjstdQt", "AdjstdQtTax"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(
            f"Arquivo da B3 sem as colunas {sorted(missing)}. Recebidas: {list(frame.columns)}"
        )

    di = frame[frame["TckrSymb"].str.match(DI_TICKER, na=False)].copy()
    if di.empty:
        logger.warning("B3 %s: nenhum contrato de DI1 no arquivo.", reference)
        return _empty_curve()

    rows = []
    for _, row in di.iterrows():
        ticker = str(row["TckrSymb"])

        # Decimal com VÍRGULA: aqui a regra brasileira clássica vale de verdade.
        rate = parse_numeric(row["AdjstdQtTax"])
        price = parse_numeric(row["AdjstdQt"])
        if rate is None or price is None:
            # Contrato listado mas sem ajuste no dia (sem negócio nem preço de referência).
            logger.debug("B3 %s: %s sem taxa/PU de ajuste; descartado.", reference, ticker)
            continue

        maturity = maturity_of(ticker, reference)
        days = business_days_to(reference, maturity)
        rows.append(
            {
                "vencimento": maturity,
                "contrato": ticker,
                "du": days,
                "taxa": rate,
                "pu": price,
                "pu_teorico": price_from_rate(rate, days),
            }
        )

    if not rows:
        logger.warning("B3 %s: nenhum contrato de DI1 com ajuste publicado.", reference)
        return _empty_curve()

    curve = pd.DataFrame(rows).set_index("vencimento").sort_index()
    curve.index = pd.DatetimeIndex(curve.index, name="vencimento")

    if audit:
        _audit(curve, reference)

    logger.info(
        "B3 %s: curva de DI com %d vencimentos (%s a %s); taxas de %.3f%% a %.3f%% a.a.",
        reference,
        len(curve),
        curve.index.min().date(),
        curve.index.max().date(),
        curve["taxa"].min(),
        curve["taxa"].max(),
    )
    return curve


def _empty_curve() -> pd.DataFrame:
    """Constrói uma curva vazia com o schema correto.

    Returns:
        `DataFrame` sem linhas, com as colunas esperadas.
    """
    return pd.DataFrame(
        {
            "contrato": pd.Series(dtype="object"),
            "du": pd.Series(dtype="int64"),
            "taxa": pd.Series(dtype="float64"),
            "pu": pd.Series(dtype="float64"),
            "pu_teorico": pd.Series(dtype="float64"),
        },
        index=pd.DatetimeIndex([], name="vencimento"),
    )


def _audit(curve: pd.DataFrame, reference: date) -> None:
    """Confere que o PU publicado reconcilia com a taxa publicada.

    É uma auditoria da fonte, não do nosso código — mas ela captura, de quebra, qualquer
    erro nosso de calendário ou de convenção de contagem: se o `du` estiver errado por um
    dia, o PU teórico não fecha e isto grita.

    Args:
        curve: Curva já montada.
        reference: Data do pregão, para mensagens.

    Raises:
        InconsistentCurveError: Se algum contrato divergir acima da tolerância.
    """
    error = (curve["pu_teorico"] - curve["pu"]).abs()
    worst = float(error.max())

    if worst > PU_TOLERANCE:
        piores = curve.assign(erro=error).nlargest(3, "erro")[["contrato", "du", "taxa", "pu"]]
        raise InconsistentCurveError(
            f"B3 {reference}: o PU reconstruído a partir da taxa não bate com o PU publicado "
            f"(erro máximo de {worst:.4f}, tolerância {PU_TOLERANCE}). "
            f"Isso indica convenção de contagem de dias úteis errada, calendário "
            f"desatualizado, ou inconsistência da fonte. Piores casos:\n{piores}"
        )

    logger.debug(
        "B3 %s: auditoria PU x taxa OK — erro máximo de %.4f em %d contratos.",
        reference,
        worst,
        len(curve),
    )
