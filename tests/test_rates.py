"""Testes da capitalização de taxas diárias em base 252."""

from __future__ import annotations

import pandas as pd
import pytest

from quant_br.config.settings import SeriesSpec
from quant_br.processors.rates import (
    FACTOR_SUFFIX,
    INDEX_SUFFIX,
    NonBusinessDayError,
    accumulate,
    accumulated_return,
    annualized_252,
)
from quant_br.processors.timeseries import process_series, to_dataframe

CDI = SeriesSpec(12, "cdi_diario", "% a.d.", "D", "Taxa CDI efetiva diária")


def _records(pairs: list[tuple[str, str]]) -> list[dict[str, object]]:
    return [{"data": d, "valor": v} for d, v in pairs]


def test_taxa_diaria_compoe_nao_soma():
    # 1% ao dia por 2 dias úteis não é 2%: é 1,01 * 1,01 - 1 = 2,01%.
    frame = process_series(
        _records([("08/07/2025", "1.0"), ("09/07/2025", "1.0")]), CDI, calendar="util"
    )

    assert accumulated_return(frame, CDI) == pytest.approx(2.01)


def test_accumulate_cria_fator_e_indice_base_100():
    frame = process_series(
        _records([("08/07/2025", "1.0"), ("09/07/2025", "1.0")]), CDI, calendar="util"
    )

    result = accumulate(frame, CDI)

    assert result[f"cdi_diario{FACTOR_SUFFIX}"].iloc[-1] == pytest.approx(1.0201)
    assert result[f"cdi_diario{INDEX_SUFFIX}"].iloc[0] == pytest.approx(101.0)
    assert result[f"cdi_diario{INDEX_SUFFIX}"].iloc[-1] == pytest.approx(102.01)


def test_anualizacao_usa_base_252_e_nao_365():
    # Anualizar em 252 (dias úteis) e em 365 (dias corridos) dá números muito diferentes.
    frame = process_series(
        _records([("08/07/2025", "0.05"), ("09/07/2025", "0.05")]), CDI, calendar="util"
    )

    esperado_252 = ((1.0005**2) ** (252 / 2) - 1) * 100
    esperado_365 = ((1.0005**2) ** (365 / 2) - 1) * 100

    assert annualized_252(frame, CDI) == pytest.approx(esperado_252)
    assert annualized_252(frame, CDI) != pytest.approx(esperado_365)
    # A diferença entre as duas convenções é enorme — não é detalhe de arredondamento.
    assert abs(esperado_252 - esperado_365) > 5


def test_capitalizar_sobre_calendario_corrido_e_recusado():
    # Fim de semana carrega taxa replicada por ffill. Compor sobre ela inventa retorno.
    frame = process_series(
        _records([("04/07/2025", "1.0"), ("07/07/2025", "1.0")]), CDI, calendar="corrido"
    )

    assert len(frame) == 4  # sex, sáb, dom, seg

    with pytest.raises(NonBusinessDayError, match="não são dia útil"):
        accumulated_return(frame, CDI)


def test_o_erro_que_a_guarda_evita_e_material():
    # Mesmo dado, dois calendários: o corrido compõe 4 fatores em vez de 2.
    records = _records([("04/07/2025", "1.0"), ("07/07/2025", "1.0")])

    util = process_series(records, CDI, calendar="util")
    corrido = process_series(records, CDI, calendar="corrido")

    correto = accumulated_return(util, CDI)
    inflado = (1 + corrido["cdi_diario"] / 100).prod() - 1  # o que um script ingênuo faria

    assert correto == pytest.approx(2.01)
    assert inflado * 100 == pytest.approx(4.0604)  # quase o dobro, do nada


def test_feriado_movel_nao_entra_na_capitalizacao():
    # 17/04 (qui) e 22/04/2025 (ter): entre eles, Sexta-feira Santa, fds e Tiradentes.
    frame = process_series(
        _records([("17/04/2025", "1.0"), ("22/04/2025", "1.0")]), CDI, calendar="util"
    )

    assert len(frame) == 2
    assert accumulated_return(frame, CDI) == pytest.approx(2.01)


def test_serie_vazia_nao_quebra():
    vazio = to_dataframe([], CDI)

    assert accumulated_return(vazio, CDI) == 0.0
    assert annualized_252(vazio, CDI) == 0.0
    assert accumulate(vazio, CDI).empty


def test_nan_nao_pode_ser_capitalizado():
    frame = process_series(_records([("08/07/2025", "1.0")]), CDI, calendar="util")
    frame.loc["2025-07-08", "cdi_diario"] = pd.NA

    with pytest.raises(ValueError, match="ausente"):
        accumulate(frame, CDI)
