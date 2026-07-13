"""Tratamento dos informes diários de fundos da CVM.

Camada pura (CLAUDE.md §8): recebe bruto, devolve `DataFrame` tratado. Sem rede, sem disco.

O trabalho real aqui é desambiguar o dado, não convertê-lo. Duas armadilhas, ambas
observadas no arquivo de produção:

**Duplicata de migração.** Durante a transição para a Resolução 175, o mesmo fundo-dia
aparece duas vezes: uma sob o tipo legado `FI`, outra sob `CLASSES - FIF`, com valores
idênticos. É a mesma observação contada duas vezes. Deduplicar é obrigatório — e, se os
valores divergirem, isso é conflito de fonte e precisa ser gritado, não escondido.

**Subclasses.** Depois da Res. 175, um CNPJ pode ter várias subclasses no mesmo dia, cada
uma com **cota própria** (foram observadas 61,647 e 61,762 no mesmo fundo, no mesmo dia).
Nesse caso **não existe "a cota do fundo"**: escolher uma linha ao acaso devolve um número
plausível e errado, e somar patrimônio com cota de uma subclasse é pior ainda. O módulo se
recusa a adivinhar e exige que a subclasse seja informada.
"""

from __future__ import annotations

import pandas as pd

from quant_br.utils.br_parsing import format_cnpj, normalize_cnpj, parse_numeric
from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

#: Data de competência no informe da CVM: ISO, não `dd/MM/aaaa`. Explícito, nunca inferido.
CVM_DATE_FORMAT = "%Y-%m-%d"

#: Colunas de saída, com nomes legíveis.
COLUMNS = {
    "VL_QUOTA": "cota",
    "VL_PATRIM_LIQ": "patrimonio_liquido",
    "VL_TOTAL": "carteira_total",
    "CAPTC_DIA": "captacao",
    "RESG_DIA": "resgate",
    "NR_COTST": "cotistas",
}


class AmbiguousSubclassError(ValueError):
    """O CNPJ tem várias subclasses e nenhuma foi escolhida — não há "a cota do fundo"."""


class ConflictingRecordsError(ValueError):
    """A fonte trouxe valores divergentes para a mesma chave. Não dá para escolher um."""


def to_dataframe(
    records: list[dict[str, str]],
    cnpj: str,
    subclasse: str | None = None,
) -> pd.DataFrame:
    """Converte os registros brutos de um fundo em série temporal tratada.

    Datas são parseadas com formato **explícito** ISO (`%Y-%m-%d`), que é o que a CVM
    publica — e não `dd/MM/aaaa`, apesar de ser fonte brasileira. Valores passam por
    `parse_numeric`, que lê corretamente o ponto decimal deste arquivo.

    Args:
        records: Registros brutos, como devolvidos por `fetchers.cvm_fundos`.
        cnpj: CNPJ do fundo, em qualquer formatação.
        subclasse: `ID_SUBCLASSE` a isolar. Obrigatório se o fundo tiver mais de uma.

    Returns:
        `DataFrame` indexado por data (`DatetimeIndex` nomeado `data`), com as colunas
        `cota`, `patrimonio_liquido`, `carteira_total`, `captacao`, `resgate` e `cotistas`.
        Vazio (com o schema correto) se não houver registros.

    Raises:
        AmbiguousSubclassError: O fundo tem várias subclasses e nenhuma foi escolhida.
        ConflictingRecordsError: A fonte trouxe valores divergentes para a mesma data.
        ValueError: CNPJ inválido, ou datas fora do formato ISO.
    """
    target = normalize_cnpj(cnpj)
    masked = format_cnpj(target)

    if not records:
        logger.warning("Fundo %s: sem registros para processar.", masked)
        return _empty_frame()

    frame = pd.DataFrame(records)
    frame = frame[
        frame["CNPJ_FUNDO_CLASSE"].map(lambda v: "".join(c for c in str(v) if c.isdigit()))
        == target
    ]
    if frame.empty:
        logger.warning("Fundo %s: nenhum registro após filtrar pelo CNPJ.", masked)
        return _empty_frame()

    frame = _select_subclass(frame, masked, subclasse)
    frame = _deduplicate(frame, masked)

    parsed = pd.to_datetime(frame["DT_COMPTC"], format=CVM_DATE_FORMAT, errors="coerce")
    if parsed.isna().any():
        bad = frame.loc[parsed.isna(), "DT_COMPTC"].unique()[:5]
        raise ValueError(f"Fundo {masked}: datas fora do formato ISO: {list(bad)}")

    result = pd.DataFrame(
        {name: frame[source].map(parse_numeric).to_numpy() for source, name in COLUMNS.items()},
        index=pd.DatetimeIndex(parsed),
    )
    result.index.name = "data"
    result = result.sort_index()

    logger.info(
        "Fundo %s: %d observações tratadas (%s a %s).",
        masked,
        len(result),
        result.index.min().date(),
        result.index.max().date(),
    )
    return result


