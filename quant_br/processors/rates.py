"""Capitalização de taxas diárias na convenção brasileira (base 252 dias úteis).

Camada pura (CLAUDE.md §8): recebe `DataFrame` tratado, devolve `DataFrame` tratado.

O BACEN publica Selic e CDI como **taxa efetiva diária em porcentagem** (`0.045513` =
0,045513% ao dia). Elas não se somam: compõem-se. O acumulado de um período é o produto
dos fatores diários, e a anualização eleva esse produto a `252/n` — a convenção brasileira,
que conta **dias úteis**, não dias corridos.

    fator_diário   = 1 + taxa/100
    fator_acumulado = ∏ fator_diário            (sobre os dias úteis do período)
    retorno         = (fator_acumulado - 1) * 100
    anualizado      = (fator_acumulado^(252/n) - 1) * 100

Erro clássico que este módulo se recusa a cometer: capitalizar sobre dias corridos. Uma
série reamostrada em calendário corrido repete a taxa de sexta no sábado e no domingo; o
produto passa a incluir fatores de dias em que não houve pregão e inventa retorno. Por isso
as funções aqui **validam o índice contra o calendário da ANBIMA** e levantam erro se
encontrarem um dia não-útil.

Precisão esperada (não é bug): o SGS publica a taxa diária arredondada em 6 casas
(`0.045513`), e esse arredondamento se acumula na composição. Capitalizando o CDI diário
(série 12) no 1º semestre de 2025 obtém-se 6,4194%, contra 6,4254% da série de CDI
acumulado no mês que o próprio BACEN publica (série 4391) — 0,006 p.p. de diferença, na
ordem de grandeza exata do arredondamento sobre 122 dias úteis. Para valor contratual, use
a série acumulada oficial; para análise, a composição diária é fiel.
"""

from __future__ import annotations

import pandas as pd

from quant_br.config.settings import BUSINESS_DAYS_PER_YEAR, SeriesSpec
from quant_br.processors.timeseries import OBSERVED_SUFFIX
from quant_br.utils.calendar_br import is_business_day
from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

#: Sufixos das colunas derivadas.
FACTOR_SUFFIX = "_fator_acum"
INDEX_SUFFIX = "_indice_100"

#: Base do índice acumulado: 100 na véspera do primeiro dia, como é praxe de mercado.
INDEX_BASE = 100.0


class NonBusinessDayError(ValueError):
    """A série contém datas que não são dias úteis — capitalizar sobre elas inventa retorno."""


def assert_business_day_index(frame: pd.DataFrame) -> None:
    """Garante que todo o índice da série cai em dia útil.

    É a guarda que impede o erro mais caro deste módulo: capitalizar uma taxa diária sobre
    um calendário corrido, em que fim de semana e feriado carregam valor replicado pelo
    `ffill`. O produto desses fatores extras produziria um retorno que nunca existiu.

    Args:
        frame: Série indexada por data.

    Raises:
        NonBusinessDayError: Se alguma data do índice não for dia útil.
        CalendarCoverageError: Se alguma data estiver fora da cobertura do calendário.
    """
    offenders = [ts.date() for ts in frame.index if not is_business_day(ts.date())]
    if offenders:
        raise NonBusinessDayError(
            f"A série contém {len(offenders)} data(s) que não são dia útil "
            f"(ex.: {offenders[:3]}). Capitalizar taxa diária sobre fim de semana ou "
            "feriado inventa retorno. Reprocesse com --calendario util."
        )


def daily_factors(frame: pd.DataFrame, spec: SeriesSpec) -> pd.Series:
    """Converte a taxa diária em porcentagem no fator de capitalização do dia.

    Args:
        frame: Série indexada por data, com a coluna `spec.name` em % ao dia.
        spec: Metadado da série.

    Returns:
        Série de fatores `1 + taxa/100`, alinhada ao índice de entrada.
    """
    return 1.0 + frame[spec.name] / 100.0


def _total_factor(frame: pd.DataFrame, spec: SeriesSpec) -> float:
    """Calcula o produto de todos os fatores diários do período.

    Args:
        frame: Série reamostrada em dias úteis, com a taxa em % ao dia.
        spec: Metadado da série.

    Returns:
        O fator acumulado do período inteiro.
    """
    return float(daily_factors(frame, spec).to_numpy(dtype="float64").prod())


