"""Cache de arquivos brutos baixados (ZIPs mensais da CVM).

Camada de persistência (CLAUDE.md §8): só disco.

Um informe mensal da CVM tem ~11 MB. Rebaixar 12 meses a cada execução é 130 MB de tráfego
para, quase sempre, nenhum dado novo.

A regra de invalidação vem da natureza da fonte: **um mês fechado é imutável**, então pode
ser guardado para sempre. O **mês corrente ainda está sendo escrito** — a CVM acrescenta os
informes do dia — e por isso nunca é servido do cache.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from quant_br.utils.logger import get_logger

logger = get_logger(__name__)


class FileCache:
    """Cache de arquivos binários em disco, endereçado por nome."""

    def __init__(self, root: Path) -> None:
        """Inicializa o cache.

        Args:
            root: Diretório onde os arquivos vivem. Criado se não existir.
        """
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, name: str) -> Path:
        """Caminho de um arquivo no cache.

        Args:
            name: Nome do arquivo.

        Returns:
            Caminho completo.
        """
        return self.root / name

    def get(self, name: str) -> bytes | None:
        """Lê um arquivo do cache.

        Args:
            name: Nome do arquivo.

        Returns:
            O conteúdo, ou `None` se não estiver em cache ou estiver ilegível.
        """
        path = self.path(name)
        if not path.exists():
            return None

        try:
            content = path.read_bytes()
        except OSError as exc:
            logger.warning("Cache ilegível em %s (%s). Tratando como ausente.", path, exc)
            return None

        logger.info("Cache: %s servido do disco (%.1f MB).", name, len(content) / 1_048_576)
        return content

    def put(self, name: str, content: bytes) -> None:
        """Grava um arquivo no cache.

        A escrita é atômica: grava num temporário e renomeia. Sem isso, uma interrupção no
        meio do download deixaria um ZIP truncado que seria servido como se fosse válido.

        Args:
            name: Nome do arquivo.
            content: Conteúdo a gravar.
        """
        path = self.path(name)
        temp = path.with_suffix(path.suffix + ".part")
        temp.write_bytes(content)
        temp.replace(path)
        logger.debug("Cache: %s gravado (%.1f MB).", name, len(content) / 1_048_576)


def is_closed_month(year: int, month: int, today: date | None = None) -> bool:
    """Informa se o mês já está fechado e, portanto, é imutável.

    O mês corrente ainda recebe informes diários da CVM: guardá-lo em cache congelaria a
    série no dia em que foi baixada, e o pipeline nunca mais veria os dias seguintes.

    Args:
        year: Ano de competência.
        month: Mês de competência.
        today: Data de referência. O padrão é hoje.

    Returns:
        `True` se o mês já terminou.
    """
    reference = today or date.today()
    return (year, month) < (reference.year, reference.month)
