"""Teste de integração do cache com a coleta: a segunda rodada não rebaixa o que já tem."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import responses

from quant_br.cli import _collect_with_cache
from quant_br.config.settings import SeriesSpec
from quant_br.storage.cache import RawCache

SELIC = SeriesSpec(11, "selic_diaria", "% a.d.", "D", "Taxa Selic efetiva diária")
URL = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.11/dados"

PAYLOAD = [
    {"data": "01/07/2025", "valor": "0.055131"},
    {"data": "02/07/2025", "valor": "0.055131"},
]


@responses.activate
def test_segunda_rodada_nao_bate_na_rede(tmp_path: Path):
    responses.add(responses.GET, URL, json=PAYLOAD, status=200)
    cache = RawCache(tmp_path)
    inicio, fim = date(2025, 7, 1), date(2025, 7, 2)

    # 1ª rodada: cache vazio, baixa tudo.
    primeira = _collect_with_cache([SELIC], inicio, fim, cache, refresh_tail=0)
    chamadas_apos_primeira = len(responses.calls)

    # 2ª rodada: mesmo pedido, sem cauda a revalidar. Nada deve ir à rede.
    segunda = _collect_with_cache([SELIC], inicio, fim, cache, refresh_tail=0)

    assert chamadas_apos_primeira == 1
    assert len(responses.calls) == 1  # nenhuma chamada nova
    assert primeira["selic_diaria"] == segunda["selic_diaria"]
    assert len(segunda["selic_diaria"]) == 2


@responses.activate
def test_extensao_do_periodo_baixa_so_o_delta(tmp_path: Path):
    responses.add(responses.GET, URL, json=PAYLOAD, status=200)
    cache = RawCache(tmp_path)

    _collect_with_cache([SELIC], date(2025, 7, 1), date(2025, 7, 2), cache, refresh_tail=0)

    responses.add(responses.GET, URL, json=[{"data": "03/07/2025", "valor": "0.06"}], status=200)
    resultado = _collect_with_cache(
        [SELIC], date(2025, 7, 1), date(2025, 7, 3), cache, refresh_tail=0
    )

    # Duas chamadas no total: a inicial e o delta. Julho 1-2 não foi rebaixado.
    assert len(responses.calls) == 2
    pedido = responses.calls[1].request.url
    assert "dataInicial=03%2F07%2F2025" in pedido  # só o dia novo

    assert len(resultado["selic_diaria"]) == 3


@responses.activate
def test_api_fora_do_ar_serve_do_cache(tmp_path: Path):
    responses.add(responses.GET, URL, json=PAYLOAD, status=200)
    cache = RawCache(tmp_path)
    inicio, fim = date(2025, 7, 1), date(2025, 7, 2)

    _collect_with_cache([SELIC], inicio, fim, cache, refresh_tail=0)

    # Agora a API cai. Com a cauda a revalidar, o pipeline tenta a rede e falha...
    responses.reset()
    for _ in range(10):
        responses.add(responses.GET, URL, status=503)

    resultado = _collect_with_cache([SELIC], inicio, fim, cache, refresh_tail=7)

    # ...mas o cache já cobre o pedido, então a série é entregue mesmo assim.
    assert len(resultado["selic_diaria"]) == 2


@responses.activate
def test_api_fora_do_ar_e_cache_incompleto_falha_a_serie(tmp_path: Path):
    responses.add(responses.GET, URL, json=PAYLOAD, status=200)
    cache = RawCache(tmp_path)

    _collect_with_cache([SELIC], date(2025, 7, 1), date(2025, 7, 2), cache, refresh_tail=0)

    responses.reset()
    for _ in range(10):
        responses.add(responses.GET, URL, status=503)

    # Pede um período que o cache não cobre e a API está fora: a série tem de falhar, não
    # entregar dado parcial fingindo estar completo.
    resultado = _collect_with_cache(
        [SELIC], date(2025, 7, 1), date(2025, 7, 31), cache, refresh_tail=0
    )

    assert "selic_diaria" not in resultado
