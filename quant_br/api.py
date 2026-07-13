"""API pública do quant-br-datalake: uma linha para ter o dado tratado em memória.

Esta é a porta de entrada para quem **usa o projeto como biblioteca** — um notebook de
pesquisa, um backtest, outro serviço. Tudo o que está abaixo (rede, retry, cache,
calendário, parsing) é detalhe de implementação e não precisa ser conhecido:

    >>> from quant_br import serie, fundo
    >>> cdi = serie("cdi", "01/01/2024")                    # DataFrame, dias úteis, cacheado
    >>> fii = fundo("00.017.024/0001-53", "01/01/2024")     # cota, PL, cotistas

Toda função aqui devolve `DataFrame` indexado por data, já no calendário de dias úteis da
ANBIMA e com o cache incremental ligado — a segunda chamada não vai à rede.

Estabilidade: este módulo é o **contrato público**. O que está em `quant_br.fetchers`,
`quant_br.processors` etc. pode mudar de forma; o que está aqui, não.
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from quant_br.config.settings import CACHE_DIR, SGS_SERIES, SeriesSpec, resolve_series
from quant_br.fetchers.b3_futuros import fetch_trading_day
from quant_br.fetchers.bacen_sgs import build_session, fetch_series
from quant_br.fetchers.cvm_fundos import build_session as cvm_session
from quant_br.fetchers.cvm_fundos import download_month, extract_records, months_between
from quant_br.processors.b3_di import parse_curve
from quant_br.processors.cvm_fundos import to_dataframe as cvm_to_dataframe
from quant_br.processors.rates import accumulate, accumulated_return, annualized_252
from quant_br.processors.timeseries import CalendarMode, merge_series, process_series
from quant_br.storage.cache import DEFAULT_REFRESH_TAIL_DAYS, RawCache
from quant_br.storage.file_cache import FileCache, is_closed_month
from quant_br.utils.br_parsing import normalize_cnpj, parse_br_date
from quant_br.utils.calendar_br import previous_business_day
from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

__all__ = [
    "catalogo",
    "curva_di",
    "fundo",
    "retorno_acumulado",
    "retorno_anualizado",
    "serie",
]


def curva_di(dia: str | date | None = None, cache: bool = True) -> pd.DataFrame:
    """Devolve a curva de juros DI futuro de um pregão — a curva de referência do Brasil.

    Cada linha é um vencimento negociado, com a taxa de ajuste em % ao ano na base 252 e o
    PU correspondente. O vencimento é deduzido do código do contrato (`DI1F27` -> janeiro de
    2027) e cai sempre no **primeiro dia útil** do mês, pelo calendário da ANBIMA.

    A curva é auditada na montagem: o PU é reconstruído a partir da taxa
    (`100.000 / (1+i)^(du/252)`) e conferido contra o PU publicado pela B3. Divergência
    acima de meio centavo levanta erro — o que também protege contra calendário
    desatualizado ou convenção de contagem errada.

    Args:
        dia: Data do pregão, em `dd/MM/aaaa` ou `date`. O padrão é o último dia útil.
        cache: Se `True` (padrão), reaproveita o arquivo de pregão já baixado. Um pregão
            fechado é imutável, então o cache nunca expira.

    Returns:
        `DataFrame` indexado pelo vencimento, com `contrato`, `du`, `taxa`, `pu` e
        `pu_teorico`, do vencimento mais curto ao mais longo.

    Raises:
        B3NoSessionError: Não houve pregão na data.
        InconsistentCurveError: O PU publicado não reconcilia com a taxa publicada.

    Example:
        >>> curva = curva_di("10/07/2026")
        >>> curva[["contrato", "du", "taxa"]].head(3)
                    contrato   du    taxa
        vencimento
        2026-08-03    DI1Q26   16  14.650
        2026-09-01    DI1U26   36  14.649
        2026-10-01    DI1V26   57  14.638
    """
    reference = _as_date(dia, previous_business_day(date.today() + timedelta(days=1)))

    store = FileCache(CACHE_DIR / "b3") if cache else None
    name = f"b3_pregao_{reference:%Y%m%d}.csv"

    content = store.get(name) if store else None
    if content is None:
        text = fetch_trading_day(reference)
        if store:
            store.put(name, text.encode("latin-1"))
    else:
        text = content.decode("latin-1")

    return parse_curve(text, reference)


def _as_date(value: str | date | None, default: date) -> date:
    """Aceita data em `dd/MM/aaaa`, `datetime.date`, ou `None` para o padrão.

    Args:
        value: Data em formato brasileiro, objeto `date`, ou `None`.
        default: Valor a usar se `value` for `None`.

    Returns:
        A data correspondente.

    Raises:
        ValueError: Se a string não estiver em `dd/MM/aaaa`.
    """
    if value is None:
        return default
    if isinstance(value, date):
        return value
    return parse_br_date(value)


def serie(  # noqa: PLR0913 — API pública: cada arg é uma opção do usuário
    nome: str | list[str],
    inicio: str | date,
    fim: str | date | None = None,
    calendario: CalendarMode = "util",
    acumular: bool = False,
    cache: bool = True,
) -> pd.DataFrame:
    """Devolve uma ou mais séries do BACEN SGS, tratadas e prontas para uso.

    A série vem reamostrada nos **dias úteis da ANBIMA** (feriado móvel incluído), com
    `ffill` nos gaps e a coluna `<serie>_is_observed` marcando o que é observação real e o
    que é preenchimento.

    Args:
        nome: Apelido do catálogo (`"cdi"`), código SGS (`"433"`), ou uma lista deles.
        inicio: Data inicial, em `dd/MM/aaaa` ou `date`.
        fim: Data final. O padrão é hoje.
        calendario: `"util"` (padrão), `"corrido"` ou `"nativo"`. Ver `processors.timeseries`.
        acumular: Se `True`, acrescenta fator acumulado e índice base 100 às séries que são
            taxa diária (Selic, CDI). Exige `calendario="util"`.
        cache: Se `True` (padrão), reaproveita o que já foi baixado e busca só o delta.

    Returns:
        `DataFrame` indexado por data, uma coluna por série (mais as colunas derivadas).

    Raises:
        ValueError: Série desconhecida, ou intervalo inválido.

    Example:
        >>> cdi = serie("cdi", "01/01/2025", "30/06/2025", acumular=True)
        >>> cdi["cdi_diario_indice_100"].iloc[-1]   # quanto rendeu R$100
        106.41940692332139
    """
    nomes = [nome] if isinstance(nome, str) else nome
    specs = [resolve_series(n) for n in nomes]

    start = _as_date(inicio, date.today())
    end = _as_date(fim, date.today())
    if start > end:
        raise ValueError(f"Intervalo inválido: início {start} é posterior ao fim {end}.")

    frames: list[pd.DataFrame] = []
    store = RawCache(CACHE_DIR) if cache else None

    with build_session() as session:
        for spec in specs:
            records = _sgs_records(spec, start, end, store, session)
            frame = process_series(records, spec, calendar=calendario)
            if acumular and not frame.empty:
                frame = accumulate(frame, spec)
            frames.append(frame)

    return merge_series(frames)


def _sgs_records(
    spec: SeriesSpec,
    start: date,
    end: date,
    store: RawCache | None,
    session: object,
) -> list[dict[str, object]]:
    """Obtém os registros brutos de uma série, do cache e/ou da rede.

    Args:
        spec: Série a coletar.
        start: Data inicial.
        end: Data final.
        store: Cache incremental, ou `None` para ignorá-lo.
        session: Sessão HTTP a reaproveitar.

    Returns:
        Registros brutos do intervalo.
    """
    if store is None:
        return fetch_series(spec, start, end, session=session)  # type: ignore[arg-type]

    for range_start, range_end in store.missing_ranges(
        spec.code, start, end, DEFAULT_REFRESH_TAIL_DAYS
    ):
        fetched = fetch_series(spec, range_start, range_end, session=session)  # type: ignore[arg-type]
        store.save(spec.code, fetched, range_start, range_end)

    return store.load(spec.code, start, end)


def fundo(
    cnpj: str,
    inicio: str | date,
    fim: str | date | None = None,
    subclasse: str | None = None,
    cache: bool = True,
) -> pd.DataFrame:
    """Devolve a série de um fundo da CVM: cota, patrimônio líquido e cotistas.

    Args:
        cnpj: CNPJ do fundo, com ou sem pontuação.
        inicio: Data inicial, em `dd/MM/aaaa` ou `date`.
        fim: Data final. O padrão é hoje.
        subclasse: `ID_SUBCLASSE` a isolar. **Obrigatório** se o fundo tiver mais de uma:
            cada subclasse tem cota própria, e escolher uma ao acaso daria um número errado.
        cache: Se `True` (padrão), reaproveita os informes mensais já baixados.

    Returns:
        `DataFrame` indexado por data, com `cota`, `patrimonio_liquido`, `carteira_total`,
        `captacao`, `resgate` e `cotistas`.

    Raises:
        AmbiguousSubclassError: O fundo tem várias subclasses e nenhuma foi escolhida.
        ConflictingRecordsError: A CVM publicou valores divergentes para a mesma data.
        ValueError: CNPJ inválido ou intervalo inválido.

    Example:
        >>> fii = fundo("00.017.024/0001-53", "01/05/2025", "30/06/2025")
        >>> fii["cota"].iloc[-1]
        39.193675
    """
    digits = normalize_cnpj(cnpj)
    start = _as_date(inicio, date.today())
    end = _as_date(fim, date.today())
    if start > end:
        raise ValueError(f"Intervalo inválido: início {start} é posterior ao fim {end}.")

    store = FileCache(CACHE_DIR / "cvm") if cache else None
    records: list[dict[str, str]] = []

    with cvm_session() as session:
        for year, month in months_between(start, end):
            name = f"inf_diario_fi_{year}{month:02d}.zip"
            cacheable = store is not None and is_closed_month(year, month)

            content = store.get(name) if cacheable and store else None
            if content is None:
                content = download_month(year, month, session)
                if cacheable and store:
                    store.put(name, content)

            records.extend(extract_records(content, {digits}))

    frame = cvm_to_dataframe(records, cnpj, subclasse=subclasse)
    return frame.loc[str(start) : str(end)]


def retorno_acumulado(frame: pd.DataFrame, coluna: str | None = None) -> float:
    """Calcula o retorno acumulado do período, em porcentagem.

    Funciona tanto para uma série de **taxa diária** (Selic, CDI — composta dia a dia)
    quanto para uma série de **cota** de fundo (razão entre a cota final e a inicial).
    A distinção é feita pela coluna: se for `cota`, usa a razão; senão, capitaliza.

    Args:
        frame: Série vinda de `serie()` ou de `fundo()`.
        coluna: Coluna a usar. O padrão é `cota` se existir; senão, a primeira coluna de
            valor.

    Returns:
        Retorno acumulado em %.

    Raises:
        ValueError: Se a coluna não existir no `DataFrame`.
    """
    target = coluna or ("cota" if "cota" in frame.columns else _first_value_column(frame))

    if target not in frame.columns:
        raise ValueError(f"Coluna {target!r} não existe. Disponíveis: {list(frame.columns)}.")

    if target == "cota":
        quotas = frame["cota"].dropna()
        if len(quotas) < 2:  # noqa: PLR2004 — sem duas cotas não há variação
            return 0.0
        return float((quotas.iloc[-1] / quotas.iloc[0] - 1.0) * 100.0)

    return accumulated_return(frame, _spec_for(target))


def retorno_anualizado(frame: pd.DataFrame, coluna: str | None = None) -> float:
    """Anualiza o retorno do período na base 252 — a convenção brasileira.

    Args:
        frame: Série vinda de `serie()` ou de `fundo()`.
        coluna: Coluna a usar. O padrão segue a mesma regra de `retorno_acumulado`.

    Returns:
        Taxa anualizada em % ao ano.

    Raises:
        ValueError: Se a coluna não existir no `DataFrame`.
    """
    target = coluna or ("cota" if "cota" in frame.columns else _first_value_column(frame))

    if target not in frame.columns:
        raise ValueError(f"Coluna {target!r} não existe. Disponíveis: {list(frame.columns)}.")

    if target == "cota":
        acumulado = retorno_acumulado(frame, "cota") / 100.0
        dias = len(frame["cota"].dropna())
        if dias < 2:  # noqa: PLR2004
            return 0.0
        return float(((1.0 + acumulado) ** (252 / dias) - 1.0) * 100.0)

    return annualized_252(frame, _spec_for(target))


def catalogo() -> pd.DataFrame:
    """Lista as séries do catálogo, com código, unidade e descrição.

    Returns:
        `DataFrame` com uma linha por série conhecida.
    """
    return pd.DataFrame(
        [
            {
                "apelido": alias,
                "codigo_sgs": spec.code,
                "coluna": spec.name,
                "unidade": spec.unit,
                "frequencia": spec.frequency,
                "descricao": spec.description,
            }
            for alias, spec in SGS_SERIES.items()
        ]
    )


def _first_value_column(frame: pd.DataFrame) -> str:
    """Encontra a primeira coluna de valor, ignorando as derivadas e as de rastreio.

    Args:
        frame: Painel tratado.

    Returns:
        Nome da coluna.

    Raises:
        ValueError: Se o painel não tiver nenhuma coluna de valor.
    """
    for column in frame.columns:
        if not str(column).endswith(("_is_observed", "_fator_acum", "_indice_100")):
            return str(column)
    raise ValueError("O DataFrame não tem nenhuma coluna de valor.")


def _spec_for(column: str) -> SeriesSpec:
    """Recupera o `SeriesSpec` de uma coluna do painel, pelo nome.

    Args:
        column: Nome da coluna (ex.: `"cdi_diario"`).

    Returns:
        A especificação da série.

    Raises:
        ValueError: Se a coluna não corresponder a nenhuma série do catálogo.
    """
    for spec in SGS_SERIES.values():
        if spec.name == column:
            return spec
    raise ValueError(
        f"A coluna {column!r} não corresponde a uma série do catálogo. "
        "Informe `coluna=` explicitamente, ou use as funções de `quant_br.processors`."
    )
