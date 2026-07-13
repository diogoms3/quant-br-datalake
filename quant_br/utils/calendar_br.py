"""Calendário de dias úteis brasileiro, a partir da lista de feriados da ANBIMA.

Por que não usar o `BDay` do pandas (CLAUDE.md §3): `BDay` conhece apenas fim de semana.
O calendário bancário brasileiro tem ~13 feriados nacionais por ano, vários deles móveis
(Carnaval, Sexta-feira Santa e Corpus Christi seguem a Páscoa). Tratar 21/04 como dia útil
não é um detalhe cosmético: é o denominador errado em toda taxa anualizada em base 252 —
a convenção com que CDI e Selic são cotados no Brasil.

Fonte: planilha oficial da ANBIMA, versionada em `config/calendars/feriados_anbima.xlsx`.
Cobre 2001 a 2099. **Fora dessa janela a API levanta erro em vez de assumir "não é
feriado"** — silenciosamente tratar 2100 como todo-dia-útil produziria contagem errada sem
nenhum sintoma visível.

Patologias do arquivo, tratadas no carregamento:
    - Rodapé em texto livre ("Fonte: ANBIMA", notas sobre Resoluções) misturado às datas.
    - Datas repetidas: 21/04/2079 aparece duas vezes, porque Tiradentes cai na
      Sexta-feira Santa naquele ano.
    - ~250 feriados caem em sábado ou domingo ao longo da série; não reduzem dia útil
      além do que o fim de semana já reduz.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import pandas as pd

from quant_br.config.settings import ANBIMA_HOLIDAYS_FILE
from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

#: Coluna de data na planilha da ANBIMA (a segunda, "Dia da Semana", é redundante).
_DATE_COLUMN = 0

#: Sábado e domingo, na numeração de `date.weekday()`.
_SATURDAY = 5


class CalendarCoverageError(ValueError):
    """A data pedida está fora do intervalo coberto pelo calendário da ANBIMA."""


@lru_cache(maxsize=2)
def load_holidays(path: Path = ANBIMA_HOLIDAYS_FILE) -> frozenset[date]:
    """Carrega os feriados bancários da planilha da ANBIMA.

    O resultado é cacheado: a planilha é lida uma única vez por processo.

    Args:
        path: Caminho da planilha. O padrão é a cópia versionada em `config/calendars/`.

    Returns:
        Conjunto imutável de feriados, já deduplicado e sem as linhas de rodapé.

    Raises:
        FileNotFoundError: Se a planilha não existir.
        ValueError: Se a planilha não contiver nenhuma data válida.
    """
    if not path.exists():
        raise FileNotFoundError(
            f"Calendário da ANBIMA não encontrado em {path}. "
            "Baixe a lista de feriados em https://www.anbima.com.br/feriados/feriados.asp"
        )

    frame = pd.read_excel(path, header=None, skiprows=1)

    # `errors="coerce"`: as linhas de rodapé viram NaT e caem fora. É o filtro que separa
    # data de texto livre — parsear ingênuo engoliria "Fonte: ANBIMA" como se fosse dado.
    parsed = pd.to_datetime(frame[_DATE_COLUMN], errors="coerce").dropna()
    if parsed.empty:
        raise ValueError(f"Nenhuma data válida encontrada em {path}.")

    holidays = frozenset(ts.date() for ts in parsed)

    discarded = len(frame) - len(parsed)
    duplicates = len(parsed) - len(holidays)
    logger.debug(
        "Calendário ANBIMA carregado: %d feriados (%d a %d); %d linhas de rodapé "
        "descartadas, %d datas duplicadas.",
        len(holidays),
        min(holidays).year,
        max(holidays).year,
        discarded,
        duplicates,
    )
    return holidays


@lru_cache(maxsize=2)
def coverage(path: Path = ANBIMA_HOLIDAYS_FILE) -> tuple[date, date]:
    """Retorna o primeiro e o último ano cobertos pelo calendário.

    A cobertura é medida em **anos inteiros**: o calendário lista feriados, então o
    primeiro feriado de 2001 não significa que 2001 comece ali.

    Args:
        path: Caminho da planilha.

    Returns:
        Tupla `(primeiro_dia_coberto, último_dia_coberto)`.
    """
    holidays = load_holidays(path)
    first_year = min(h.year for h in holidays)
    last_year = max(h.year for h in holidays)
    return date(first_year, 1, 1), date(last_year, 12, 31)


def _assert_covered(day: date) -> None:
    """Garante que a data está dentro da cobertura do calendário.

    Args:
        day: Data a verificar.

    Raises:
        CalendarCoverageError: Se a data estiver fora do intervalo do calendário.
    """
    start, end = coverage()
    if not start <= day <= end:
        raise CalendarCoverageError(
            f"{day} está fora da cobertura do calendário ANBIMA ({start} a {end}). "
            "Assumir 'não é feriado' aqui produziria contagem de dias úteis errada em "
            "silêncio — atualize a planilha em config/calendars/."
        )


def is_holiday(day: date) -> bool:
    """Informa se a data é feriado bancário nacional.

    Args:
        day: Data a verificar.

    Returns:
        `True` se for feriado na lista da ANBIMA.

    Raises:
        CalendarCoverageError: Se a data estiver fora da cobertura do calendário.
    """
    _assert_covered(day)
    return day in load_holidays()


def is_business_day(day: date) -> bool:
    """Informa se a data é dia útil bancário no Brasil.

    Dia útil = não é sábado, não é domingo e não é feriado nacional da ANBIMA.

    Args:
        day: Data a verificar.

    Returns:
        `True` se for dia útil.

    Raises:
        CalendarCoverageError: Se a data estiver fora da cobertura do calendário.

    Example:
        >>> is_business_day(date(2025, 4, 18))  # Sexta-feira Santa
        False
    """
    # A cobertura é verificada ANTES do fim de semana: senão, uma data fora do calendário
    # que calhasse de cair num sábado devolveria `False` em silêncio, escondendo o fato de
    # que o calendário não sabe nada sobre aquele ano.
    _assert_covered(day)

    if day.weekday() >= _SATURDAY:
        return False
    return day not in load_holidays()


def business_days(start: date, end: date) -> list[date]:
    """Lista os dias úteis do intervalo, inclusive nas pontas.

    Args:
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.

    Returns:
        Dias úteis em ordem cronológica. Vazio se não houver nenhum.

    Raises:
        CalendarCoverageError: Se alguma ponta estiver fora da cobertura do calendário.
        ValueError: Se `start` for posterior a `end`.
    """
    if start > end:
        raise ValueError(f"Intervalo inválido: início {start} é posterior ao fim {end}.")

    _assert_covered(start)
    _assert_covered(end)

    days: list[date] = []
    cursor = start
    while cursor <= end:
        if is_business_day(cursor):
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def count_business_days(start: date, end: date) -> int:
    """Conta os dias úteis do intervalo — o "DU" das planilhas do mercado.

    Args:
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.

    Returns:
        Quantidade de dias úteis.

    Raises:
        CalendarCoverageError: Se alguma ponta estiver fora da cobertura do calendário.
        ValueError: Se `start` for posterior a `end`.
    """
    return len(business_days(start, end))


def business_day_index(start: date, end: date) -> pd.DatetimeIndex:
    """Constrói um índice pandas contendo apenas os dias úteis do intervalo.

    É o índice com que uma série diária brasileira deveria ser reamostrada: reamostrar em
    dia corrido cria linhas de sábado, domingo e feriado que nunca tiveram pregão.

    Args:
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.

    Returns:
        `DatetimeIndex` nomeado `data`, com os dias úteis em ordem cronológica.

    Raises:
        CalendarCoverageError: Se alguma ponta estiver fora da cobertura do calendário.
    """
    return pd.DatetimeIndex(business_days(start, end), name="data")


def next_business_day(day: date) -> date:
    """Retorna o próximo dia útil estritamente posterior a `day`.

    Args:
        day: Data de referência.

    Returns:
        O dia útil seguinte.

    Raises:
        CalendarCoverageError: Se a busca sair da cobertura do calendário.
    """
    cursor = day + timedelta(days=1)
    while not is_business_day(cursor):
        cursor += timedelta(days=1)
    return cursor


def previous_business_day(day: date) -> date:
    """Retorna o dia útil imediatamente anterior a `day`.

    Args:
        day: Data de referência.

    Returns:
        O dia útil anterior.

    Raises:
        CalendarCoverageError: Se a busca sair da cobertura do calendário.
    """
    cursor = day - timedelta(days=1)
    while not is_business_day(cursor):
        cursor -= timedelta(days=1)
    return cursor
