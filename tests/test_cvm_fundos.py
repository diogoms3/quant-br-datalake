"""Testes da coleta e do tratamento dos informes diários de fundos da CVM.

Nenhum teste bate na rede (CLAUDE.md §9): os ZIPs são montados em memória, reproduzindo
byte a byte o formato observado no arquivo real da CVM.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date

import pandas as pd
import pytest
import responses

from quant_br.fetchers.cvm_fundos import (
    CVMMonthNotAvailableError,
    download_month,
    extract_records,
    months_between,
)
from quant_br.fetchers.cvm_fundos import build_session as cvm_session
from quant_br.processors.cvm_fundos import (
    AmbiguousSubclassError,
    ConflictingRecordsError,
    accumulated_return,
    daily_returns,
    to_dataframe,
)

URL_202506 = "https://dados.cvm.gov.br/dados/FI/DOC/INF_DIARIO/DADOS/inf_diario_fi_202506.zip"

CNPJ = "00.017.024/0001-53"

# Schema NOVO (pós-Resolução 175): tem ID_SUBCLASSE. Decimal com ponto, data ISO.
CSV_NOVO = (
    "TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;VL_TOTAL;VL_QUOTA;"
    "VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
    "CLASSES - FIF;00.017.024/0001-53;;2025-06-02;1131391.96;38.852959000000;1139420.71;"
    "0.00;0.00;1\n"
    "CLASSES - FIF;00.017.024/0001-53;;2025-06-03;1132016.01;38.871977000000;1139978.44;"
    "0.00;0.00;1\n"
    "CLASSES - FIF;99.999.999/0001-99;;2025-06-02;500.00;10.000000000000;500.00;0.00;0.00;9\n"
)

# Schema LEGADO (pré-Res. 175): sem ID_SUBCLASSE, colunas com outro nome.
CSV_LEGADO = (
    "TP_FUNDO;CNPJ_FUNDO;DT_COMPTC;VL_TOTAL;VL_QUOTA;VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
    "FI;00.017.024/0001-53;2023-01-02;1101835.91;30.974426700000;1104834.84;0.00;0.00;1\n"
    "FI;00.017.024/0001-53;2023-01-03;1102410.18;30.988913100000;1105351.56;0.00;0.00;1\n"
)


def _zip(csv_text: str, name: str = "inf_diario_fi_202506.csv") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, csv_text.encode("latin-1"))
    return buffer.getvalue()


# --- fetcher ---------------------------------------------------------------


def test_months_between_cobre_a_virada_de_ano():
    assert months_between(date(2024, 11, 20), date(2025, 2, 3)) == [
        (2024, 11),
        (2024, 12),
        (2025, 1),
        (2025, 2),
    ]


def test_months_between_um_unico_mes():
    assert months_between(date(2025, 6, 5), date(2025, 6, 20)) == [(2025, 6)]


def test_months_between_intervalo_invertido():
    with pytest.raises(ValueError, match="Intervalo inválido"):
        months_between(date(2025, 6, 20), date(2025, 6, 5))


@responses.activate
def test_download_month_sucesso():
    conteudo = _zip(CSV_NOVO)
    responses.add(responses.GET, URL_202506, body=conteudo, status=200)

    with cvm_session() as session:
        assert download_month(2025, 6, session) == conteudo


@responses.activate
def test_mes_inexistente_nao_retenta():
    responses.add(responses.GET, URL_202506, body="<html>404</html>", status=404)

    with cvm_session() as session, pytest.raises(CVMMonthNotAvailableError, match="não existe"):
        download_month(2025, 6, session)

    assert len(responses.calls) == 1  # determinístico: retentar seria desperdício


@responses.activate
def test_http_200_que_nao_e_zip_e_recusado():
    # Portais públicos devolvem HTML de erro com status 200. Valida-se o corpo.
    responses.add(responses.GET, URL_202506, body=b"<html>erro</html>", status=200)

    with cvm_session() as session, pytest.raises(CVMMonthNotAvailableError, match="não é um ZIP"):
        download_month(2025, 6, session)


@responses.activate
def test_5xx_e_retentado():
    responses.add(responses.GET, URL_202506, status=503)
    responses.add(responses.GET, URL_202506, body=_zip(CSV_NOVO), status=200)

    with cvm_session() as session:
        assert download_month(2025, 6, session).startswith(b"PK")

    assert len(responses.calls) == 2


def test_extract_filtra_pelo_cnpj():
    registros = extract_records(_zip(CSV_NOVO), {"00017024000153"})

    assert len(registros) == 2  # o CNPJ 99.999.999 ficou de fora
    assert all(r["CNPJ_FUNDO_CLASSE"] == CNPJ for r in registros)


def test_extract_harmoniza_o_schema_legado():
    # O cabeçalho antigo é reconhecido e renomeado; ID_SUBCLASSE, que não existe lá, vira "".
    registros = extract_records(_zip(CSV_LEGADO), {"00017024000153"})

    assert len(registros) == 2
    assert registros[0]["CNPJ_FUNDO_CLASSE"] == CNPJ  # era CNPJ_FUNDO
    assert registros[0]["TP_FUNDO_CLASSE"] == "FI"  # era TP_FUNDO
    assert registros[0]["ID_SUBCLASSE"] == ""  # ausente no legado, nunca inventado
    assert registros[0]["VL_QUOTA"] == "30.974426700000"  # valor intocado


# --- processor -------------------------------------------------------------


def test_decimal_com_ponto_e_data_iso_nao_sao_lidos_como_formato_br():
    # Esta fonte brasileira usa ponto decimal e data ISO. Aplicar a regra BR corromperia
    # tudo: "38.852959" viraria 38852959, e a data ficaria ilegível.
    registros = extract_records(_zip(CSV_NOVO), {"00017024000153"})

    frame = to_dataframe(registros, CNPJ)

    assert frame["cota"].iloc[0] == pytest.approx(38.852959)
    assert str(frame.index[0].date()) == "2025-06-02"


def test_duplicata_da_migracao_res175_e_removida():
    # O mesmo fundo-dia sob 'FI' e sob 'CLASSES - FIF', com valores idênticos.
    duplicado = (
        "TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;VL_TOTAL;VL_QUOTA;"
        "VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
        "FI;00.017.024/0001-53;;2025-06-09;85571508.70;827.154284;85598525.65;0.00;0.00;584\n"
        "CLASSES - FIF;00.017.024/0001-53;;2025-06-09;85571508.70;827.154284;85598525.65;"
        "0.00;0.00;584\n"
    )
    registros = extract_records(_zip(duplicado), {"00017024000153"})
    assert len(registros) == 2  # a fonte mandou duas

    frame = to_dataframe(registros, CNPJ)

    assert len(frame) == 1  # o pipeline entrega uma
    assert frame["cota"].iloc[0] == pytest.approx(827.154284)


def test_valores_divergentes_na_mesma_data_sao_denunciados():
    # Se as duas linhas do mesmo dia discordam, não é duplicata de migração: é conflito da
    # fonte. Escolher uma em silêncio seria esconder um problema de dado.
    conflito = (
        "TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;VL_TOTAL;VL_QUOTA;"
        "VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
        "FI;00.017.024/0001-53;;2025-06-09;100.00;10.00;100.00;0.00;0.00;1\n"
        "CLASSES - FIF;00.017.024/0001-53;;2025-06-09;100.00;99.99;100.00;0.00;0.00;1\n"
    )
    registros = extract_records(_zip(conflito), {"00017024000153"})

    with pytest.raises(ConflictingRecordsError, match="valores divergentes"):
        to_dataframe(registros, CNPJ)


def test_subclasses_com_cotas_diferentes_exigem_escolha_explicita():
    # Observado na CVM real: mesmo CNPJ, mesmo dia, cotas 61,647 e 61,762. Não existe
    # "a cota do fundo" — devolver uma delas ao acaso seria plausível e errado.
    subclasses = (
        "TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;VL_TOTAL;VL_QUOTA;"
        "VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
        "CLASSES - FIF;00.888.897/0001-31;RBMFN1747320951;2025-06-02;1.0;61.647346;"
        "36571007.51;0.00;0.00;1\n"
        "CLASSES - FIF;00.888.897/0001-31;MZMRC1747322915;2025-06-02;1.0;61.762557;"
        "995450232.32;0.00;0.00;1\n"
    )
    registros = extract_records(_zip(subclasses), {"00888897000131"})

    with pytest.raises(AmbiguousSubclassError, match="2 subclasses"):
        to_dataframe(registros, "00.888.897/0001-31")

    # Informando a subclasse, o pipeline resolve — e entrega a cota certa.
    frame = to_dataframe(registros, "00.888.897/0001-31", subclasse="MZMRC1747322915")
    assert frame["cota"].iloc[0] == pytest.approx(61.762557)


def test_subclasse_inexistente_falha_alto():
    registros = extract_records(_zip(CSV_NOVO), {"00017024000153"})

    with pytest.raises(AmbiguousSubclassError, match="não encontrada"):
        to_dataframe(registros, CNPJ, subclasse="NAO_EXISTE")


def test_retorno_acumulado_vem_da_razao_entre_cotas():
    registros = extract_records(_zip(CSV_NOVO), {"00017024000153"})

    frame = to_dataframe(registros, CNPJ)
    esperado = (38.871977 / 38.852959 - 1) * 100

    assert accumulated_return(frame) == pytest.approx(esperado)


def test_primeiro_retorno_diario_e_nan_nunca_zero():
    # Não há cota anterior no primeiro dia. Zero afirmaria que o fundo não rendeu.
    registros = extract_records(_zip(CSV_NOVO), {"00017024000153"})

    retornos = daily_returns(to_dataframe(registros, CNPJ))

    assert pd.isna(retornos.iloc[0])
    assert retornos.iloc[1] == pytest.approx((38.871977 / 38.852959 - 1) * 100)


def test_fundo_sem_registros_devolve_frame_vazio_com_schema():
    frame = to_dataframe([], CNPJ)

    assert frame.empty
    assert "cota" in frame.columns
    assert accumulated_return(frame) == 0.0


def test_cnpj_invalido():
    with pytest.raises(ValueError, match="CNPJ inválido"):
        to_dataframe([], "123")
