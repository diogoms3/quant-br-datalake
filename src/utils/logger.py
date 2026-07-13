"""Logging estruturado e centralizado do projeto.

Regra do projeto (CLAUDE.md §6): `print()` é proibido em código de produção. Todo módulo
obtém seu logger via `get_logger(__name__)`; apenas o entrypoint (`main.py`) chama
`setup_logging()` — bibliotecas nunca configuram o root logger.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)-28s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_configured = False


def setup_logging(
    level: int | str = logging.INFO,
    log_file: Path | None = None,
) -> None:
    """Configura o logging global do processo. Deve ser chamado uma única vez, no entrypoint.

    A função é idempotente: chamadas repetidas não duplicam handlers (o bug clássico de
    cada linha de log aparecer N vezes).

    Args:
        level: Nível mínimo a emitir (`logging.INFO`, `"DEBUG"`, ...).
        log_file: Caminho opcional para persistir os logs em disco, além do stderr.
            O diretório-pai é criado se não existir.
    """
    global _configured  # noqa: PLW0603

    root = logging.getLogger()
    if _configured:
        root.setLevel(level)
        return

    formatter = logging.Formatter(fmt=_LOG_FORMAT, datefmt=_DATE_FORMAT)

    # No Windows o stderr sai em cp1252 por padrão e todo acento vira "�" — log de
    # pipeline em pt-BR fica ilegível. Força UTF-8 quando o stream permitir.
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    # stderr, para não poluir stdout (que pode carregar dado em pipe).
    console = logging.StreamHandler(stream=sys.stderr)
    console.setFormatter(formatter)
    root.addHandler(console)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    root.setLevel(level)

    # `urllib3` loga cada retry/conexão em DEBUG e afoga o log do pipeline.
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    """Retorna o logger do módulo chamador.

    Args:
        name: Nome do logger, por convenção `__name__` do módulo.

    Returns:
        Logger já ligado à hierarquia configurada por `setup_logging`.
    """
    return logging.getLogger(name)
