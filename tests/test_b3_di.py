"""Testes da coleta e da montagem da curva de DI futuro da B3.

Nenhum teste bate na rede. Os CSVs são montados em memória, com valores **copiados do
arquivo real** do pregão de 10/07/2026 — inclusive o PU, que é o que permite auditar.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
import responses

from quant_br.fetchers.b3_futuros import (
    B3NoSessionError,
    build_session,
    fetch_trading_day,
)
from quant_br.processors.b3_di import (
    InconsistentCurveError,
    business_days_to,
    maturity_of,
    parse_curve,
    price_from_rate,
)

URL_REQUESTNAME = "https://arquivos.b3.com.br/api/download/requestname"
URL_DOWNLOAD = "https://arquivos.b3.com.br/api/download/"

REF = date(2026, 7, 10)

CABECALHO = (
    "Status do Arquivo: Final\n"
    "RptDt;TckrSymb;ISIN;SgmtNm;MinPric;MaxPric;TradAvrgPric;LastPric;OscnPctg;"
    "AdjstdQt;AdjstdQtTax;RefPric;TradQty;FinInstrmQty;NtlFinVol\n"
)

# Linhas idênticas às do arquivo real: decimal com VÍRGULA, PU e taxa de ajuste.
CSV_REAL = CABECALHO + (
    "2026-07-10;DI1F27;BRBMEFD1I4Z0;FINANCIAL;13,895;13,955;13,916;13,9;-0,7;"
    "93988,14;13,906;;16718;770238;72389929669,28\n"
    "2026-07-10;DI1F28;BRBMEFD1I4Y3;FINANCIAL;13,81;14,02;13,85;13,83;-1,49;"
    "82608,73;13,857;;39992;788785;65165861113,84\n"
    "2026-07-10;PETR4;BRPETRACNPR6;CASH;30,1;30,5;30,3;30,4;0,5;;;;100;1000;30300\n"
)


# --- regras de domínio -----------------------------------------------------


def test_o_codigo_do_contrato_carrega_o_vencimento():
    # F = janeiro. DI1F27 vence em janeiro de 2027.
    assert maturity_of("DI1F27", REF) == date(2027, 1, 4)


def test_vencimento_e_o_primeiro_dia_util_do_mes_nao_o_dia_primeiro():
    # 01/01/2027 é feriado e 02-03/01 é fim de semana: o vencimento é 04/01.
    assert maturity_of("DI1F27", REF) == date(2027, 1, 4)
    # 01/08/2026 é sábado: o vencimento de agosto é segunda, 03/08.
    assert maturity_of("DI1Q26", REF) == date(2026, 8, 3)


@pytest.mark.parametrize(
    ("codigo", "mes"),
    [("DI1F27", 1), ("DI1G27", 2), ("DI1H27", 3), ("DI1J27", 4), ("DI1Z27", 12)],
)
def test_convencao_de_letras_dos_meses(codigo, mes):
    assert maturity_of(codigo, REF).month == mes


def test_codigo_irreconhecivel_falha():
    with pytest.raises(ValueError, match="irreconhecível"):
        maturity_of("PETR4", REF)


def test_contagem_de_dias_uteis_inclui_a_referencia_e_exclui_o_vencimento():
    # A convenção do DI. Errar por um dia produz PU visivelmente errado — foi assim que
    # ela foi descoberta: contar 119 em vez de 120 dava um PU R$48 acima do da B3.
    assert business_days_to(REF, date(2027, 1, 4)) == 120


def test_du_zero_no_vencimento():
    assert business_days_to(REF, REF) == 0


def test_vencimento_no_passado_falha():
    with pytest.raises(ValueError, match="anterior"):
        business_days_to(REF, date(2026, 1, 2))


def test_pu_reconstroi_o_valor_publicado_pela_b3():
    # Dado real: DI1F27 em 10/07/2026, taxa 13,906%, 120 dias úteis -> PU 93.988,14.
    assert price_from_rate(13.906, 120) == pytest.approx(93988.14, abs=0.01)


def test_pu_no_vencimento_e_o_valor_de_face():
    assert price_from_rate(13.906, 0) == pytest.approx(100_000.0)


# --- montagem da curva -----------------------------------------------------


def test_parse_curve_extrai_so_o_di_e_audita_o_pu():
    curva = parse_curve(CSV_REAL, REF)

    assert list(curva["contrato"]) == ["DI1F27", "DI1F28"]  # PETR4 ficou de fora
    assert curva.index[0] == pd.Timestamp("2027-01-04")
    assert curva["taxa"].iloc[0] == pytest.approx(13.906)  # decimal com vírgula
    assert curva["du"].iloc[0] == 120

    # A auditoria passou: o PU teórico bate com o publicado.
    erro = (curva["pu_teorico"] - curva["pu"]).abs().max()
    assert erro < 0.05


def test_curva_sai_ordenada_do_curto_ao_longo():
    curva = parse_curve(CSV_REAL, REF)

    assert list(curva.index) == sorted(curva.index)


def test_linha_de_status_nao_e_confundida_com_cabecalho():
    # Ler o CSV sem pular "Status do Arquivo: Final" desalinharia o arquivo inteiro.
    curva = parse_curve(CSV_REAL, REF)

    assert len(curva) == 2  # se a linha de status virasse cabeçalho, isto quebraria


def test_fonte_inconsistente_e_denunciada():
    # PU incompatível com a taxa: ou a fonte se contradiz, ou nosso calendário/convenção
    # está errado. Nos dois casos, calar seria pior.
    adulterado = CABECALHO + ("2026-07-10;DI1F27;X;FINANCIAL;1;1;1;1;0;50000,00;13,906;;1;1;1\n")

    with pytest.raises(InconsistentCurveError, match="não bate"):
        parse_curve(adulterado, REF)


def test_auditoria_pode_ser_desligada():
    adulterado = CABECALHO + ("2026-07-10;DI1F27;X;FINANCIAL;1;1;1;1;0;50000,00;13,906;;1;1;1\n")

    curva = parse_curve(adulterado, REF, audit=False)

    assert len(curva) == 1


def test_contrato_sem_ajuste_e_descartado_nao_zerado():
    # Contrato listado mas sem preço de ajuste no dia. Vira ausência, nunca zero.
    sem_ajuste = CABECALHO + "2026-07-10;DI1F27;X;FINANCIAL;1;1;1;1;0;;;;0;0;0\n"

    curva = parse_curve(sem_ajuste, REF)

    assert curva.empty


def test_arquivo_sem_di_devolve_curva_vazia_com_schema():
    so_acoes = CABECALHO + "2026-07-10;PETR4;X;CASH;30,1;30,5;30,3;30,4;0,5;;;;1;1;1\n"

    curva = parse_curve(so_acoes, REF)

    assert curva.empty
    assert "taxa" in curva.columns


def test_arquivo_sem_as_colunas_esperadas():
    with pytest.raises(ValueError, match="sem as colunas"):
        parse_curve("Status do Arquivo: Final\nA;B;C\n1;2;3\n", REF)


# --- fetcher ---------------------------------------------------------------


@responses.activate
def test_download_em_duas_etapas():
    responses.add(
        responses.GET,
        URL_REQUESTNAME,
        json={"redirectUrl": "~/download?token=ABC123"},
        status=200,
    )
    responses.add(responses.GET, URL_DOWNLOAD, body=CSV_REAL, status=200)

    with build_session() as session:
        conteudo = fetch_trading_day(REF, session)

    assert conteudo.startswith("Status do Arquivo")
    assert len(responses.calls) == 2  # token, depois download
    assert "token=ABC123" in responses.calls[1].request.url


@responses.activate
def test_dia_sem_pregao_devolve_400_e_nao_retenta():
    # Fim de semana, feriado ou data fora do histórico. Determinístico.
    responses.add(responses.GET, URL_REQUESTNAME, json={"title": "Bad Request"}, status=400)

    with build_session() as session, pytest.raises(B3NoSessionError, match="sem pregão"):
        fetch_trading_day(date(2026, 7, 11), session)

    assert len(responses.calls) == 1


@responses.activate
def test_html_da_spa_com_status_200_e_recusado():
    # A B3 devolve o HTML da SPA com 200 se a URL estiver ligeiramente errada.
    responses.add(
        responses.GET, URL_REQUESTNAME, json={"redirectUrl": "~/download?token=X"}, status=200
    )
    responses.add(responses.GET, URL_DOWNLOAD, body="<!DOCTYPE html><html>...", status=200)

    with build_session() as session, pytest.raises(B3NoSessionError, match="não é o CSV"):
        fetch_trading_day(REF, session)


@responses.activate
def test_5xx_e_retentado():
    responses.add(responses.GET, URL_REQUESTNAME, status=503)
    responses.add(
        responses.GET, URL_REQUESTNAME, json={"redirectUrl": "~/download?token=X"}, status=200
    )
    responses.add(responses.GET, URL_DOWNLOAD, body=CSV_REAL, status=200)

    with build_session() as session:
        assert fetch_trading_day(REF, session).startswith("Status")
