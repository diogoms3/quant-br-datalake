r"""CLI do quant-br-datalake: coleta, trata e exporta séries do BACEN SGS ponta a ponta.

Único módulo que conhece todas as camadas (CLAUDE.md §8). Fluxo:

    fetchers (rede) -> data/raw -> processors (limpeza + ffill) -> exporters -> data/processed

Exemplo:
    python main.py --series selic,cdi,usd --inicio 01/01/2024 --fim 30/06/2025 \\
        --formato csv,xlsx
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from config.settings import (
    CACHE_DIR,
    DAILY_RATE_UNIT,
    PROCESSED_DIR,
    RAW_DIR,
    SGS_SERIES,
    SeriesSpec,
    resolve_series,
)
from src.exporters.writers import SUPPORTED_FORMATS, export
from src.fetchers.bacen_sgs import RawRecord, build_session, fetch_many, fetch_series
from src.processors.rates import NonBusinessDayError, accumulate
from src.processors.timeseries import merge_series, process_series
from src.storage.cache import DEFAULT_REFRESH_TAIL_DAYS, RawCache
from src.utils.br_parsing import BR_DATE_FORMAT, parse_br_date
from src.utils.logger import get_logger, setup_logging

logger = get_logger("quant_br")

DEFAULT_FORMATS = "csv,json,xlsx"

#: Acima disso o nome do arquivo vira um paredão ilegível; usa-se "painel_N_series".
MAX_SERIES_IN_FILENAME = 3


def _parse_date_arg(value: str) -> date:
    """Valida um argumento de data da CLI no formato brasileiro.

    Args:
        value: Data em `dd/MM/aaaa`.

    Returns:
        A data correspondente.

    Raises:
        argparse.ArgumentTypeError: Se a data estiver fora do formato.
    """
    try:
        return parse_br_date(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _build_parser() -> argparse.ArgumentParser:
    """Monta o parser de argumentos da CLI.

    Returns:
        Parser configurado.
    """
    catalog = "\n".join(
        f"  {alias:<12} {spec.code:>6}  {spec.description} ({spec.unit})"
        for alias, spec in SGS_SERIES.items()
    )
    parser = argparse.ArgumentParser(
        prog="quant-br",
        description="Coleta resiliente de séries temporais do BACEN SGS.",
        epilog=f"Séries do catálogo (ou use o código numérico direto):\n{catalog}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--series",
        required=True,
        help="Séries separadas por vírgula. Apelidos do catálogo ou códigos SGS. "
        "Ex.: selic,cdi,433",
    )
    parser.add_argument(
        "--inicio",
        required=True,
        type=_parse_date_arg,
        help=f"Data inicial, formato {BR_DATE_FORMAT.replace('%', '')} (ex.: 01/01/2024).",
    )
    parser.add_argument(
        "--fim",
        type=_parse_date_arg,
        default=date.today(),
        help="Data final (padrão: hoje).",
    )
    parser.add_argument(
        "--formato",
        default=DEFAULT_FORMATS,
        help=f"Formatos de saída, separados por vírgula. Válidos: {','.join(SUPPORTED_FORMATS)}. "
        f"Padrão: {DEFAULT_FORMATS}",
    )
    parser.add_argument(
        "--calendario",
        default="util",
        choices=["util", "corrido", "nativo"],
        help="Calendário de saída. 'util' (padrão): dias úteis da ANBIMA — o calendário em "
        "que a série realmente existe, e o denominador da base 252. 'corrido': dia de "
        "calendário, inclui fim de semana e feriado. 'nativo': sem reamostragem, mantém a "
        "frequência da fonte (útil para IPCA/IGP-M como série mensal).",
    )
    parser.add_argument(
        "--acumular",
        action="store_true",
        help="Capitaliza as taxas diárias (Selic, CDI) sobre os dias úteis do período e "
        "acrescenta as colunas de fator acumulado e índice base 100. Exige --calendario util: "
        "compor taxa diária sobre fim de semana inventa retorno.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PROCESSED_DIR,
        help=f"Diretório de saída (padrão: {PROCESSED_DIR}).",
    )
    parser.add_argument(
        "--nome",
        default=None,
        help="Nome-base dos arquivos de saída (padrão: derivado das séries e do período).",
    )
    parser.add_argument(
        "--no-raw",
        action="store_true",
        help="Não persiste o payload bruto em data/raw/.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Ignora o cache e rebaixa o intervalo inteiro da API.",
    )
    parser.add_argument(
        "--refresh-tail",
        type=int,
        default=DEFAULT_REFRESH_TAIL_DAYS,
        metavar="DIAS",
        help="Quantos dias no fim do intervalo são sempre reconsultados na fonte, mesmo já "
        f"estando em cache (padrão: {DEFAULT_REFRESH_TAIL_DAYS}). Séries do BACEN são "
        "publicadas com atraso: sem isso, o dado que ainda não existia na coleta anterior "
        "nunca mais seria buscado.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Verbosidade dos logs (padrão: INFO).",
    )
    return parser


def _resolve_specs(raw_arg: str) -> list[SeriesSpec]:
    """Resolve o argumento `--series` numa lista de especificações.

    Args:
        raw_arg: Valor cru do argumento (ex.: `"selic,cdi,433"`).

    Returns:
        Especificações resolvidas, sem duplicatas, na ordem informada.

    Raises:
        ValueError: Se algum identificador for inválido.
    """
    specs: list[SeriesSpec] = []
    seen: set[int] = set()
    for raw_token in raw_arg.split(","):
        token = raw_token.strip()
        if not token:
            continue
        spec = resolve_series(token)
        if spec.code not in seen:
            seen.add(spec.code)
            specs.append(spec)

    if not specs:
        raise ValueError("Nenhuma série informada em --series.")
    return specs


def _persist_raw(payloads: dict[str, list[RawRecord]], start: date, end: date) -> None:
    """Salva o payload bruto em `data/raw/`, antes de qualquer transformação.

    Preservar o bruto (CLAUDE.md §5) torna todo o processamento reproduzível offline e
    permite reprocessar sem bater na API de novo.

    Args:
        payloads: Mapa `nome da série -> registros brutos`.
        start: Data inicial da coleta.
        end: Data final da coleta.
    """
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    for name, records in payloads.items():
        path = RAW_DIR / f"{name}_{start:%Y%m%d}_{end:%Y%m%d}_{stamp}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        logger.debug("Raw persistido: %s (%d registros)", path, len(records))
    logger.info("Payload bruto preservado em %s", RAW_DIR)


def _collect_with_cache(
    specs: list[SeriesSpec],
    start: date,
    end: date,
    cache: RawCache,
    refresh_tail: int,
) -> dict[str, list[RawRecord]]:
    """Coleta as séries usando o cache incremental: só o que falta vai à rede.

    Mantém o mesmo contrato de isolamento de `fetch_many` (CLAUDE.md §4): uma série que
    falha na rede não derruba as demais. Se a rede falhar mas o cache já tiver o intervalo
    inteiro, a série é servida do disco e o pipeline nem percebe a queda da API.

    Args:
        specs: Séries a coletar.
        start: Data inicial, inclusiva.
        end: Data final, inclusiva.
        cache: Cache do payload bruto.
        refresh_tail: Dias no fim do intervalo que são sempre reconsultados.

    Returns:
        Mapa `nome legível -> registros brutos`, só com as séries obtidas com sucesso.
    """
    results: dict[str, list[RawRecord]] = {}

    with build_session() as session:
        for spec in specs:
            missing = cache.missing_ranges(spec.code, start, end, refresh_tail)

            if not missing:
                logger.info(
                    "SGS %d (%s): intervalo já em cache; nenhuma chamada à rede.",
                    spec.code,
                    spec.name,
                )
            else:
                logger.info(
                    "SGS %d (%s): %d intervalo(s) a baixar — %s",
                    spec.code,
                    spec.name,
                    len(missing),
                    ", ".join(f"{a} a {b}" for a, b in missing),
                )

            try:
                for range_start, range_end in missing:
                    fetched = fetch_series(spec, range_start, range_end, session=session)
                    cache.save(spec.code, fetched, range_start, range_end)
            except Exception as exc:  # noqa: BLE001 — isolamento deliberado por série
                logger.error(
                    "SGS %d (%s): coleta abortada. Causa: %s",
                    spec.code,
                    spec.name,
                    exc,
                )
                # Se o cache já cobre o pedido, a série é entregue mesmo com a API fora do ar.
                covered = cache.coverage(spec.code)
                if not (covered and covered.start <= start and covered.end >= end):
                    continue
                logger.warning(
                    "SGS %d (%s): servindo do cache apesar da falha de rede.",
                    spec.code,
                    spec.name,
                )

            results[spec.name] = cache.load(spec.code, start, end)

    return results


def _accumulate_if_rate(frame: pd.DataFrame, spec: SeriesSpec) -> pd.DataFrame:
    """Capitaliza a série, se ela for uma taxa diária. Caso contrário, devolve inalterada.

    Só faz sentido compor o que é taxa efetiva ao dia (Selic, CDI). Capitalizar o câmbio
    (que é preço, não taxa) ou o IPCA (que é variação mensal) produziria número sem
    significado — o catálogo em `config/settings.py` diz qual é qual pela unidade.

    Args:
        frame: Série já processada, indexada por data.
        spec: Metadado da série.

    Returns:
        `DataFrame` com as colunas de acumulado, ou o original se a série não for uma
        taxa diária ou se a capitalização não for possível.
    """
    if spec.unit != DAILY_RATE_UNIT:
        logger.info(
            "Série %s (%s) não é taxa diária: --acumular não se aplica.", spec.name, spec.unit
        )
        return frame

    try:
        return accumulate(frame, spec)
    except (NonBusinessDayError, ValueError) as exc:
        logger.error("Série %s: capitalização não realizada. %s", spec.name, exc)
        return frame


def _default_basename(specs: list[SeriesSpec], start: date, end: date) -> str:
    """Deriva o nome-base dos arquivos de saída.

    Args:
        specs: Séries coletadas.
        start: Data inicial.
        end: Data final.

    Returns:
        Nome-base, sem extensão.
    """
    if len(specs) == 1:
        prefix = specs[0].name
    elif len(specs) <= MAX_SERIES_IN_FILENAME:
        prefix = "_".join(s.name for s in specs)
    else:
        prefix = f"painel_{len(specs)}_series"
    return f"{prefix}_{start:%Y%m%d}_{end:%Y%m%d}"


def run(args: argparse.Namespace) -> int:
    """Executa o pipeline ponta a ponta.

    Args:
        args: Argumentos já parseados da CLI.

    Returns:
        Código de saída: `0` sucesso total; `1` sucesso parcial (alguma série falhou);
        `2` falha total (nenhum dado obtido).
    """
    specs = _resolve_specs(args.series)
    start: date = args.inicio
    end: date = args.fim
    formats = [f.strip() for f in args.formato.split(",") if f.strip()]

    if start > end:
        logger.error("Intervalo inválido: --inicio (%s) é posterior a --fim (%s).", start, end)
        return 2

    logger.info(
        "Pipeline iniciado | %d série(s): %s | período %s a %s | calendário: %s | formatos: %s",
        len(specs),
        ", ".join(f"{s.name}({s.code})" for s in specs),
        start,
        end,
        args.calendario,
        ", ".join(formats),
    )

    # --- 1. Coleta (isolada por série: uma falha não derruba as demais) ---
    if args.no_cache:
        payloads = fetch_many(specs, start, end)
    else:
        payloads = _collect_with_cache(specs, start, end, RawCache(CACHE_DIR), args.refresh_tail)

    failed = [s.name for s in specs if s.name not in payloads]
    if failed:
        logger.error("Séries que falharam na coleta: %s", ", ".join(failed))

    if not payloads:
        logger.error("Nenhuma série coletada. Abortando.")
        return 2

    if not args.no_raw:
        _persist_raw(payloads, start, end)

    # --- 2. Processamento (parse BR, tipagem, ffill) ---
    frames = []
    exported_specs: list[SeriesSpec] = []
    for spec in specs:
        records = payloads.get(spec.name)
        if not records:
            continue
        frame = process_series(records, spec, calendar=args.calendario)
        if args.acumular:
            frame = _accumulate_if_rate(frame, spec)
        frames.append(frame)
        exported_specs.append(spec)

    panel = merge_series(frames)
    if panel.empty:
        logger.error("Painel vazio após o processamento: nada foi exportado.")
        return 2

    # --- 3. Exportação ---
    # O nome deriva só das séries que sobreviveram: um arquivo não pode anunciar no nome
    # uma série que não está lá dentro.
    basename = args.nome or _default_basename(exported_specs, start, end)
    written = export(panel, args.output_dir, basename, formats)

    if not written:
        logger.error("Nenhum arquivo foi escrito.")
        return 2

    logger.info(
        "Pipeline concluído: %d arquivo(s) em %s -> %s",
        len(written),
        args.output_dir,
        ", ".join(p.name for p in written),
    )
    return 1 if failed else 0


def main() -> int:
    """Ponto de entrada da CLI.

    Returns:
        Código de saída do processo.
    """
    parser = _build_parser()
    args = parser.parse_args()

    setup_logging(level=getattr(logging, args.log_level))

    try:
        return run(args)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        logger.warning("Interrompido pelo usuário.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
