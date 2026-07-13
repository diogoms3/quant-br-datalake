"""Coleta do arquivo consolidado de negociação da B3 (onde vive a curva de DI futuro).

Camada de rede (CLAUDE.md §8): baixa e devolve dado **bruto**. Não calcula vencimento, não
monta curva — isso é trabalho de `processors/b3_di.py`.

Contrato REAL, validado contra a fonte em produção:

    1. GET https://arquivos.b3.com.br/api/download/requestname
           ?fileName=TradeInformationConsolidated&date=AAAA-MM-DD
       -> `{"redirectUrl": "~/download?token=<token>"}`

    2. GET https://arquivos.b3.com.br/api/download/?token=<token>
       -> o CSV do pregão (~1,2 MB, todos os instrumentos do dia)

O download é em **duas etapas**: o primeiro pedido não devolve dado, devolve um token de
uso único. Ir direto ao segundo endpoint sem token não funciona.

Surpresas do formato, todas verificadas no arquivo real:

1.  **A primeira linha não é o cabeçalho**: é `Status do Arquivo: Final` (ou `Preliminar`,
    durante o pregão). Ler o CSV sem pular essa linha desalinha o arquivo inteiro.
2.  **Decimal com VÍRGULA** (`13,906`) e separador `;`. Aqui, finalmente, vale a regra
    brasileira clássica — ao contrário do SGS (ponto) e da CVM (ponto). É por isso que o
    parser do projeto decide pelo conteúdo, e não pela nacionalidade da fonte.
3.  **Dia sem pregão devolve HTTP 400** na etapa do token (fim de semana, feriado, data
    futura). É resultado esperado, não falha: não houve pregão, logo não há arquivo.
4.  **O endpoint público responde 200 com HTML de SPA** se a URL estiver ligeiramente
    errada. Valida-se o corpo, nunca só o status.

O histórico começa por volta de 2020; datas anteriores não existem no portal.
"""

from __future__ import annotations

from datetime import date
from http import HTTPStatus

import requests

from quant_br.config.settings import (
    B3_DOWNLOAD_URL,
    B3_REQUESTNAME_URL,
    HTTP_BASE_DELAY,
    HTTP_MAX_ATTEMPTS,
    HTTP_TIMEOUT,
    USER_AGENT,
)
from quant_br.utils.logger import get_logger
from quant_br.utils.retry import retry_with_backoff

logger = get_logger(__name__)

#: Nome do arquivo consolidado no portal da B3.
TRADE_INFORMATION = "TradeInformationConsolidated"

#: Marca da linha de status que precede o cabeçalho real do CSV.
STATUS_PREFIX = "Status do Arquivo"


class B3Error(RuntimeError):
    """Falha na coleta de um arquivo da B3."""


class B3NoSessionError(B3Error):
    """Não houve pregão na data (fim de semana, feriado, ou data fora do histórico)."""


class B3TransientError(B3Error):
    """Falha transitória (5xx, 429, timeout). Elegível a retry."""


@retry_with_backoff(
    max_attempts=HTTP_MAX_ATTEMPTS,
    base_delay=HTTP_BASE_DELAY,
    retry_on=(B3TransientError, requests.RequestException),
    give_up_on=(B3NoSessionError,),
)
def _request_token(day: date, session: requests.Session) -> str:
    """Primeira etapa: pede à B3 um token de download para a data.

    Args:
        day: Data do pregão.
        session: Sessão HTTP reaproveitada.

    Returns:
        O token de uso único.

    Raises:
        B3NoSessionError: Não houve pregão na data (HTTP 400 da B3).
        B3TransientError: Falha transitória — 5xx ou 429.
        RetryExhaustedError: Todas as tentativas falharam.
    """
    params = {"fileName": TRADE_INFORMATION, "date": day.isoformat()}
    response = session.get(B3_REQUESTNAME_URL, params=params, timeout=HTTP_TIMEOUT)
    status = response.status_code

    # 400: a B3 não tem arquivo para essa data. Não é erro — é ausência de pregão.
    if status == HTTPStatus.BAD_REQUEST:
        raise B3NoSessionError(
            f"B3: sem pregão em {day} (fim de semana, feriado ou fora do histórico)."
        )

    if status == HTTPStatus.TOO_MANY_REQUESTS or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise B3TransientError(f"B3 {day}: HTTP {status} — falha transitória.")

    if status != HTTPStatus.OK:
        raise B3NoSessionError(f"B3 {day}: HTTP {status} — pedido inválido.")

    try:
        payload = response.json()
    except ValueError as exc:
        raise B3NoSessionError(
            f"B3 {day}: resposta do token não é JSON "
            f"(content-type={response.headers.get('Content-Type')!r})."
        ) from exc

    redirect = str(payload.get("redirectUrl", ""))
    if "token=" not in redirect:
        raise B3NoSessionError(f"B3 {day}: resposta sem token de download: {payload}")

    return redirect.split("token=", 1)[1]


@retry_with_backoff(
    max_attempts=HTTP_MAX_ATTEMPTS,
    base_delay=HTTP_BASE_DELAY,
    retry_on=(B3TransientError, requests.RequestException),
    give_up_on=(B3NoSessionError,),
)
def _download_with_token(token: str, day: date, session: requests.Session) -> str:
    """Segunda etapa: baixa o CSV do pregão usando o token.

    Args:
        token: Token obtido na primeira etapa.
        day: Data do pregão, usada apenas em mensagens.
        session: Sessão HTTP reaproveitada.

    Returns:
        O conteúdo do CSV, já decodificado.

    Raises:
        B3NoSessionError: A resposta não é o arquivo esperado.
        B3TransientError: Falha transitória.
    """
    response = session.get(B3_DOWNLOAD_URL, params={"token": token}, timeout=HTTP_TIMEOUT)
    status = response.status_code

    if status == HTTPStatus.TOO_MANY_REQUESTS or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise B3TransientError(f"B3 {day}: HTTP {status} no download — falha transitória.")

    if status != HTTPStatus.OK:
        raise B3NoSessionError(f"B3 {day}: HTTP {status} no download.")

    # `latin-1` não falha na decodificação e preserva os bytes; o arquivo é ASCII na prática.
    text = response.content.decode("latin-1")

    # HTTP 200 não garante dado: a B3 devolve o HTML da SPA se a URL estiver errada.
    if not text.lstrip().startswith(STATUS_PREFIX):
        raise B3NoSessionError(
            f"B3 {day}: o corpo não é o CSV do pregão (não começa com {STATUS_PREFIX!r}). "
            "Sintoma típico de resposta HTML da SPA."
        )

    return text


def fetch_trading_day(day: date, session: requests.Session | None = None) -> str:
    """Baixa o arquivo consolidado de negociação de um pregão.

    Args:
        day: Data do pregão.
        session: Sessão HTTP a reaproveitar. Se omitida, uma é criada e descartada.

    Returns:
        O CSV bruto do pregão, incluindo a linha de status e o cabeçalho.

    Raises:
        B3NoSessionError: Não houve pregão na data.
        RetryExhaustedError: A B3 falhou de forma transitória em todas as tentativas.
    """
    owns_session = session is None
    session = session or build_session()

    try:
        token = _request_token(day, session)
        content = _download_with_token(token, day, session)
        logger.info("B3 %s: %.1f MB baixados.", day, len(content) / 1_048_576)
        return content
    finally:
        if owns_session:
            session.close()


def build_session() -> requests.Session:
    """Cria uma sessão HTTP com o User-Agent do projeto.

    Returns:
        Sessão configurada, com keep-alive.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session
