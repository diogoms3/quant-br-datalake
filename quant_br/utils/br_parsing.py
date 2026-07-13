"""Helpers de parsing do dado brasileiro: datas `dd/MM/aaaa` e decimal com vírgula.

Regra do projeto (CLAUDE.md §3): nenhuma string vinda de fonte BR é convertida com
`float()` ou com inferência automática de data. Todo dado bruto passa por aqui.

Armadilhas cobertas:
    - `"1.234,56"`: ponto é separador de MILHAR, vírgula é decimal. `float()` cru dá erro
      ou (pior) `1.234` silenciosamente.
    - `"03/04/2024"`: é 3 de abril, não 4 de março. Sem `format` explícito o pandas pode
      inferir mês-primeiro e corromper a série inteira sem erro nenhum.
"""

from __future__ import annotations

import math
from datetime import date, datetime

#: Formato canônico de data das fontes brasileiras (BACEN SGS, CVM, B3).
BR_DATE_FORMAT = "%d/%m/%Y"

#: Valores que as fontes BR usam para dizer "sem dado". Todos viram `None`.
_NULL_TOKENS = frozenset({"", "-", "--", "n/a", "na", "nd", "null", "none", "..."})

#: Dígitos de um CNPJ.
CNPJ_DIGITS = 14


def parse_br_date(value: str) -> date:
    """Converte uma data brasileira `dd/MM/aaaa` em `datetime.date`.

    O formato é explícito e não-inferido: `03/04/2024` é sempre 3 de abril.

    Args:
        value: Data no formato `dd/MM/aaaa` (espaços em volta são tolerados).

    Returns:
        A data correspondente.

    Raises:
        ValueError: Se a string não estiver no formato esperado.

    Example:
        >>> parse_br_date("31/12/2024")
        datetime.date(2024, 12, 31)
    """
    cleaned = value.strip()
    try:
        return datetime.strptime(cleaned, BR_DATE_FORMAT).date()
    except ValueError as exc:
        raise ValueError(f"Data fora do formato {BR_DATE_FORMAT!r}: {value!r}") from exc


def format_br_date(value: date) -> str:
    """Formata uma data em `dd/MM/aaaa`, como esperado pelas APIs BR.

    Args:
        value: Data a formatar.

    Returns:
        String no formato `dd/MM/aaaa`.
    """
    return value.strftime(BR_DATE_FORMAT)


def normalize_cnpj(value: str) -> str:
    """Reduz um CNPJ a seus 14 dígitos, para comparação estável.

    O usuário digita `00.017.024/0001-53`, a CVM publica `00.017.024/0001-53`, e um sistema
    qualquer manda `00017024000153`. Comparar as três formas como string dá falso negativo.

    Args:
        value: CNPJ em qualquer formatação.

    Returns:
        Os 14 dígitos, sem pontuação.

    Raises:
        ValueError: Se não houver exatamente 14 dígitos.

    Example:
        >>> normalize_cnpj("00.017.024/0001-53")
        '00017024000153'
    """
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) != CNPJ_DIGITS:
        raise ValueError(f"CNPJ inválido: {value!r} tem {len(digits)} dígitos, esperados 14.")
    return digits


def format_cnpj(value: str) -> str:
    """Formata um CNPJ na máscara brasileira `00.000.000/0000-00`.

    Args:
        value: CNPJ em qualquer formatação.

    Returns:
        CNPJ com máscara.

    Raises:
        ValueError: Se não houver exatamente 14 dígitos.
    """
    d = normalize_cnpj(value)
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"


def parse_numeric(value: str | float | int | None) -> float | None:
    """Converte um valor numérico de fonte BR decidindo o formato pelo conteúdo.

    Existe porque as fontes brasileiras **não são consistentes entre si**: a API do BACEN
    SGS devolve JSON com ponto decimal (`"0.055131"`), enquanto CSVs da CVM/B3 usam o
    formato BR clássico com vírgula (`"1.234,56"`). Aplicar a regra BR ao valor do SGS
    seria catastrófico e silencioso: `"0.055131"` viraria `55131.0` (o ponto seria comido
    como separador de milhar) e a série inteira ficaria corrompida sem erro nenhum.

    Regra de decisão:
        - Tem vírgula  -> formato BR: ponto é milhar, vírgula é decimal.
        - Não tem vírgula -> ponto é o separador decimal (formato do SGS / ISO).

    Use esta função para dados de API (SGS). Para arquivos sabidamente em formato BR com
    vírgula, `parse_br_decimal` é mais estrito e preferível.

    Args:
        value: Valor bruto vindo da fonte. Números já tipados passam direto.

    Returns:
        O valor como `float`, ou `None` se o dado for ausente.

    Raises:
        ValueError: Se a string não for numérica nem um sentinela de ausência conhecido.

    Example:
        >>> parse_numeric("0.055131")  # SGS: ponto é decimal
        0.055131
        >>> parse_numeric("1.234,56")  # BR: ponto é milhar
        1234.56
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # `NaN` é ausência, não número. Um campo vazio de CSV chega aqui como NaN, e
        # devolvê-lo como float deixaria o buraco passar por valor válido — silenciosamente,
        # já que toda comparação com NaN é falsa e nenhuma validação o pega.
        return None if math.isnan(value) else float(value)

    cleaned = value.strip()
    if cleaned.lower() in _NULL_TOKENS:
        return None

    if "," in cleaned:
        return parse_br_decimal(cleaned)

    try:
        return float(cleaned)
    except ValueError as exc:
        raise ValueError(f"Valor numérico inválido: {value!r}") from exc


def parse_br_decimal(value: str | float | int | None) -> float | None:
    """Converte um decimal brasileiro (`"1.234,56"`) em `float`.

    Trata ponto como separador de milhar e vírgula como separador decimal. Valores nulos
    ou sentinelas de ausência (`""`, `"-"`, `"n/a"`, ...) retornam `None` — **nunca zero**:
    zero é um valor de mercado legítimo e confundi-lo com ausência corrompe a série.

    Args:
        value: Valor bruto vindo da fonte. Números já tipados passam direto.

    Returns:
        O valor como `float`, ou `None` se o dado for ausente.

    Raises:
        ValueError: Se a string não for numérica nem um sentinela de ausência conhecido.

    Example:
        >>> parse_br_decimal("1.234,56")
        1234.56
        >>> parse_br_decimal("0,0523")
        0.0523
        >>> parse_br_decimal("") is None
        True
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)

    cleaned = value.strip()
    if cleaned.lower() in _NULL_TOKENS:
        return None

    # Ordem importa: remove o milhar antes de promover a vírgula a ponto decimal.
    normalized = cleaned.replace(".", "").replace(",", ".")
    try:
        return float(normalized)
    except ValueError as exc:
        raise ValueError(f"Valor decimal BR inválido: {value!r}") from exc
