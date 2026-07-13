"""Testes do calendário de dias úteis brasileiro (ANBIMA).

Estes testes leem a planilha real versionada em `quant_br/config/calendars/` — é um arquivo local,
não uma chamada de rede, e é justamente o conteúdo dela que precisa ser validado.
"""

from __future__ import annotations

from datetime import date

import pytest

from quant_br.utils.calendar_br import (
    CalendarCoverageError,
    business_days,
    count_business_days,
    coverage,
    is_business_day,
    is_holiday,
    load_holidays,
    next_business_day,
    previous_business_day,
)


def test_planilha_carrega_e_descarta_rodape():
    holidays = load_holidays()

    # A planilha tem 9 linhas de rodapé em texto livre ("Fonte: ANBIMA", notas sobre
    # Resoluções). Nenhuma delas pode ter virado feriado.
    assert len(holidays) == 1263
    assert all(isinstance(h, date) for h in holidays)


def test_data_duplicada_na_planilha_e_deduplicada():
    # 21/04/2079: Tiradentes cai na Sexta-feira Santa e a ANBIMA lista a data duas vezes.
    holidays = load_holidays()

    assert date(2079, 4, 21) in holidays
    assert len([h for h in holidays if h == date(2079, 4, 21)]) == 1


def test_cobertura_do_calendario():
    start, end = coverage()

    assert start == date(2001, 1, 1)
    assert end == date(2099, 12, 31)


@pytest.mark.parametrize(
    ("day", "nome"),
    [
        (date(2025, 1, 1), "Confraternização Universal"),
        (date(2025, 3, 3), "Carnaval (móvel)"),
        (date(2025, 3, 4), "Carnaval (móvel)"),
        (date(2025, 4, 18), "Sexta-feira Santa (móvel)"),
        (date(2025, 4, 21), "Tiradentes"),
        (date(2025, 5, 1), "Dia do Trabalho"),
        (date(2025, 6, 19), "Corpus Christi (móvel)"),
        (date(2025, 9, 7), "Independência"),
        (date(2025, 10, 12), "Nossa Senhora Aparecida"),
        (date(2025, 11, 2), "Finados"),
        (date(2025, 11, 15), "Proclamação da República"),
        (date(2025, 11, 20), "Consciência Negra"),
        (date(2025, 12, 25), "Natal"),
    ],
)
def test_feriados_nacionais_de_2025(day, nome):
    assert is_holiday(day), f"{day} ({nome}) deveria ser feriado"
    assert not is_business_day(day)


def test_feriado_movel_muda_de_data_entre_anos():
    # Carnaval: o motivo pelo qual uma regra fixa não funciona e a lista da ANBIMA importa.
    assert is_holiday(date(2025, 3, 4))  # terça de Carnaval em 2025
    assert not is_holiday(date(2024, 3, 4))  # em 2024 o Carnaval foi em fevereiro
    assert is_holiday(date(2024, 2, 13))


def test_dia_util_comum():
    assert is_business_day(date(2025, 7, 8))  # terça-feira qualquer


def test_fim_de_semana_nao_e_dia_util():
    assert not is_business_day(date(2025, 7, 5))  # sábado
    assert not is_business_day(date(2025, 7, 6))  # domingo


def test_bday_do_pandas_erraria_aqui():
    # 18/04/2025 é sexta-feira: o `BDay` do pandas o trataria como dia útil. É Sexta-feira
    # Santa. Esse é exatamente o bug que o calendário da ANBIMA evita.
    sexta_santa = date(2025, 4, 18)

    assert sexta_santa.weekday() == 4  # é sexta
    assert not is_business_day(sexta_santa)


def test_semana_do_carnaval_tem_3_dias_uteis():
    # 03 e 04/03/2025 (seg e ter) são Carnaval; sobram qua, qui, sex.
    dias = business_days(date(2025, 3, 3), date(2025, 3, 7))

    assert dias == [date(2025, 3, 5), date(2025, 3, 6), date(2025, 3, 7)]


def test_count_business_days_por_ano():
    # A "base 252" é uma convenção, não a contagem exata de todo ano: 2025 tem de fato 252
    # dias úteis, mas 2024 teve 253 e 2026 terá 249. Quem precisa do número certo conta.
    assert count_business_days(date(2025, 1, 1), date(2025, 12, 31)) == 252
    assert count_business_days(date(2024, 1, 1), date(2024, 12, 31)) == 253
    assert count_business_days(date(2026, 1, 1), date(2026, 12, 31)) == 249


def test_next_e_previous_business_day_pulam_o_feriado():
    # Quinta 17/04/2025 -> sexta 18 é Santa, sáb/dom -> próximo útil é segunda 21? Não:
    # 21/04 é Tiradentes. O próximo dia útil real é terça 22/04.
    assert next_business_day(date(2025, 4, 17)) == date(2025, 4, 22)
    assert previous_business_day(date(2025, 4, 22)) == date(2025, 4, 17)


def test_fora_da_cobertura_levanta_erro_em_vez_de_assumir_dia_util():
    # Silenciosamente tratar 2100 como "sem feriados" produziria contagem errada de DU
    # sem nenhum sintoma. É melhor falhar alto.
    with pytest.raises(CalendarCoverageError, match="fora da cobertura"):
        is_business_day(date(2100, 1, 2))

    with pytest.raises(CalendarCoverageError, match="fora da cobertura"):
        count_business_days(date(2000, 1, 1), date(2000, 12, 31))


def test_intervalo_invertido():
    with pytest.raises(ValueError, match="Intervalo inválido"):
        business_days(date(2025, 12, 31), date(2025, 1, 1))
