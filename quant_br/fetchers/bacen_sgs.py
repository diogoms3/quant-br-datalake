"""Coleta bruta de séries do SGS (Sistema Gerenciador de Séries Temporais) do BACEN.

Camada de rede (CLAUDE.md §8): devolve dado **bruto** (lista de dicts como veio do JSON).
Não converte tipo, não indexa, não faz ffill — isso é trabalho de `processors/`.

Contrato REAL da API, validado contra o endpoint em produção (não confie na documentação):

    GET https://api.bcb.gov.br/dados/serie/bcdata.sgs.{codigo}/dados
        ?formato=json&dataInicial=dd/MM/aaaa&dataFinal=dd/MM/aaaa

Comportamentos patológicos observados ao vivo, que ditam o desenho deste módulo:

1.  **Série inexistente devolve HTTP 200 com HTML.** `bcdata.sgs.999999` retorna
    `200 OK`, `Content-Type: text/html`, corpo "Requisição inválida!". Validar o status
    code seria aceitar lixo como dado. Aqui se valida o **corpo**.
2.  **Janela sem dado devolve HTTP 404 com JSON de erro**
    (`{"erro": {"detail": "... Value(s) not found"}}`). Ou seja, 404 NÃO significa "série
    não existe": significa "nada nesse intervalo". É resultado vazio legítimo (fim de
    semana, feriado, série que ainda não começou) — não é falha, e não se retenta.
3.  **5xx acontece de verdade.** Durante a validação deste módulo a série 432 devolveu
    `502` e voltou a funcionar na tentativa seguinte, sem mudança nenhuma no pedido.
4.  **O schema varia entre séries.** A 195 (poupança) traz um campo extra `dataFim`.
    Campos desconhecidos são ignorados, nunca causam erro.
5.  **Janelas longas são rejeitadas** em séries diárias (limite ~10 anos). Intervalos
    maiores são fatiados em blocos e reconcatenados de forma transparente.
"""

from __future__ import annotations

from datetime import date, timedelta
from http import HTTPStatus
from typing import Any

import requests

from quant_br.config.settings import (
    BACEN_SGS_BASE_URL,
    HTTP_BASE_DELAY,
    HTTP_MAX_ATTEMPTS,
    HTTP_TIMEOUT,
    SGS_MAX_WINDOW_DAYS,
    USER_AGENT,
    SeriesSpec,
)
from quant_br.utils.br_parsing import format_br_date
from quant_br.utils.logger import get_logger
from quant_br.utils.retry import retry_with_backoff

logger = get_logger(__name__)

#: Registro bruto do SGS: `{"data": "01/07/2025", "valor": "0.055131"}`.
RawRecord = dict[str, Any]


class SGSError(RuntimeError):
    """Falha na coleta de uma série do SGS."""


class SGSSeriesNotFoundError(SGSError):
    """A série não existe ou o pedido é inválido. Determinístico: retentar é inútil."""


class SGSTransientError(SGSError):
    """Falha transitória (5xx, 429, timeout, conexão). Elegível a retry."""


def _build_url(code: int) -> str:
    """Monta a URL do endpoint de dados de uma série.

    Args:
        code: Código numérico da série no SGS.

    Returns:
        URL completa, sem query string.
    """
    return BACEN_SGS_BASE_URL.format(codigo=code)


def _split_windows(start: date, end: date, max_days: int) -> list[tuple[date, date]]:
    """Fatia o intervalo em janelas de no máximo `max_days` dias.

    O SGS recusa intervalos muito longos em séries diárias. Fatiar é transparente para o
    chamador: os blocos são reconcatenados na ordem.

    Args:
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.
        max_days: Tamanho máximo de cada janela, em dias.

    Returns:
        Lista de tuplas `(inicio, fim)` cobrindo o intervalo sem sobreposição.

    Raises:
        ValueError: Se `start` for posterior a `end`.
    """
    if start > end:
        raise ValueError(f"Intervalo inválido: início {start} é posterior ao fim {end}.")

    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        window_end = min(cursor + timedelta(days=max_days - 1), end)
        windows.append((cursor, window_end))
        cursor = window_end + timedelta(days=1)
    return windows


def _parse_response(response: requests.Response, code: int) -> list[RawRecord]:
    """Interpreta a resposta HTTP do SGS, distinguindo os quatro desfechos possíveis.

    Args:
        response: Resposta crua da requisição.
        code: Código da série, usado apenas para mensagens de erro.

    Returns:
        Lista de registros brutos. Vazia quando o intervalo não tem dado (404 do SGS).

    Raises:
        SGSSeriesNotFoundError: Série inexistente ou pedido inválido (não retentar).
        SGSTransientError: Falha transitória — 5xx ou 429 (retentar).
    """
    status = response.status_code

    # 404: "Value(s) not found" — a série existe, o intervalo é que está vazio.
    if status == HTTPStatus.NOT_FOUND:
        logger.warning("SGS %d: intervalo sem observações (HTTP 404 do SGS).", code)
        return []

    if status == HTTPStatus.TOO_MANY_REQUESTS or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise SGSTransientError(f"SGS {code}: HTTP {status} — falha transitória.")

    if status != HTTPStatus.OK:
        raise SGSSeriesNotFoundError(f"SGS {code}: HTTP {status} — pedido inválido.")

    # HTTP 200 não garante dado: série inexistente devolve 200 + HTML de erro.
    try:
        payload = response.json()
    except ValueError as exc:
        raise SGSSeriesNotFoundError(
            f"SGS {code}: resposta HTTP 200 não é JSON "
            f"(content-type={response.headers.get('Content-Type')!r}). "
            "Sintoma típico de série inexistente no SGS."
        ) from exc

    if not isinstance(payload, list):
        raise SGSSeriesNotFoundError(
            f"SGS {code}: JSON inesperado (esperava lista, veio {type(payload).__name__}): "
            f"{str(payload)[:200]}"
        )

    return payload


