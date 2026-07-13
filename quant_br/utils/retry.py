"""Retry com backoff exponencial + jitter para chamadas de rede.

Regra do projeto (CLAUDE.md §4): nenhuma chamada de rede sai sem timeout e sem retry.
As APIs públicas do mercado BR (BACEN, CVM, ANBIMA) caem, estrangulam por rate limit e
devolvem 5xx sob carga — a política aqui é retentar **apenas** o que é transitório.

Decisão de projeto — o que NÃO se retenta:
    Erros 4xx determinísticos (404 = série inexistente, 400 = parâmetro inválido) não
    melhoram com repetição: retentar só queima tempo e cota. A exceção é 429 (rate limit),
    que é transitório por definição.

Decisão de projeto — por que jitter:
    Sem jitter, ao coletar N séries em paralelo todas as retentativas caem no mesmo
    instante (thundering herd) e batem de novo no mesmo rate limit que as derrubou.
"""

from __future__ import annotations

import functools
import random
import time
from collections.abc import Callable
from typing import ParamSpec, TypeVar

from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

#: Exceções tratadas como transitórias por padrão. `requests` é importado de forma
#: preguiçosa para manter `utils` livre de dependência obrigatória de rede.
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_BASE_DELAY = 1.0
DEFAULT_MAX_DELAY = 30.0
DEFAULT_BACKOFF_FACTOR = 2.0


class RetryExhaustedError(RuntimeError):
    """Todas as tentativas falharam. Carrega a última exceção como `__cause__`."""


def _compute_delay(
    attempt: int,
    base_delay: float,
    backoff_factor: float,
    max_delay: float,
) -> float:
    """Calcula o atraso da próxima tentativa: exponencial, teto fixo e jitter completo.

    Args:
        attempt: Número da tentativa já realizada (1-indexado).
        base_delay: Atraso da primeira retentativa, em segundos.
        backoff_factor: Multiplicador exponencial entre tentativas.
        max_delay: Teto do atraso, em segundos.

    Returns:
        Atraso em segundos, com jitter aleatório em `[0, delay]` (full jitter).
    """
    delay = min(base_delay * (backoff_factor ** (attempt - 1)), max_delay)
    return random.uniform(0.0, delay)  # noqa: S311 — jitter, não uso criptográfico


def retry_with_backoff(  # noqa: PLR0913 — fábrica de decorator: cada arg é um botão de ajuste
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    max_delay: float = DEFAULT_MAX_DELAY,
    retry_on: tuple[type[Exception], ...] = (Exception,),
    give_up_on: tuple[type[Exception], ...] = (),
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Decorator que retenta a função sob falhas transitórias, com backoff exponencial.

    Args:
        max_attempts: Total de tentativas, incluindo a primeira. `1` desliga o retry.
        base_delay: Atraso-base da primeira retentativa, em segundos.
        backoff_factor: Fator exponencial (2.0 => ~1s, 2s, 4s, ... antes do jitter).
        max_delay: Teto por espera, em segundos.
        retry_on: Exceções consideradas transitórias e passíveis de retentativa.
        give_up_on: Exceções que abortam imediatamente, mesmo se casarem com `retry_on`
            (ex.: erro determinístico 4xx). Tem precedência sobre `retry_on`.

    Returns:
        Decorator que preserva assinatura e tipagem da função original.

    Raises:
        RetryExhaustedError: Se todas as tentativas falharem.

    Example:
        >>> @retry_with_backoff(max_attempts=3, retry_on=(TimeoutError,))
        ... def fetch() -> dict[str, str]:
        ...     ...
    """
    if max_attempts < 1:
        raise ValueError("max_attempts deve ser >= 1")

    def decorator(func: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            last_exc: Exception | None = None

            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except give_up_on as exc:
                    logger.error(
                        "%s: falha não-transitória na tentativa %d/%d — abortando sem retry: %s",
                        func.__name__,
                        attempt,
                        max_attempts,
                        exc,
                    )
                    raise
                except retry_on as exc:
                    last_exc = exc
                    if attempt == max_attempts:
                        break
                    delay = _compute_delay(attempt, base_delay, backoff_factor, max_delay)
                    logger.warning(
                        "%s: tentativa %d/%d falhou (%s: %s). Nova tentativa em %.2fs.",
                        func.__name__,
                        attempt,
                        max_attempts,
                        type(exc).__name__,
                        exc,
                        delay,
                    )
                    time.sleep(delay)

            logger.error(
                "%s: esgotadas as %d tentativas. Última falha: %s",
                func.__name__,
                max_attempts,
                last_exc,
            )
            raise RetryExhaustedError(
                f"{func.__name__} falhou após {max_attempts} tentativas"
            ) from last_exc

        return wrapper

    return decorator
