"""Testes do processamento de séries: parse BR, ffill e montagem de painel."""

from __future__ import annotations

import pandas as pd
import pytest

from quant_br.config.settings import SeriesSpec
from quant_br.processors.timeseries import (
    merge_series,
    process_series,
    resample_business_daily,
    resample_daily,
    to_dataframe,
)

SELIC = SeriesSpec(11, "selic_diaria", "% a.d.", "D", "Taxa Selic efetiva diária")
IPCA = SeriesSpec(433, "ipca_mensal", "% a.m.", "M", "IPCA — variação mensal")


def test_valor_do_sgs_com_ponto_decimal_nao_e_lido_como_milhar():
    # Regressão do bug mais perigoso do projeto: "0.055131" NÃO pode virar 55131.0.
    records = [{"data": "01/07/2025", "valor": "0.055131"}]

    frame = to_dataframe(records, SELIC)

    assert frame["selic_diaria"].iloc[0] == pytest.approx(0.055131)


def test_data_br_e_parseada_com_dia_primeiro():
    records = [{"data": "03/04/2025", "valor": "1.0"}]

    frame = to_dataframe(records, SELIC)

    # 3 de abril, não 4 de março.
    assert frame.index[0] == pd.Timestamp("2025-04-03")


def test_campos_extras_do_schema_sao_ignorados():
    # A série 195 (poupança) traz um `dataFim` que as outras não têm.
    records = [{"data": "01/01/2025", "dataFim": "01/02/2025", "valor": "0.6698"}]

    frame = to_dataframe(records, SELIC)

    assert list(frame.columns) == ["selic_diaria"]
    assert frame["selic_diaria"].iloc[0] == pytest.approx(0.6698)


def test_ffill_preenche_fim_de_semana_com_ultimo_valor_nunca_media():
    # Sexta 04/07 e segunda 07/07: o fim de semana não tem pregão.
    records = [
        {"data": "04/07/2025", "valor": "0.055131"},
        {"data": "07/07/2025", "valor": "0.060000"},
    ]

    daily = resample_daily(to_dataframe(records, SELIC), SELIC)

    assert len(daily) == 4  # 04, 05, 06, 07
    # Sábado e domingo repetem o valor de sexta — não a média entre sexta e segunda.
    assert daily.loc["2025-07-05", "selic_diaria"] == pytest.approx(0.055131)
    assert daily.loc["2025-07-06", "selic_diaria"] == pytest.approx(0.055131)
    assert daily.loc["2025-07-07", "selic_diaria"] == pytest.approx(0.060000)

    media = (0.055131 + 0.060000) / 2
    assert daily.loc["2025-07-05", "selic_diaria"] != pytest.approx(media)


def test_is_observed_distingue_observacao_real_de_preenchimento():
    records = [
        {"data": "04/07/2025", "valor": "0.055131"},  # sexta: observação real
        {"data": "07/07/2025", "valor": "0.060000"},  # segunda: observação real
    ]

    daily = resample_daily(to_dataframe(records, SELIC), SELIC)
    flag = "selic_diaria_is_observed"

    assert daily[flag].dtype == "bool"
    assert daily.loc["2025-07-04", flag]  # sexta: publicado
    assert not daily.loc["2025-07-05", flag]  # sábado: ffill
    assert not daily.loc["2025-07-06", flag]  # domingo: ffill
    assert daily.loc["2025-07-07", flag]  # segunda: publicado

    # O caso de uso que a coluna existe para proteger: somar só o que foi publicado.
    observados = daily.loc[daily[flag], "selic_diaria"]
    assert len(observados) == 2


def test_is_observed_permite_recuperar_a_serie_mensal_original():
    # IPCA reamostrado para diário: somar a coluna crua contaria o mesmo print 30x.
    records = [
        {"data": "01/01/2025", "valor": "0.16"},
        {"data": "01/02/2025", "valor": "1.31"},
    ]

    daily = resample_daily(to_dataframe(records, IPCA), IPCA)
    flag = "ipca_mensal_is_observed"

    assert daily[flag].sum() == 2  # só dois prints reais em 32 dias corridos

    # Filtrando pela flag, recupera-se o IPCA verdadeiro do período: 0,16 + 1,31.
    assert daily.loc[daily[flag], "ipca_mensal"].sum() == pytest.approx(1.47)

    # Sem a flag, a soma ingênua conta o print de janeiro 31 vezes e devolve 6,27 —
    # mais de 4x o valor real. É exatamente disso que a coluna protege.
    assert daily["ipca_mensal"].sum() == pytest.approx(6.27)


