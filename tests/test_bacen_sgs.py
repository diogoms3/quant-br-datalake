"""Testes do fetcher do SGS.

Nenhum teste bate na rede real (CLAUDE.md §9). Todos os cenários reproduzem respostas
**observadas na API de produção** durante a validação do endpoint.
"""

from __future__ import annotations

from datetime import date
from itertools import pairwise

import pytest
import responses

from quant_br.config.settings import SeriesSpec
from quant_br.fetchers.bacen_sgs import (
    SGSSeriesNotFoundError,
    _split_windows,
    fetch_many,
    fetch_series,
)
from quant_br.utils.retry import RetryExhaustedError

SELIC = SeriesSpec(11, "selic_diaria", "% a.d.", "D", "Taxa Selic efetiva diária")
CDI = SeriesSpec(12, "cdi_diario", "% a.d.", "D", "Taxa CDI efetiva diária")

URL_11 = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.11/dados"
URL_12 = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.12/dados"

# Payload idêntico ao devolvido pela API real: valor é string com PONTO decimal.
PAYLOAD_OK = [
    {"data": "01/07/2025", "valor": "0.055131"},
    {"data": "02/07/2025", "valor": "0.055131"},
]

# HTML que a API devolve com HTTP 200 quando a série não existe.
HTML_ERRO = "<html><head><title>Requisição inválida!</title></head><body>...</body></html>"

# Corpo do 404 quando o intervalo não tem observações.
JSON_404 = {"erro": {"statusCode": 404, "detail": "SGSNegocioException: Value(s) not found"}}


@responses.activate
def test_fetch_series_sucesso():
    responses.add(responses.GET, URL_11, json=PAYLOAD_OK, status=200)

    records = fetch_series(SELIC, date(2025, 7, 1), date(2025, 7, 2))

    assert records == PAYLOAD_OK
    assert len(responses.calls) == 1
    assert "dataInicial=01%2F07%2F2025" in responses.calls[0].request.url


@responses.activate
def test_serie_inexistente_devolve_200_com_html_e_nao_retenta():
    # Patologia real: bcdata.sgs.999999 responde 200 OK com Content-Type text/html.
    responses.add(
        responses.GET,
        URL_11,
        body=HTML_ERRO,
        status=200,
        content_type="text/html; charset=utf-8",
    )

    with pytest.raises(SGSSeriesNotFoundError, match="não é JSON"):
        fetch_series(SELIC, date(2025, 7, 1), date(2025, 7, 2))

    # Erro determinístico: uma única chamada, sem retry.
    assert len(responses.calls) == 1


@responses.activate
def test_intervalo_sem_dado_devolve_404_e_e_resultado_vazio_nao_erro():
    # Patologia real: 404 do SGS significa "sem observações", não "série inexistente".
    responses.add(responses.GET, URL_11, json=JSON_404, status=404)

    records = fetch_series(SELIC, date(2025, 7, 5), date(2025, 7, 6))

    assert records == []
    assert len(responses.calls) == 1  # não retenta: 404 não melhora com repetição


@responses.activate
def test_502_transitorio_e_retentado_e_tem_sucesso():
    # Patologia real: a série 432 devolveu 502 e funcionou na tentativa seguinte.
    responses.add(responses.GET, URL_11, body="<html>bad gateway</html>", status=502)
    responses.add(responses.GET, URL_11, json=PAYLOAD_OK, status=200)

    records = fetch_series(SELIC, date(2025, 7, 1), date(2025, 7, 2))

    assert records == PAYLOAD_OK
    assert len(responses.calls) == 2


@responses.activate
def test_5xx_persistente_esgota_retries():
    for _ in range(10):
        responses.add(responses.GET, URL_11, status=503)

    with pytest.raises(RetryExhaustedError):
        fetch_series(SELIC, date(2025, 7, 1), date(2025, 7, 2))

    assert len(responses.calls) >= 2  # houve retry


@responses.activate
def test_fetch_many_isola_falha_de_uma_serie():
    # A Selic morre; o CDI precisa sobreviver (CLAUDE.md §4).
    responses.add(responses.GET, URL_11, body=HTML_ERRO, status=200, content_type="text/html")
    responses.add(responses.GET, URL_12, json=PAYLOAD_OK, status=200)

    results = fetch_many([SELIC, CDI], date(2025, 7, 1), date(2025, 7, 2))

    assert "selic_diaria" not in results  # falhou
    assert results["cdi_diario"] == PAYLOAD_OK  # sobreviveu


def test_split_windows_fatia_intervalo_longo():
    windows = _split_windows(date(2000, 1, 1), date(2025, 1, 1), max_days=3650)

    assert len(windows) == 3
    assert windows[0][0] == date(2000, 1, 1)
    assert windows[-1][1] == date(2025, 1, 1)
    # Sem sobreposição e sem buraco entre as janelas.
    for previous, current in pairwise(windows):
        assert (current[0] - previous[1]).days == 1


def test_split_windows_intervalo_curto_nao_fatia():
    windows = _split_windows(date(2025, 1, 1), date(2025, 1, 31), max_days=3650)
    assert windows == [(date(2025, 1, 1), date(2025, 1, 31))]


def test_split_windows_intervalo_invertido():
    with pytest.raises(ValueError, match="Intervalo inválido"):
        _split_windows(date(2025, 1, 31), date(2025, 1, 1), max_days=3650)
