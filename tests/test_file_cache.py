"""Testes do cache de arquivos brutos (ZIPs mensais da CVM)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from quant_br.storage.file_cache import FileCache, is_closed_month


def test_put_e_get(tmp_path: Path):
    cache = FileCache(tmp_path)

    cache.put("inf.zip", b"PK\x03\x04conteudo")

    assert cache.get("inf.zip") == b"PK\x03\x04conteudo"


def test_get_de_arquivo_ausente_devolve_none(tmp_path: Path):
    assert FileCache(tmp_path).get("nao_existe.zip") is None


def test_escrita_e_atomica(tmp_path: Path):
    # Sem escrita atômica, uma interrupção no meio do download deixaria um ZIP truncado
    # que seria servido depois como se fosse válido.
    cache = FileCache(tmp_path)

    cache.put("inf.zip", b"conteudo")

    assert not list(tmp_path.glob("*.part"))  # nenhum temporário sobrou
    assert cache.get("inf.zip") == b"conteudo"


def test_mes_fechado_e_imutavel_e_pode_ser_cacheado():
    hoje = date(2025, 7, 15)

    assert is_closed_month(2025, 6, today=hoje)
    assert is_closed_month(2024, 12, today=hoje)


def test_mes_corrente_nunca_e_cacheado():
    # A CVM ainda está escrevendo no mês corrente: cacheá-lo congelaria a série no dia em
    # que foi baixada, e o pipeline nunca mais veria os dias seguintes.
    hoje = date(2025, 7, 15)

    assert not is_closed_month(2025, 7, today=hoje)
    assert not is_closed_month(2025, 8, today=hoje)  # futuro, com ainda mais razão
