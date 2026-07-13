"""Coleta dos informes diários de fundos da CVM (Portal de Dados Abertos).

Camada de rede (CLAUDE.md §8): baixa e devolve dado **bruto**. Não tipa, não deduplica,
não calcula rentabilidade — isso é trabalho de `processors/`.

Contrato REAL, validado contra a fonte em produção:

    GET https://dados.cvm.gov.br/dados/FI/DOC/INF_DIARIO/DADOS/inf_diario_fi_AAAAMM.zip

Cada ZIP tem ~11 MB e contém um único CSV de ~50 MB com **todos** os fundos do mês —
meio milhão de linhas. Não há filtro por CNPJ na origem: baixa-se o mês inteiro e filtra-se
localmente. Meses inexistentes (futuros, ou anteriores a 2021) devolvem 404 limpo.

Surpresas do formato, todas verificadas no arquivo real (e nenhuma é o que a intuição diz):

1.  **O schema mudou com a Resolução 175 da CVM.** Até meados de 2023 o cabeçalho era
    `TP_FUNDO;CNPJ_FUNDO;DT_COMPTC;...`; depois virou
    `TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;...`. Este módulo **detecta
    pelo cabeçalho**, nunca por uma data de corte: a CVM pode republicar histórico, e um
    corte hardcoded quebraria em silêncio.
2.  **Decimal com PONTO e data ISO** (`30.974426700000`, `2023-01-02`) — apesar de ser uma
    fonte brasileira, este CSV não usa vírgula decimal nem `dd/MM/aaaa`. Aplicar a regra BR
    aqui corromperia todos os valores.
3.  **O separador é `;`** e o arquivo é ASCII puro (sem acento, apesar da fama do Latin-1).
4.  **A mesma linha aparece duplicada durante a migração**: um fundo-dia surge sob o tipo
    legado `FI` e de novo sob `CLASSES - FIF`, com valores idênticos.
5.  **Um CNPJ pode ter várias subclasses no mesmo dia, com cotas diferentes.** Não existe
    "a cota do fundo" nesse caso — ver `processors/cvm_fundos.py`, que se recusa a
    escolher uma ao acaso.

A chave verdadeiramente única é `(TP_FUNDO_CLASSE, CNPJ, ID_SUBCLASSE, DT_COMPTC)`.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Sequence
from datetime import date
from http import HTTPStatus
from typing import Any

import requests

from quant_br.config.settings import (
    CVM_INF_DIARIO_URL,
    HTTP_BASE_DELAY,
    HTTP_MAX_ATTEMPTS,
    HTTP_TIMEOUT,
    USER_AGENT,
)
from quant_br.utils.logger import get_logger
from quant_br.utils.retry import retry_with_backoff

logger = get_logger(__name__)

#: Registro bruto já com as chaves harmonizadas entre os dois schemas. Os **valores**
#: continuam exatamente como a CVM publicou (strings) — harmonizar chave não é transformar
#: dado.
RawRecord = dict[str, Any]

#: Mapa dos cabeçalhos legado -> canônico. O schema novo já usa os nomes canônicos.
_LEGACY_HEADER_MAP = {
    "TP_FUNDO": "TP_FUNDO_CLASSE",
    "CNPJ_FUNDO": "CNPJ_FUNDO_CLASSE",
}

#: Colunas que o pipeline consome. `ID_SUBCLASSE` não existe no schema legado.
CANONICAL_FIELDS = (
    "TP_FUNDO_CLASSE",
    "CNPJ_FUNDO_CLASSE",
    "ID_SUBCLASSE",
    "DT_COMPTC",
    "VL_TOTAL",
    "VL_QUOTA",
    "VL_PATRIM_LIQ",
    "CAPTC_DIA",
    "RESG_DIA",
    "NR_COTST",
)


class CVMError(RuntimeError):
    """Falha na coleta de um informe diário da CVM."""


class CVMMonthNotAvailableError(CVMError):
    """O mês pedido não existe no portal. Determinístico: retentar é inútil."""


class CVMTransientError(CVMError):
    """Falha transitória (5xx, 429, timeout). Elegível a retry."""


def months_between(start: date, end: date) -> list[tuple[int, int]]:
    """Lista os meses (ano, mês) tocados pelo intervalo, inclusive nas pontas.

    A CVM publica um arquivo por mês: um pedido de 20/01 a 03/02 exige dois downloads.

    Args:
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.

    Returns:
        Pares `(ano, mês)` em ordem cronológica.

    Raises:
        ValueError: Se `start` for posterior a `end`.
    """
    if start > end:
        raise ValueError(f"Intervalo inválido: início {start} é posterior ao fim {end}.")

    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        month += 1
        if month > 12:  # noqa: PLR2004 — dezembro
            year, month = year + 1, 1
    return months


@retry_with_backoff(
    max_attempts=HTTP_MAX_ATTEMPTS,
    base_delay=HTTP_BASE_DELAY,
    retry_on=(CVMTransientError, requests.RequestException),
    give_up_on=(CVMMonthNotAvailableError,),
)
def download_month(year: int, month: int, session: requests.Session) -> bytes:
    """Baixa o ZIP do informe diário de um mês.

    Args:
        year: Ano de competência.
        month: Mês de competência.
        session: Sessão HTTP reaproveitada entre chamadas.

    Returns:
        Os bytes do arquivo ZIP.

    Raises:
        CVMMonthNotAvailableError: O mês não existe no portal (404).
        RetryExhaustedError: Todas as tentativas falharam.
    """
    url = CVM_INF_DIARIO_URL.format(ano=year, mes=month)
    logger.debug("CVM: GET %s", url)

    # timeout explícito: são ~11 MB e a CVM é lenta em horário comercial.
    response = session.get(url, timeout=HTTP_TIMEOUT)
    status = response.status_code

    if status == HTTPStatus.NOT_FOUND:
        raise CVMMonthNotAvailableError(f"CVM: informe de {month:02d}/{year} não existe no portal.")

    if status == HTTPStatus.TOO_MANY_REQUESTS or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise CVMTransientError(f"CVM {month:02d}/{year}: HTTP {status} — falha transitória.")

    if status != HTTPStatus.OK:
        raise CVMMonthNotAvailableError(f"CVM {month:02d}/{year}: HTTP {status} — pedido inválido.")

    content = response.content
    if not content.startswith(b"PK"):
        # HTTP 200 não garante ZIP: portais públicos devolvem HTML de erro com 200.
        raise CVMMonthNotAvailableError(
            f"CVM {month:02d}/{year}: resposta não é um ZIP "
            f"(content-type={response.headers.get('Content-Type')!r})."
        )

    logger.info("CVM %02d/%d: %.1f MB baixados.", month, year, len(content) / 1_048_576)
    return content


def extract_records(zip_bytes: bytes, cnpjs: set[str]) -> list[RawRecord]:
    """Extrai do ZIP as linhas dos CNPJs pedidos, harmonizando os dois schemas.

    O CSV tem ~500 mil linhas por mês; a leitura é feita em streaming, linha a linha, para
    não carregar 50 MB de texto na memória de uma vez.

    Args:
        zip_bytes: Conteúdo do ZIP mensal.
        cnpjs: CNPJs desejados, já normalizados (só dígitos).

    Returns:
        Registros brutos dos fundos pedidos, com chaves canônicas e valores intocados.

    Raises:
        CVMError: Se o ZIP estiver corrompido ou não contiver CSV.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
        names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise CVMError(f"ZIP da CVM não contém CSV: {archive.namelist()}")
        member = names[0]
    except zipfile.BadZipFile as exc:
        raise CVMError(f"ZIP da CVM corrompido: {exc}") from exc

    records: list[RawRecord] = []

    with archive.open(member) as handle:
        # `latin-1` nunca falha na decodificação: o arquivo é ASCII na prática, mas se a CVM
        # voltar a mandar acento em Latin-1, isto não explode — e UTF-8 explodiria.
        text = io.TextIOWrapper(handle, encoding="latin-1", newline="")
        reader = csv.DictReader(text, delimiter=";")

        if reader.fieldnames is None:
            raise CVMError("CSV da CVM sem cabeçalho.")

        cnpj_field = _resolve_cnpj_field(reader.fieldnames)

        for row in reader:
            raw_cnpj = (row.get(cnpj_field) or "").strip()
            digits = "".join(ch for ch in raw_cnpj if ch.isdigit())
            if digits in cnpjs:
                records.append(_canonicalize(row))

    logger.info("CVM: %d linhas extraídas para %d CNPJ(s) de %s.", len(records), len(cnpjs), member)
    return records


