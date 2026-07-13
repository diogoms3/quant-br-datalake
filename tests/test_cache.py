"""Testes do cache incremental do payload bruto."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from quant_br.storage.cache import RawCache

CODE = 11

REGISTROS = [
    {"data": "01/07/2025", "valor": "0.055131"},
    {"data": "02/07/2025", "valor": "0.055131"},
]


@pytest.fixture
def cache(tmp_path: Path) -> RawCache:
    return RawCache(tmp_path / "cache")


def test_cache_vazio_pede_o_intervalo_inteiro(cache: RawCache):
    faltando = cache.missing_ranges(CODE, date(2025, 7, 1), date(2025, 7, 31))

    assert faltando == [(date(2025, 7, 1), date(2025, 7, 31))]
    assert cache.coverage(CODE) is None


def test_intervalo_ja_coberto_nao_vai_a_rede(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 31))

    # Pedido bem dentro da cobertura, e longe da cauda: nada a baixar.
    faltando = cache.missing_ranges(CODE, date(2025, 7, 1), date(2025, 7, 10), refresh_tail_days=7)

    assert faltando == []


def test_cauda_e_sempre_revalidada(cache: RawCache):
    # A fonte publica com atraso: o fim do intervalo tem de ser reconsultado, senão o dado
    # que ainda não existia na coleta anterior nunca mais seria buscado.
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 31))

    faltando = cache.missing_ranges(CODE, date(2025, 7, 1), date(2025, 7, 31), refresh_tail_days=7)

    # Os últimos 7 dias cobertos (25 a 31), e nada mais: julho inteiro não é rebaixado.
    assert faltando == [(date(2025, 7, 25), date(2025, 7, 31))]


def test_extensao_para_frente_baixa_so_o_delta(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 31))

    faltando = cache.missing_ranges(CODE, date(2025, 7, 1), date(2025, 8, 15), refresh_tail_days=3)

    # Só o pedaço novo (mais os 3 dias de cauda), nunca julho inteiro de novo.
    assert faltando == [(date(2025, 7, 29), date(2025, 8, 15))]


def test_extensao_para_tras_baixa_so_o_historico_que_falta(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 31))

    faltando = cache.missing_ranges(CODE, date(2025, 6, 1), date(2025, 7, 10), refresh_tail_days=7)

    assert faltando == [(date(2025, 6, 1), date(2025, 6, 30))]


def test_fim_de_semana_sem_publicacao_nao_vira_buraco_eterno(cache: RawCache):
    # A cobertura é metadado explícito, não inferida das datas presentes. Se fosse inferida,
    # o fim de semana — em que a fonte não publica — pareceria dado faltante e seria
    # rebaixado em toda execução.
    sexta_e_segunda = [
        {"data": "04/07/2025", "valor": "1.0"},
        {"data": "07/07/2025", "valor": "2.0"},
    ]
    cache.save(CODE, sexta_e_segunda, date(2025, 7, 4), date(2025, 7, 7))

    faltando = cache.missing_ranges(CODE, date(2025, 7, 4), date(2025, 7, 7), refresh_tail_days=0)

    # Nada a rebaixar: o fim de semana (05 e 06) não é buraco, é o mercado fechado.
    assert faltando == []


def test_load_devolve_so_a_janela_pedida(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 2))

    tudo = cache.load(CODE, date(2025, 7, 1), date(2025, 7, 2))
    parcial = cache.load(CODE, date(2025, 7, 2), date(2025, 7, 2))

    assert len(tudo) == 2
    assert len(parcial) == 1
    assert parcial[0]["data"] == "02/07/2025"


def test_registro_novo_sobrescreve_o_antigo_de_mesma_data(cache: RawCache):
    # É o que faz a revalidação da cauda funcionar quando a fonte revisa um valor.
    cache.save(CODE, [{"data": "01/07/2025", "valor": "1.0"}], date(2025, 7, 1), date(2025, 7, 1))
    cache.save(CODE, [{"data": "01/07/2025", "valor": "9.9"}], date(2025, 7, 1), date(2025, 7, 1))

    guardado = cache.load(CODE, date(2025, 7, 1), date(2025, 7, 1))

    assert len(guardado) == 1
    assert guardado[0]["valor"] == "9.9"


def test_cobertura_se_expande_e_nao_encolhe(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 31))
    cache.save(CODE, [], date(2025, 6, 1), date(2025, 6, 30))

    covered = cache.coverage(CODE)

    assert covered is not None
    assert covered.start == date(2025, 6, 1)
    assert covered.end == date(2025, 7, 31)


def test_registros_ficam_ordenados_por_data(cache: RawCache):
    cache.save(CODE, [{"data": "10/07/2025", "valor": "2.0"}], date(2025, 7, 10), date(2025, 7, 10))
    cache.save(CODE, [{"data": "01/07/2025", "valor": "1.0"}], date(2025, 7, 1), date(2025, 7, 1))

    guardado = cache.load(CODE, date(2025, 7, 1), date(2025, 7, 31))

    assert [r["data"] for r in guardado] == ["01/07/2025", "10/07/2025"]


def test_meta_corrompido_e_tratado_como_cache_vazio(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 31))
    cache._meta_path(CODE).write_text("{lixo", encoding="utf-8")

    # Cache corrompido não pode derrubar o pipeline: recoleta em vez de explodir.
    assert cache.coverage(CODE) is None
    assert cache.missing_ranges(CODE, date(2025, 7, 1), date(2025, 7, 2)) == [
        (date(2025, 7, 1), date(2025, 7, 2))
    ]


def test_serie_vazia_ainda_registra_cobertura(cache: RawCache):
    # A fonte respondeu "não tenho nada nesse intervalo". Isso é informação: não adianta
    # perguntar de novo amanhã.
    cache.save(CODE, [], date(2025, 7, 5), date(2025, 7, 6))

    covered = cache.coverage(CODE)

    assert covered is not None
    assert covered.start == date(2025, 7, 5)
    assert cache.load(CODE, date(2025, 7, 5), date(2025, 7, 6)) == []


def test_refresh_tail_maior_que_a_cobertura_nao_estoura(cache: RawCache):
    cache.save(CODE, REGISTROS, date(2025, 7, 1), date(2025, 7, 2))

    faltando = cache.missing_ranges(CODE, date(2025, 7, 1), date(2025, 7, 2), refresh_tail_days=365)

    assert faltando == [(date(2025, 7, 1), date(2025, 7, 2))]
    assert faltando[0][0] >= date(2025, 7, 1)  # nunca antes do que foi pedido


def test_cauda_nao_ultrapassa_o_fim_pedido(cache: RawCache):
    hoje = date(2025, 7, 31)
    cache.save(CODE, REGISTROS, date(2025, 7, 1), hoje)

    faltando = cache.missing_ranges(CODE, date(2025, 7, 1), hoje, refresh_tail_days=7)

    assert faltando[0][1] == hoje
    assert faltando[0][1] <= hoje + timedelta(days=0)
