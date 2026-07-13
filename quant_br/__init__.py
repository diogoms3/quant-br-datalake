"""quant-br-datalake — coleta resiliente de séries financeiras brasileiras.

Uso como biblioteca:

    >>> from quant_br import serie, fundo
    >>> cdi = serie("cdi", "01/01/2025", "30/06/2025")
    >>> fii = fundo("00.017.024/0001-53", "01/01/2025")

Uso como CLI:

    $ quant-br bacen --series cdi --inicio 01/01/2025
    $ quant-br cvm --cnpj 00.017.024/0001-53 --inicio 01/01/2025

O dado sai indexado por data, no calendário de dias úteis da ANBIMA, com cache incremental
e as observações reais distinguidas do preenchimento. Ver `quant_br.api` para o contrato
público completo.
"""

from quant_br.api import (
    catalogo,
    curva_di,
    fundo,
    retorno_acumulado,
    retorno_anualizado,
    serie,
)

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "catalogo",
    "curva_di",
    "fundo",
    "retorno_acumulado",
    "retorno_anualizado",
    "serie",
]