def test_calendario_util_nao_cria_linha_de_fim_de_semana():
    records = [
        {"data": "04/07/2025", "valor": "0.055131"},  # sexta
        {"data": "07/07/2025", "valor": "0.060000"},  # segunda
    ]

    util = resample_business_daily(to_dataframe(records, SELIC), SELIC)

    # Sábado e domingo simplesmente não existem: não houve pregão neles.
    assert [str(d.date()) for d in util.index] == ["2025-07-04", "2025-07-07"]
    assert util["selic_diaria_is_observed"].all()


def test_calendario_util_remove_feriado_movel():
    # 17/04/2025 (qui) a 22/04/2025 (ter): no meio há Sexta-feira Santa (18/04), fim de
    # semana e Tiradentes (21/04). Sobram apenas quinta e terça.
    records = [
        {"data": "17/04/2025", "valor": "1.0"},
        {"data": "22/04/2025", "valor": "2.0"},
    ]

    util = resample_business_daily(to_dataframe(records, SELIC), SELIC)

    assert [str(d.date()) for d in util.index] == ["2025-04-17", "2025-04-22"]

    # No calendário corrido, os mesmos dados produzem 6 linhas — 4 delas replicadas.
    corrido = resample_daily(to_dataframe(records, SELIC), SELIC)
    assert len(corrido) == 6
    assert int(corrido["selic_diaria_is_observed"].sum()) == 2


def test_calendario_util_ffill_em_dia_util_sem_publicacao():
    # A fonte pulou quarta 09/07/2025 (dia útil): o ffill carrega o valor de terça.
    records = [
        {"data": "08/07/2025", "valor": "0.055131"},
        {"data": "10/07/2025", "valor": "0.060000"},
    ]

    util = resample_business_daily(to_dataframe(records, SELIC), SELIC)
    flag = "selic_diaria_is_observed"

    assert len(util) == 3  # 08, 09, 10
    assert util.loc["2025-07-09", "selic_diaria"] == pytest.approx(0.055131)
    assert not util.loc["2025-07-09", flag]  # preenchido, não observado


def test_process_series_usa_dia_util_por_padrao():
    records = [
        {"data": "04/07/2025", "valor": "1.0"},
        {"data": "07/07/2025", "valor": "2.0"},
    ]

    frame = process_series(records, SELIC)

    assert len(frame) == 2  # sem fim de semana


def test_calendario_invalido():
    with pytest.raises(ValueError, match="Calendário inválido"):
        process_series([{"data": "04/07/2025", "valor": "1.0"}], SELIC, calendar="semanal")


def test_freq_nativa_nao_cria_coluna_is_observed():
    # Sem reamostragem não há preenchimento: toda linha é observação, a flag seria ruído.
    records = [{"data": "01/01/2025", "valor": "0.16"}]

    frame = process_series(records, IPCA, calendar="nativo")

    assert list(frame.columns) == ["ipca_mensal"]


def test_ffill_nunca_preenche_para_tras_look_ahead():
    records = [
        {"data": "03/07/2025", "valor": "1.0"},
        {"data": "05/07/2025", "valor": "2.0"},
    ]

    daily = resample_daily(to_dataframe(records, SELIC), SELIC)

    # 04/07 carrega o valor de 03/07 (passado), jamais o de 05/07 (futuro).
    assert daily.loc["2025-07-04", "selic_diaria"] == pytest.approx(1.0)


def test_serie_vazia_produz_dataframe_com_schema_correto():
    frame = to_dataframe([], SELIC)

    assert frame.empty
    assert list(frame.columns) == ["selic_diaria"]
    assert frame["selic_diaria"].dtype == "float64"


def test_freq_nativa_nao_reamostra():
    records = [
        {"data": "01/01/2025", "valor": "0.16"},
        {"data": "01/02/2025", "valor": "1.31"},
    ]

    frame = process_series(records, IPCA, calendar="nativo")

    assert len(frame) == 2  # segue mensal


def test_datas_duplicadas_na_fronteira_de_janelas_sao_removidas():
    records = [
        {"data": "01/07/2025", "valor": "1.0"},
        {"data": "01/07/2025", "valor": "1.0"},
    ]

    frame = to_dataframe(records, SELIC)

    assert len(frame) == 1


def test_data_invalida_falha_alto_e_claro():
    with pytest.raises(ValueError, match="fora do formato"):
        to_dataframe([{"data": "2025-07-01", "valor": "1.0"}], SELIC)


def test_merge_series_join_externo_preserva_todas_as_datas():
    a = to_dataframe([{"data": "01/07/2025", "valor": "1.0"}], SELIC)
    b = to_dataframe([{"data": "02/07/2025", "valor": "2.0"}], IPCA)

    panel = merge_series([a, b])

    assert list(panel.columns) == ["selic_diaria", "ipca_mensal"]
    assert len(panel) == 2
    # Buraco fica como NaN: não se inventa observação que não existe.
    assert pd.isna(panel.loc["2025-07-02", "selic_diaria"])
