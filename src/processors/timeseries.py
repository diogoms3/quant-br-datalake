"""Limpeza e normalização de séries temporais brutas do SGS.

Camada pura (CLAUDE.md §8): recebe dado bruto, devolve `DataFrame` tratado. Sem rede,
sem I/O de disco.

Pipeline: parse de data BR -> parse de valor -> índice temporal -> reamostragem diária
-> `ffill`.
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from config.settings import SeriesSpec
from src.utils.br_parsing import BR_DATE_FORMAT, parse_numeric
from src.utils.logger import get_logger

logger = get_logger(__name__)

#: Campos do registro bruto do SGS que interessam. Qualquer outro (ex.: `dataFim`, que
#: só a série 195 traz) é ignorado sem erro — o schema do SGS não é uniforme.
_DATE_FIELD = "data"
_VALUE_FIELD = "valor"

#: Sufixo da coluna booleana que marca observação real (`True`) vs. preenchida por ffill
#: (`False`). Sem ela, o consumidor do Parquet não distingue dado publicado de dado
#: replicado — e somaria o mesmo print mensal trinta vezes.
OBSERVED_SUFFIX = "_is_observed"


def to_dataframe(records: list[dict[str, object]], spec: SeriesSpec) -> pd.DataFrame:
    """Converte registros brutos do SGS em um `DataFrame` tipado e indexado por data.

    Datas são parseadas com formato **explícito** `dd/MM/aaaa`: deixar o pandas inferir é
    o caminho para `03/04/2024` virar 4 de março e corromper a série sem levantar erro.
    Valores passam por `parse_numeric`, que trata o ponto decimal do SGS corretamente.

    Args:
        records: Registros brutos, como devolvidos por `fetchers.bacen_sgs`.
        spec: Metadado da série; `spec.name` vira o nome da coluna de valor.

    Returns:
        `DataFrame` com `DatetimeIndex` nomeado `data` e uma coluna `spec.name` do tipo
        `float64`. Vazio (mas com o schema correto) se `records` estiver vazio.

    Raises:
        ValueError: Se um registro não tiver os campos `data`/`valor`, ou se a data
            estiver fora do formato brasileiro.
    """
    if not records:
        logger.warning("Série %s: sem registros para processar.", spec.name)
        empty_index = pd.DatetimeIndex([], name=_DATE_FIELD)
        return pd.DataFrame({spec.name: pd.Series(dtype="float64")}, index=empty_index)

    frame = pd.DataFrame(records)

    missing = {_DATE_FIELD, _VALUE_FIELD} - set(frame.columns)
    if missing:
        raise ValueError(
            f"Série {spec.name}: registro do SGS sem os campos {sorted(missing)}. "
            f"Campos recebidos: {sorted(frame.columns)}."
        )

    # Formato explícito: nunca inferido. `dayfirst` implícito é fonte de silent bug.
    parsed = pd.to_datetime(frame[_DATE_FIELD], format=BR_DATE_FORMAT, errors="coerce")
    if parsed.isna().any():
        bad = frame.loc[parsed.isna(), _DATE_FIELD].unique()[:5]
        raise ValueError(
            f"Série {spec.name}: datas fora do formato {BR_DATE_FORMAT!r}: {list(bad)}"
        )

    values = frame[_VALUE_FIELD].map(parse_numeric).astype("float64")

    result = pd.DataFrame({spec.name: values.to_numpy()}, index=pd.DatetimeIndex(parsed))
    result.index.name = _DATE_FIELD

    # O SGS pode repetir a mesma data em janelas fatiadas na fronteira; a última vence.
    duplicates = int(result.index.duplicated().sum())
    if duplicates:
        logger.warning("Série %s: %d datas duplicadas removidas.", spec.name, duplicates)
        result = result[~result.index.duplicated(keep="last")]

    result = result.sort_index()

    null_count = int(result[spec.name].isna().sum())
    if null_count:
        logger.warning(
            "Série %s: %d observações sem valor no dado bruto (mantidas como NaN).",
            spec.name,
            null_count,
        )

    return result


def resample_daily(frame: pd.DataFrame, spec: SeriesSpec) -> pd.DataFrame:
    """Reamostra para frequência diária de calendário e preenche gaps com `ffill`.

    **Por que `ffill` e não média/interpolação** (CLAUDE.md §5): um gap na série não é dado
    perdido — é o mercado fechado (fim de semana, feriado). A leitura economicamente
    correta é "o último valor observado continua valendo até o próximo pregão", que é
    exatamente *last observation carried forward*. Preencher com a média inventaria um
    valor que nunca existiu e enviesaria qualquer backtest; `bfill` seria pior ainda,
    trazendo informação do futuro para o passado (look-ahead bias).

    Atenção com séries mensais (IPCA, IGP-M): o `ffill` diário repete o print do mês ao
    longo de todos os dias. Isso é o comportamento desejado para *juntar* com séries
    diárias, mas o resultado **não pode ser somado ou acumulado** — cada dia carrega a
    mesma observação mensal, não uma fatia dela.

    O primeiro dia do intervalo nunca é preenchido para trás: se a série só começa depois
    de `start`, as datas anteriores permanecem `NaN` — inventar valor ali seria fabricar
    histórico.

    Para que o consumidor do dado nunca precise adivinhar o que é observação e o que é
    preenchimento, a saída ganha uma coluna booleana `<serie>_is_observed`: `True` quando
    a fonte publicou aquele valor naquela data, `False` quando a linha é fruto do `ffill`.
    Sem essa marca, quem lê o Parquet direto não tem como distinguir os dois — e uma soma
    ingênua sobre uma série mensal reamostrada contaria o mesmo print trinta vezes.

    Args:
        frame: `DataFrame` indexado por data, saído de `to_dataframe`.
        spec: Metadado da série, usado nos logs.

    Returns:
        `DataFrame` com índice diário contínuo (`freq="D"`), gaps preenchidos por `ffill` e
        a coluna `<serie>_is_observed` marcando as observações reais. Devolvido inalterado
        se `frame` estiver vazio.
    """
    if frame.empty:
        return frame

    if spec.frequency != "D":
        logger.info(
            "Série %s tem frequência nativa %s: o ffill diário replicará cada observação "
            "ao longo do período. Não acumule o resultado — filtre por %s%s.",
            spec.name,
            spec.frequency,
            spec.name,
            OBSERVED_SUFFIX,
        )

    before = len(frame)

    # Datas realmente publicadas pela fonte, capturadas ANTES do ffill: é o que distingue
    # observação de preenchimento.
    observed_dates = frame.index[frame[spec.name].notna()]

    daily = frame.resample("D").last()
    gaps = int(daily[spec.name].isna().sum())

    daily = daily.ffill()
    daily[f"{spec.name}{OBSERVED_SUFFIX}"] = daily.index.isin(observed_dates)

    logger.info(
        "Série %s: %d observações -> %d dias corridos; %d gaps preenchidos com ffill "
        "(último valor observado; nunca média). Coluna %s%s marca o que é observação real.",
        spec.name,
        before,
        len(daily),
        gaps,
        spec.name,
        OBSERVED_SUFFIX,
    )
    return daily


def process_series(
    records: list[dict[str, object]],
    spec: SeriesSpec,
    daily: bool = True,
) -> pd.DataFrame:
    """Roda o pipeline completo de processamento de uma série.

    Args:
        records: Registros brutos do SGS.
        spec: Metadado da série.
        daily: Se `True`, reamostra para dia corrido e aplica `ffill`. Se `False`, mantém
            a frequência nativa da fonte (útil para IPCA/IGP-M em análise mensal).

    Returns:
        `DataFrame` tratado, indexado por data.
    """
    frame = to_dataframe(records, spec)
    if daily:
        frame = resample_daily(frame, spec)
    return frame


def merge_series(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Junta várias séries num painel único, alinhado pelo índice de datas.

    O `join` é externo: nenhuma data é descartada por faltar numa das séries. Os buracos
    resultantes ficam como `NaN` — preenchê-los aqui misturaria séries de frequências
    diferentes e mascararia o fato de que a observação não existe.

    Args:
        frames: Séries já processadas, cada uma com sua coluna de valor.

    Returns:
        `DataFrame` com uma coluna por série. Vazio se `frames` estiver vazio.
    """
    non_empty = [f for f in frames if not f.empty]
    if not non_empty:
        return pd.DataFrame()

    panel = pd.concat(non_empty, axis=1, join="outer").sort_index()
    panel.index.name = _DATE_FIELD
    logger.info(
        "Painel montado: %d colunas x %d datas (%s a %s).",
        panel.shape[1],
        panel.shape[0],
        _fmt_index(panel.index.min()),
        _fmt_index(panel.index.max()),
    )
    return panel


def _fmt_index(value: pd.Timestamp) -> date:
    """Formata um timestamp do índice para log.

    Args:
        value: Timestamp do índice.

    Returns:
        A data correspondente.
    """
    return value.date()
