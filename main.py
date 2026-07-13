"""Atalho para rodar a CLI direto do repositório: `python main.py bacen --series cdi ...`.

A CLI de verdade vive em `quant_br/cli.py`, para viajar dentro do pacote instalado — quem
instala via `pip` recebe o executável `quant-br`. Este arquivo existe só por conveniência de
quem trabalha no repo.
"""

from __future__ import annotations

import sys

from quant_br.cli import main

if __name__ == "__main__":
    sys.exit(main())