@retry_with_backoff(
    max_attempts=HTTP_MAX_ATTEMPTS,
    base_delay=HTTP_BASE_DELAY,
    retry_on=(SGSTransientError, requests.RequestException),
    give_up_on=(SGSSeriesNotFoundError,),
)
def _fetch_window(
    code: int,
    start: date,
    end: date,
    session: requests.Session,
) -> list[RawRecord]:
    """Baixa uma janela de uma série. Unidade atômica de retry.

    Args:
        code: Código da série no SGS.
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.
        session: Sessão HTTP reaproveitada entre chamadas (keep-alive).

    Returns:
        Registros brutos da janela; lista vazia se não houver observações.

    Raises:
        SGSSeriesNotFoundError: Série inexistente (abortado sem retry).
        RetryExhaustedError: Todas as tentativas falharam.
    """
    params = {
        "formato": "json",
        "dataInicial": format_br_date(start),
        "dataFinal": format_br_date(end),
    }
    url = _build_url(code)
    logger.debug("SGS %d: GET %s %s", code, url, params)

    # timeout explícito: sem ele uma API pendurada trava o pipeline para sempre.
    response = session.get(url, params=params, timeout=HTTP_TIMEOUT)
    return _parse_response(response, code)


def fetch_series(
    spec: SeriesSpec,
    start: date,
    end: date,
    session: requests.Session | None = None,
) -> list[RawRecord]:
    """Baixa uma série do SGS no intervalo pedido, fatiando janelas longas.

    Args:
        spec: Metadado da série (código, nome legível, unidade).
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.
        session: Sessão HTTP a reaproveitar. Se omitida, uma é criada e descartada.

    Returns:
        Registros brutos, na ordem cronológica em que o SGS os devolveu. Lista vazia
        significa "sem observações no intervalo" — caso esperado, não é erro.

    Raises:
        SGSSeriesNotFoundError: A série não existe no SGS.
        RetryExhaustedError: A API falhou de forma transitória em todas as tentativas.
        ValueError: Intervalo inválido.
    """
    owns_session = session is None
    session = session or build_session()

    try:
        windows = _split_windows(start, end, SGS_MAX_WINDOW_DAYS)
        if len(windows) > 1:
            logger.info(
                "SGS %d (%s): intervalo de %s a %s excede %d dias — fatiado em %d janelas.",
                spec.code,
                spec.name,
                start,
                end,
                SGS_MAX_WINDOW_DAYS,
                len(windows),
            )

        records: list[RawRecord] = []
        for window_start, window_end in windows:
            records.extend(_fetch_window(spec.code, window_start, window_end, session))

        if not records:
            logger.warning(
                "SGS %d (%s): nenhuma observação entre %s e %s.",
                spec.code,
                spec.name,
                start,
                end,
            )
        else:
            logger.info(
                "SGS %d (%s): %d observações brutas coletadas (%s a %s).",
                spec.code,
                spec.name,
                len(records),
                start,
                end,
            )
        return records
    finally:
        if owns_session:
            session.close()


def fetch_many(
    specs: list[SeriesSpec],
    start: date,
    end: date,
) -> dict[str, list[RawRecord]]:
    """Baixa várias séries, isolando falhas por série.

    Uma série que falha **não derruba as demais** (CLAUDE.md §4): o erro é logado e a
    coleta segue. O chamador detecta a ausência pela chave faltante no resultado.

    Args:
        specs: Séries a coletar.
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.

    Returns:
        Mapa `nome_legível -> registros brutos`, contendo apenas as séries coletadas com
        sucesso (inclusive as que vieram vazias).
    """
    results: dict[str, list[RawRecord]] = {}

    with build_session() as session:
        for spec in specs:
            try:
                results[spec.name] = fetch_series(spec, start, end, session=session)
            except Exception as exc:  # noqa: BLE001 — isolamento deliberado por série
                logger.error(
                    "SGS %d (%s): coleta abortada, seguindo com as demais séries. Causa: %s",
                    spec.code,
                    spec.name,
                    exc,
                )

    return results


def build_session() -> requests.Session:
    """Cria uma sessão HTTP com o User-Agent do projeto.

    Returns:
        Sessão configurada, com keep-alive para reaproveitar a conexão TLS.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return session
