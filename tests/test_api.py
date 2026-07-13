"""Testes da API pública — o contrato que os projetos downstream vão pisar.

Se algo aqui quebrar, quebra o código de terceiros. Nenhum teste bate na rede.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import responses

import quant_br
from quant_br import catalogo, fundo, retorno_acumulado, retorno_anualizado, serie

URL_CDI = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.12/dados"
URL_CVM = "https://dados.cvm.gov.br/dados/FI/DOC/INF_DIARIO/DADOS/inf_diario_fi_202506.zip"

# Terça, quarta e quinta: três dias úteis seguidos, sem feriado no caminho.
CDI_PAYLOAD = [
    {"data": "08/07/2025", "valor": "1.0"},
    {"data": "09/07/2025", "valor": "1.0"},
    {"data": "10/07/2025", "valor": "1.0"},
]

CSV_CVM = (
    "TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;VL_TOTAL;VL_QUOTA;"
    "VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
    "CLASSES - FIF;00.017.024/0001-53;;2025-06-02;100.0;10.000000;100.0;0.0;0.0;1\n"
    "CLASSES - FIF;00.017.024/0001-53;;2025-06-03;110.0;11.000000;110.0;0.0;0.0;1\n"
)


@pytest.fixture(autouse=True)
def _isola_o_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cada teste usa seu próprio cache: nada vaza entre execuções."""
    monkeypatch.setattr("quant_br.api.CACHE_DIR", tmp_path / "cache")


def _zip_cvm() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("inf_diario_fi_202506.csv", CSV_CVM.encode("latin-1"))
    return buffer.getvalue()


def test_a_api_publica_esta_exportada():
    # O contrato: isto é o que um projeto downstream importa.
    assert quant_br.__version__
    for nome in ("serie", "fundo", "retorno_acumulado", "retorno_anualizado", "catalogo"):
        assert hasattr(quant_br, nome)


@responses.activate
def test_serie_devolve_dataframe_em_dias_uteis():
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    frame = serie("cdi", "08/07/2025", "10/07/2025")

    assert isinstance(frame.index, pd.DatetimeIndex)
    assert list(frame.columns) == ["cdi_diario", "cdi_diario_is_observed"]
    assert len(frame) == 3
    assert frame["cdi_diario_is_observed"].all()


@responses.activate
def test_serie_aceita_date_alem_de_string_br():
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    frame = serie("cdi", date(2025, 7, 8), date(2025, 7, 10))

    assert len(frame) == 3


@responses.activate
def test_serie_multipla_monta_painel():
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)
    responses.add(
        responses.GET,
        "https://api.bcb.gov.br/dados/serie/bcdata.sgs.11/dados",
        json=CDI_PAYLOAD,
        status=200,
    )

    frame = serie(["cdi", "selic"], "08/07/2025", "10/07/2025")

    assert "cdi_diario" in frame.columns
    assert "selic_diaria" in frame.columns


@responses.activate
def test_serie_com_acumular_traz_o_indice_base_100():
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    frame = serie("cdi", "08/07/2025", "10/07/2025", acumular=True)

    # 1% ao dia por 3 dias úteis: 1,01^3 = 1,030301.
    assert frame["cdi_diario_indice_100"].iloc[-1] == pytest.approx(103.0301)
    assert retorno_acumulado(frame) == pytest.approx(3.0301)


@responses.activate
def test_segunda_chamada_nao_vai_a_rede():
    # O cache é o padrão: quem chama duas vezes no mesmo intervalo paga uma só.
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    serie("cdi", "08/07/2025", "10/07/2025")
    chamadas = len(responses.calls)
    serie("cdi", "08/07/2025", "10/07/2025")

    # A segunda rodada só revalida a cauda; nunca rebaixa o intervalo inteiro.
    assert len(responses.calls) - chamadas <= 1


@responses.activate
def test_cache_desligado_rebaixa_tudo():
    for _ in range(4):
        responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    serie("cdi", "08/07/2025", "10/07/2025", cache=False)
    serie("cdi", "08/07/2025", "10/07/2025", cache=False)

    assert len(responses.calls) == 2


@responses.activate
def test_retorno_anualizado_usa_base_252():
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    frame = serie("cdi", "08/07/2025", "10/07/2025")

    esperado = ((1.01**3) ** (252 / 3) - 1) * 100
    assert retorno_anualizado(frame) == pytest.approx(esperado)


@responses.activate
def test_fundo_devolve_cota_e_calcula_retorno_pela_razao():
    responses.add(responses.GET, URL_CVM, body=_zip_cvm(), status=200)

    frame = fundo("00.017.024/0001-53", "02/06/2025", "03/06/2025")

    assert frame["cota"].iloc[-1] == pytest.approx(11.0)
    # 10 -> 11 é 10%, calculado pela razão entre cotas, não por capitalização.
    assert retorno_acumulado(frame) == pytest.approx(10.0)


def test_serie_desconhecida_falha_com_mensagem_util():
    with pytest.raises(ValueError, match="Série desconhecida"):
        serie("bitcoin", "01/01/2025")


def test_intervalo_invertido_falha():
    with pytest.raises(ValueError, match="Intervalo inválido"):
        serie("cdi", "10/07/2025", "08/07/2025")


def test_catalogo_lista_as_series_conhecidas():
    tabela = catalogo()

    assert len(tabela) >= 10
    assert set(tabela.columns) >= {"apelido", "codigo_sgs", "unidade", "descricao"}
    assert "cdi" in set(tabela["apelido"])
