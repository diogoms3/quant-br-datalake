"""Testes da fundação: parsing do dado BR e política de retry."""

from __future__ import annotations

from datetime import date

import pytest

from quant_br.utils.br_parsing import (
    format_br_date,
    parse_br_date,
    parse_br_decimal,
    parse_numeric,
)
from quant_br.utils.retry import RetryExhaustedError, retry_with_backoff


class TransientError(Exception):
    """Falha transitória simulada (timeout, 5xx)."""


class PermanentError(Exception):
    """Falha determinística simulada (404 = série inexistente)."""


# --- parsing de data -------------------------------------------------------


def test_parse_br_date_dia_primeiro():
    # 03/04 é 3 de abril — o bug silencioso clássico seria virar 4 de março.
    assert parse_br_date("03/04/2024") == date(2024, 4, 3)
    assert parse_br_date("31/12/2024") == date(2024, 12, 31)
    assert parse_br_date("  01/01/2020  ") == date(2020, 1, 1)


def test_parse_br_date_invalida():
    with pytest.raises(ValueError, match="Data fora do formato"):
        parse_br_date("2024-04-03")


def test_format_br_date():
    assert format_br_date(date(2024, 4, 3)) == "03/04/2024"


# --- parsing de decimal ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1.234,56", 1234.56),
        ("0,0523", 0.0523),
        ("5,25", 5.25),
        ("1.000.000,00", 1_000_000.00),
        ("-0,15", -0.15),
        ("42", 42.0),
        (3.14, 3.14),
    ],
)
def test_parse_br_decimal(raw, expected):
    assert parse_br_decimal(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["", "  ", "-", "n/a", "ND", None])
def test_parse_br_decimal_ausente_vira_none_nao_zero(raw):
    # Zero é valor de mercado legítimo; ausência jamais pode virar 0.0.
    assert parse_br_decimal(raw) is None


def test_parse_br_decimal_lixo():
    with pytest.raises(ValueError, match="Valor decimal BR inválido"):
        parse_br_decimal("abc")


# --- parse_numeric: o bug mais perigoso do projeto --------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Formato do SGS: ponto é DECIMAL. Tratá-lo como milhar daria 55131.0 e
        # corromperia a série inteira em silêncio.
        ("0.055131", 0.055131),
        ("12.15", 12.15),
        ("6.2086", 6.2086),
        ("-0.34", -0.34),
        # Formato BR clássico (CSV da CVM/B3): ponto é MILHAR, vírgula é decimal.
        ("1.234,56", 1234.56),
        ("0,0523", 0.0523),
    ],
)
def test_parse_numeric_decide_formato_pelo_conteudo(raw, expected):
    assert parse_numeric(raw) == pytest.approx(expected)


def test_parse_numeric_ausente_vira_none():
    assert parse_numeric("") is None
    assert parse_numeric(None) is None


def test_parse_numeric_nan_e_ausencia_nao_numero():
    # Regressão: um campo vazio de CSV chega aqui como NaN (float). Devolvê-lo como número
    # deixava o buraco passar por valor válido — e passava silencioso, porque toda
    # comparação com NaN é falsa e nenhuma validação o pegava.
    assert parse_numeric(float("nan")) is None


# --- retry -----------------------------------------------------------------


def test_retry_sucesso_apos_falhas_transitorias():
    calls = {"n": 0}

    @retry_with_backoff(max_attempts=3, base_delay=0.001, retry_on=(TransientError,))
    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("502")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3


def test_retry_esgota_tentativas():
    calls = {"n": 0}

    @retry_with_backoff(max_attempts=3, base_delay=0.001, retry_on=(TransientError,))
    def always_fails() -> None:
        calls["n"] += 1
        raise TransientError("timeout")

    with pytest.raises(RetryExhaustedError):
        always_fails()
    assert calls["n"] == 3


def test_retry_nao_retenta_erro_deterministico():
    calls = {"n": 0}

    @retry_with_backoff(
        max_attempts=4,
        base_delay=0.001,
        retry_on=(Exception,),
        give_up_on=(PermanentError,),
    )
    def not_found() -> None:
        calls["n"] += 1
        raise PermanentError("404")

    with pytest.raises(PermanentError):
        not_found()
    assert calls["n"] == 1  # abortou na primeira; 404 não melhora com repetição