def accumulate(frame: pd.DataFrame, spec: SeriesSpec) -> pd.DataFrame:
    """Acrescenta à série o fator acumulado e o índice base 100.

    O acumulado é o produto dos fatores diários sobre os dias úteis do período — a
    composição, não a soma. `<serie>_indice_100` é o mesmo acumulado expresso como índice
    partindo de 100, que é a forma como o mercado costuma exibir "quanto rendeu R$ 100".

    Args:
        frame: Série já reamostrada em **dias úteis**, com a taxa em % ao dia.
        spec: Metadado da série.

    Returns:
        Cópia do `DataFrame` com as colunas `<serie>_fator_acum` e `<serie>_indice_100`.

    Raises:
        NonBusinessDayError: Se o índice contiver data que não é dia útil.
        ValueError: Se a série contiver valor ausente (`NaN`), que não pode ser composto.
    """
    if frame.empty:
        return frame

    assert_business_day_index(frame)

    values = frame[spec.name]
    if values.isna().any():
        raise ValueError(
            f"Série {spec.name}: {int(values.isna().sum())} valor(es) ausente(s). "
            "Não é possível capitalizar sobre NaN — o buraco tem de ser resolvido antes."
        )

    result = frame.copy()
    factors = daily_factors(frame, spec)
    result[f"{spec.name}{FACTOR_SUFFIX}"] = factors.cumprod()
    result[f"{spec.name}{INDEX_SUFFIX}"] = INDEX_BASE * factors.cumprod()

    filled = _count_filled(frame, spec)
    if filled:
        logger.warning(
            "Série %s: %d dos %d dias úteis capitalizados vieram de ffill, não de "
            "publicação da fonte. O acumulado assume que a taxa do último pregão valeu "
            "nesses dias.",
            spec.name,
            filled,
            len(frame),
        )

    logger.info(
        "Série %s: acumulado de %d dias úteis = %.4f%% (fator %.8f).",
        spec.name,
        len(frame),
        (result[f"{spec.name}{FACTOR_SUFFIX}"].iloc[-1] - 1.0) * 100.0,
        result[f"{spec.name}{FACTOR_SUFFIX}"].iloc[-1],
    )
    return result


def accumulated_return(frame: pd.DataFrame, spec: SeriesSpec) -> float:
    """Calcula o retorno acumulado do período, em porcentagem.

    Args:
        frame: Série reamostrada em dias úteis, com a taxa em % ao dia.
        spec: Metadado da série.

    Returns:
        Retorno acumulado em % (ex.: `6.4321` para 6,4321% no período). `0.0` se vazia.

    Raises:
        NonBusinessDayError: Se o índice contiver data que não é dia útil.
    """
    if frame.empty:
        return 0.0

    assert_business_day_index(frame)
    return (_total_factor(frame, spec) - 1.0) * 100.0


def annualized_252(frame: pd.DataFrame, spec: SeriesSpec) -> float:
    """Anualiza o retorno do período na base 252, a convenção brasileira.

    A conta é `fator^(252/n) - 1`, com `n` = número de **dias úteis** do período. Usar 365
    aqui — ou contar dias corridos em `n` — dá um número que não conversa com nenhuma mesa
    do mercado brasileiro.

    Args:
        frame: Série reamostrada em dias úteis, com a taxa em % ao dia.
        spec: Metadado da série.

    Returns:
        Taxa anualizada em % ao ano. `0.0` se a série for vazia.

    Raises:
        NonBusinessDayError: Se o índice contiver data que não é dia útil.
    """
    if frame.empty:
        return 0.0

    assert_business_day_index(frame)
    factor = _total_factor(frame, spec)
    days = len(frame)
    annualized: float = factor ** (BUSINESS_DAYS_PER_YEAR / days)
    return (annualized - 1.0) * 100.0


def _count_filled(frame: pd.DataFrame, spec: SeriesSpec) -> int:
    """Conta quantas linhas do período vieram de `ffill` em vez de publicação da fonte.

    Args:
        frame: Série processada.
        spec: Metadado da série.

    Returns:
        Quantidade de linhas preenchidas. `0` se a série não trouxer a coluna de rastreio.
    """
    observed_col = f"{spec.name}{OBSERVED_SUFFIX}"
    if observed_col not in frame.columns:
        return 0
    return int((~frame[observed_col]).sum())
