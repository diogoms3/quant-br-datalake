"""Cache incremental do dado bruto coletado, para não rebaixar o que já se tem.

Camada de persistência (CLAUDE.md §8): só disco. Não fala com a rede, não transforma dado.
Guarda o payload **bruto**, exatamente como a fonte devolveu — o processamento continua
reproduzível a partir daqui, sem nova chamada à API.

Sem cache, um cron diário que acompanha 10 séries desde 2010 rebaixa 15 anos de histórico
toda madrugada para descobrir uma linha nova. É desperdício de banda, de tempo e da cota de
uma API pública instável.

Duas decisões que sustentam a corretude:

1.  **A cobertura é metadado explícito, não inferida do dado.** Se olhássemos apenas as
    datas presentes para deduzir o que já foi baixado, todo fim de semana e feriado — em
    que a fonte legitimamente não publica — pareceria um buraco, e seria rebaixado
    eternamente. O cache registra "pedi de X a Y e a fonte respondeu isto", separando
    "não existe" de "não busquei".

2.  **A cauda é sempre rebaixada.** Séries do BACEN são publicadas com atraso: pedir hoje
    o dado de hoje devolve vazio, mas o valor aparece amanhã. Se o cache marcasse o
    intervalo como coberto e nunca mais olhasse, aquele dia ficaria permanentemente vazio.
    Por isso as últimas `refresh_tail_days` são sempre reconsultadas, e o que voltar
    sobrescreve o que estava guardado.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant_br.utils.br_parsing import BR_DATE_FORMAT
from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

#: Registro bruto, como a fonte devolveu: `{"data": "01/07/2025", "valor": "0.055131"}`.
RawRecord = dict[str, Any]

#: Quantos dias no fim do intervalo são sempre reconsultados, mesmo se já cobertos.
DEFAULT_REFRESH_TAIL_DAYS = 7


@dataclass(frozen=True, slots=True)
class Coverage:
    """Intervalo que já foi efetivamente consultado na fonte para uma série.

    Attributes:
        start: Primeira data já consultada, inclusiva.
        end: Última data já consultada, inclusiva.
        updated_at: Quando o cache dessa série foi gravado pela última vez.
    """

    start: date
    end: date
    updated_at: datetime


class RawCache:
    """Cache em disco do payload bruto, uma partição por série.

    Cada série vive em dois arquivos dentro de `root`:
        `sgs_{code}.parquet` — os registros brutos, com data e valor como vieram.
        `sgs_{code}.meta.json` — a cobertura: que intervalo já foi perguntado à fonte.
    """

    def __init__(self, root: Path) -> None:
        """Inicializa o cache.

        Args:
            root: Diretório onde as partições vivem. Criado se não existir.
        """
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _data_path(self, code: int) -> Path:
        """Caminho do arquivo de dados de uma série.

        Args:
            code: Código da série no SGS.

        Returns:
            Caminho do Parquet.
        """
        return self.root / f"sgs_{code}.parquet"

    def _meta_path(self, code: int) -> Path:
        """Caminho do arquivo de metadados de uma série.

        Args:
            code: Código da série no SGS.

        Returns:
            Caminho do JSON de cobertura.
        """
        return self.root / f"sgs_{code}.meta.json"

    def coverage(self, code: int) -> Coverage | None:
        """Lê o intervalo já consultado para a série.

        Args:
            code: Código da série no SGS.

        Returns:
            A cobertura registrada, ou `None` se a série nunca foi coletada.
        """
        path = self._meta_path(code)
        if not path.exists():
            return None

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return Coverage(
                start=date.fromisoformat(raw["start"]),
                end=date.fromisoformat(raw["end"]),
                updated_at=datetime.fromisoformat(raw["updated_at"]),
            )
        except (OSError, ValueError, KeyError) as exc:
            # Cache corrompido não pode derrubar o pipeline: descarta e recoleta.
            logger.warning(
                "SGS %d: metadado de cache ilegível (%s). Tratando como cache vazio.",
                code,
                exc,
            )
            return None

    def missing_ranges(
        self,
        code: int,
        start: date,
        end: date,
        refresh_tail_days: int = DEFAULT_REFRESH_TAIL_DAYS,
    ) -> list[tuple[date, date]]:
        """Calcula o que ainda precisa ser buscado na fonte.

        Devolve, no máximo, três pedaços: o que falta antes da cobertura, o que falta
        depois dela, e a cauda a revalidar. Se não houver cache, devolve o intervalo
        inteiro.

        Args:
            code: Código da série no SGS.
            start: Data inicial pedida, inclusiva.
            end: Data final pedida, inclusiva.
            refresh_tail_days: Quantos dias no fim sempre reconsultar, mesmo se cobertos.

        Returns:
            Intervalos a buscar, ordenados. Lista vazia se o cache já cobre tudo.
        """
        covered = self.coverage(code)
        if covered is None:
            return [(start, end)]

        ranges: list[tuple[date, date]] = []

        # Buraco anterior ao que já temos.
        if start < covered.start:
            ranges.append((start, min(covered.start - timedelta(days=1), end)))

        # Buraco posterior, já embutindo a revalidação da cauda: a fonte pode ter publicado
        # com atraso o que, na coleta anterior, ainda não existia.
        #
        # O ponto de retomada é o dia seguinte à cobertura, recuado de `refresh_tail_days`.
        # Assim `0` significa de fato "não revalide nada" (retoma logo após o que já se tem),
        # e `7` reconsulta os últimos 7 dias cobertos, inclusive o próprio `covered.end`.
        tail_start = covered.end + timedelta(days=1) - timedelta(days=refresh_tail_days)
        resume_from = max(start, tail_start)
        if resume_from <= end:
            ranges.append((resume_from, end))

        return ranges

    def load(self, code: int, start: date, end: date) -> list[RawRecord]:
        """Lê do cache os registros da série no intervalo.

        Args:
            code: Código da série no SGS.
            start: Data inicial, inclusiva.
            end: Data final, inclusiva.

        Returns:
            Registros brutos guardados que caem no intervalo. Vazio se não houver cache.
        """
        path = self._data_path(code)
        if not path.exists():
            return []

        try:
            frame = pd.read_parquet(path)
        except (OSError, ValueError) as exc:
            logger.warning("SGS %d: cache ilegível (%s). Tratando como vazio.", code, exc)
            return []

        parsed = pd.to_datetime(frame["data"], format=BR_DATE_FORMAT)
        window = frame[(parsed.dt.date >= start) & (parsed.dt.date <= end)]

        # `to_dict` devolve chaves `Hashable` para o mypy; as colunas do cache são strings.
        records: list[RawRecord] = [
            {str(key): value for key, value in row.items()}
            for row in window.to_dict(orient="records")
        ]
        logger.debug(
            "SGS %d: %d registros lidos do cache (%s a %s).", code, len(records), start, end
        )
        return records

    def save(
        self,
        code: int,
        records: list[RawRecord],
        covered_start: date,
        covered_end: date,
    ) -> None:
        """Grava registros no cache e estende a cobertura da série.

        Registros novos **sobrescrevem** os antigos com a mesma data: é o que faz a
        revalidação da cauda funcionar quando a fonte publica com atraso ou revisa um valor.

        Args:
            code: Código da série no SGS.
            records: Registros brutos recém-coletados.
            covered_start: Início do intervalo que foi perguntado à fonte.
            covered_end: Fim do intervalo que foi perguntado à fonte.
        """
        existing = self._read_all(code)

        merged = pd.concat([existing, pd.DataFrame(records)], ignore_index=True)
        if merged.empty:
            self._write_meta(code, covered_start, covered_end)
            return

        # `keep="last"`: o registro recém-baixado vence o antigo de mesma data.
        merged = merged.drop_duplicates(subset=["data"], keep="last")
        merged = merged.sort_values(
            by="data", key=lambda s: pd.to_datetime(s, format=BR_DATE_FORMAT)
        ).reset_index(drop=True)

        merged.to_parquet(
            self._data_path(code), engine="pyarrow", compression="snappy", index=False
        )

        previous = self.coverage(code)
        new_start = min(covered_start, previous.start) if previous else covered_start
        new_end = max(covered_end, previous.end) if previous else covered_end
        self._write_meta(code, new_start, new_end)

        logger.debug(
            "SGS %d: cache gravado com %d registros; cobertura %s a %s.",
            code,
            len(merged),
            new_start,
            new_end,
        )

    def _read_all(self, code: int) -> pd.DataFrame:
        """Lê todos os registros guardados de uma série.

        Args:
            code: Código da série no SGS.

        Returns:
            `DataFrame` com o conteúdo do cache, ou vazio se não houver.
        """
        path = self._data_path(code)
        if not path.exists():
            return pd.DataFrame()

        try:
            return pd.read_parquet(path)
        except (OSError, ValueError):
            return pd.DataFrame()

    def _write_meta(self, code: int, start: date, end: date) -> None:
        """Grava o metadado de cobertura de uma série.

        Args:
            code: Código da série no SGS.
            start: Início do intervalo coberto.
            end: Fim do intervalo coberto.
        """
        payload = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "updated_at": datetime.now().isoformat(),
        }
        self._meta_path(code).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