def _empty_frame() -> pd.DataFrame:
    """Constrói um `DataFrame` vazio com o schema de saída correto.

    Returns:
        `DataFrame` sem linhas, com as colunas esperadas.
    """
    return pd.DataFrame(
        {name: pd.Series(dtype="float64") for name in COLUMNS.values()},
        index=pd.DatetimeIndex([], name="data"),
    )


def _select_subclass(frame: pd.DataFrame, masked: str, subclasse: str | None) -> pd.DataFrame:
    """Isola a subclasse pedida, ou exige que uma seja escolhida se houver ambiguidade.

    Args:
        frame: Registros já filtrados pelo CNPJ.
        masked: CNPJ formatado, para mensagens.
        subclasse: `ID_SUBCLASSE` desejada, ou `None`.

    Returns:
        Registros da subclasse pedida, ou o quadro inteiro se o fundo não tiver subclasses.

    Raises:
        AmbiguousSubclassError: Há mais de uma subclasse e nenhuma foi escolhida, ou a
            subclasse pedida não existe.
    """
    found = {s for s in frame["ID_SUBCLASSE"].unique() if str(s).strip()}

    if subclasse:
        if subclasse not in found:
            raise AmbiguousSubclassError(
                f"Fundo {masked}: subclasse {subclasse!r} não encontrada. "
                f"Disponíveis: {sorted(found) or 'nenhuma'}."
            )
        return frame[frame["ID_SUBCLASSE"] == subclasse]

    if len(found) > 1:
        # Cada subclasse tem cota própria: não existe "a cota do fundo". Escolher uma ao
        # acaso devolveria um número plausível e errado.
        raise AmbiguousSubclassError(
            f"Fundo {masked} tem {len(found)} subclasses, cada uma com cota própria: "
            f"{sorted(found)}. Informe qual usar com --subclasse."
        )

    return frame


def _deduplicate(frame: pd.DataFrame, masked: str) -> pd.DataFrame:
    """Remove a duplicata de migração, conferindo que os valores realmente batem.

    Na transição para a Res. 175, o mesmo fundo-dia aparece sob o tipo legado `FI` e sob
    `CLASSES - FIF`. Se os valores forem iguais, é a mesma observação e uma cópia basta. Se
    forem diferentes, a fonte se contradiz — e isso não pode ser resolvido em silêncio.

    Args:
        frame: Registros de um único fundo/subclasse.
        masked: CNPJ formatado, para mensagens.

    Returns:
        Registros sem duplicata, um por data.

    Raises:
        ConflictingRecordsError: Duas linhas da mesma data trazem valores diferentes.
    """
    value_cols = list(COLUMNS)
    deduped = frame.drop_duplicates(subset=["DT_COMPTC", *value_cols])

    conflicts = deduped[deduped.duplicated(subset=["DT_COMPTC"], keep=False)]
    if not conflicts.empty:
        dates = sorted(conflicts["DT_COMPTC"].unique())[:3]
        raise ConflictingRecordsError(
            f"Fundo {masked}: a CVM publicou valores divergentes para a(s) mesma(s) "
            f"data(s) {dates}. Não é duplicata de migração — é conflito na fonte."
        )

    removed = len(frame) - len(deduped)
    if removed:
        logger.info(
            "Fundo %s: %d linha(s) duplicada(s) da migração Res. 175 removida(s) "
            "(mesmo dia sob 'FI' e 'CLASSES - FIF', valores idênticos).",
            masked,
            removed,
        )
    return deduped


def daily_returns(frame: pd.DataFrame) -> pd.Series:
    """Calcula o retorno diário do fundo a partir da variação da cota.

    A cota já é líquida de taxas, então sua variação é o retorno do cotista. O primeiro dia
    não tem retorno (não há cota anterior) e sai como `NaN` — jamais como zero, que seria
    afirmar que o fundo não rendeu naquele dia.

    Args:
        frame: Série do fundo, saída de `to_dataframe`.

    Returns:
        Retorno diário em %, indexado por data.
    """
    return frame["cota"].pct_change() * 100.0


def accumulated_return(frame: pd.DataFrame) -> float:
    """Calcula o retorno acumulado do fundo no período, em porcentagem.

    Usa a razão entre a cota final e a inicial — que é exatamente a composição dos retornos
    diários, sem acumular erro de arredondamento.

    Args:
        frame: Série do fundo, saída de `to_dataframe`.

    Returns:
        Retorno acumulado em %. `0.0` se a série for vazia ou tiver um único ponto.
    """
    quotas = frame["cota"].dropna()
    if len(quotas) < 2:  # noqa: PLR2004 — precisa de duas cotas para haver variação
        return 0.0

    return float((quotas.iloc[-1] / quotas.iloc[0] - 1.0) * 100.0)