def _resolve_cnpj_field(fieldnames: Sequence[str]) -> str:
    """Descobre o nome da coluna de CNPJ no schema recebido.

    Args:
        fieldnames: Cabeçalho do CSV.

    Returns:
        `CNPJ_FUNDO_CLASSE` (schema novo) ou `CNPJ_FUNDO` (legado).

    Raises:
        CVMError: Se nenhuma coluna de CNPJ for reconhecida.
    """
    for candidate in ("CNPJ_FUNDO_CLASSE", "CNPJ_FUNDO"):
        if candidate in fieldnames:
            return candidate
    raise CVMError(f"CSV da CVM sem coluna de CNPJ reconhecível. Cabeçalho: {fieldnames}")


def _canonicalize(row: dict[str, str | None]) -> RawRecord:
    """Renomeia as chaves do schema legado para o canônico, preservando os valores.

    Args:
        row: Linha crua do CSV.

    Returns:
        Registro com as chaves canônicas. Campos ausentes no schema legado (`ID_SUBCLASSE`)
        entram como string vazia — nunca inventando valor.
    """
    renamed = {_LEGACY_HEADER_MAP.get(key, key): value for key, value in row.items()}
    return {field: (renamed.get(field) or "") for field in CANONICAL_FIELDS}


def build_session() -> requests.Session:
    """Cria uma sessão HTTP com o User-Agent do projeto.

    Returns:
        Sessão configurada, com keep-alive.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session
