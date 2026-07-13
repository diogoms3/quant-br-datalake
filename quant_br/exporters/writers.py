"""Writers de saída: CSV, JSON, Parquet e XLSX.

Camada de escrita (CLAUDE.md §8): recebe `DataFrame` já tratado e persiste. Não transforma
dado — se um writer precisar "ajeitar" algo, o processor é que está incompleto.

Cada formato serve a um consumidor diferente (CLAUDE.md §7):
    csv     -> integração com sistemas; `utf-8-sig` para o Excel BR não quebrar acento.
    json    -> APIs e front-end; datas em ISO-8601.
    parquet -> volume e analytics; tipagem preservada, compressão snappy.
    xlsx    -> **cliente de negócio**; formatado, não é dump cru.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from quant_br.utils.logger import get_logger

logger = get_logger(__name__)

#: Formatos suportados pela CLI.
SUPPORTED_FORMATS: tuple[str, ...] = ("csv", "json", "parquet", "xlsx")

#: BOM: sem ele o Excel em pt-BR lê UTF-8 como Latin-1 e exibe "Ã§" no lugar de "ç".
_CSV_ENCODING = "utf-8-sig"


def _prepare_dir(path: Path) -> None:
    """Garante que o diretório de destino existe.

    Args:
        path: Caminho do arquivo a ser escrito.
    """
    path.parent.mkdir(parents=True, exist_ok=True)


def write_csv(frame: pd.DataFrame, path: Path) -> Path:
    """Escreve o painel em CSV.

    Args:
        frame: Painel tratado, indexado por data.
        path: Caminho do arquivo `.csv` de destino.

    Returns:
        O caminho escrito.
    """
    _prepare_dir(path)
    frame.to_csv(path, index=True, encoding=_CSV_ENCODING, date_format="%Y-%m-%d")
    logger.info("CSV escrito: %s (%d linhas)", path, len(frame))
    return path


def write_json(frame: pd.DataFrame, path: Path) -> Path:
    """Escreve o painel em JSON, orientado a registros, com datas ISO-8601.

    Args:
        frame: Painel tratado, indexado por data.
        path: Caminho do arquivo `.json` de destino.

    Returns:
        O caminho escrito.
    """
    _prepare_dir(path)

    export = frame.reset_index()
    export["data"] = export["data"].dt.strftime("%Y-%m-%d")

    # `NaN` não é JSON válido; vira `null`, que é o correto para "sem observação".
    records = json.loads(export.to_json(orient="records", date_format="iso"))
    payload = {
        "metadata": {
            "gerado_em": datetime.now(UTC).isoformat(),
            "linhas": len(frame),
            "series": list(frame.columns),
        },
        "dados": records,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("JSON escrito: %s (%d registros)", path, len(records))
    return path


def write_parquet(frame: pd.DataFrame, path: Path) -> Path:
    """Escreve o painel em Parquet com compressão snappy.

    Args:
        frame: Painel tratado, indexado por data.
        path: Caminho do arquivo `.parquet` de destino.

    Returns:
        O caminho escrito.
    """
    _prepare_dir(path)
    frame.to_parquet(path, engine="pyarrow", compression="snappy", index=True)
    logger.info("Parquet escrito: %s (%d linhas)", path, len(frame))
    return path


def write_xlsx(frame: pd.DataFrame, path: Path, sheet_name: str = "series") -> Path:
    """Escreve o painel em Excel formatado para consumo de cliente de negócio.

    Não é dump cru: aplica cabeçalho estilizado, congelamento da primeira linha/coluna,
    largura de coluna, data em `dd/mm/aaaa` e número com 6 casas (o separador decimal
    segue a configuração regional de quem abre — em pt-BR sai com vírgula).

    Args:
        frame: Painel tratado, indexado por data.
        path: Caminho do arquivo `.xlsx` de destino.
        sheet_name: Nome da aba.

    Returns:
        O caminho escrito.
    """
    _prepare_dir(path)
    export = frame.reset_index()

    with pd.ExcelWriter(path, engine="xlsxwriter", datetime_format="dd/mm/yyyy") as writer:
        export.to_excel(writer, sheet_name=sheet_name, index=False, startrow=1, header=False)

        book = writer.book
        sheet = writer.sheets[sheet_name]

        header_fmt = book.add_format(
            {
                "bold": True,
                "font_color": "#FFFFFF",
                "bg_color": "#1F3864",
                "border": 1,
                "align": "center",
                "valign": "vcenter",
                "text_wrap": True,
            }
        )
        date_fmt = book.add_format({"num_format": "dd/mm/yyyy", "align": "center"})
        number_fmt = book.add_format({"num_format": "#,##0.000000"})
        flag_fmt = book.add_format({"align": "center"})

        for col_idx, col_name in enumerate(export.columns):
            sheet.write(0, col_idx, str(col_name), header_fmt)

        sheet.set_column(0, 0, 14, date_fmt)

        # A coluna `_is_observed` é booleana: formato de 6 casas decimais a mostraria como
        # "1,000000" / "0,000000". Cada coluna recebe o formato do seu tipo.
        for col_idx, col_name in enumerate(export.columns[1:], start=1):
            is_flag = export[col_name].dtype == "bool"
            width = max(14, len(str(col_name)) + 2)
            sheet.set_column(col_idx, col_idx, width, flag_fmt if is_flag else number_fmt)

        sheet.freeze_panes(1, 1)
        sheet.autofilter(0, 0, len(export), len(export.columns) - 1)

    logger.info("XLSX escrito: %s (%d linhas)", path, len(frame))
    return path


#: Despacho formato -> writer.
_WRITERS: dict[str, Callable[[pd.DataFrame, Path], Path]] = {
    "csv": write_csv,
    "json": write_json,
    "parquet": write_parquet,
    "xlsx": write_xlsx,
}


def export(
    frame: pd.DataFrame,
    output_dir: Path,
    basename: str,
    formats: list[str],
) -> list[Path]:
    """Exporta o painel nos formatos pedidos.

    Uma falha num formato não impede os demais: o erro é logado e a exportação segue —
    perder o `.xlsx` não pode custar o `.parquet` que já estava pronto.

    Args:
        frame: Painel tratado, indexado por data.
        output_dir: Diretório de destino (criado se não existir).
        basename: Nome do arquivo, sem extensão.
        formats: Formatos desejados, entre `SUPPORTED_FORMATS`.

    Returns:
        Caminhos efetivamente escritos.

    Raises:
        ValueError: Se algum formato pedido não for suportado.
    """
    unknown = set(formats) - set(SUPPORTED_FORMATS)
    if unknown:
        raise ValueError(
            f"Formato(s) não suportado(s): {sorted(unknown)}. "
            f"Válidos: {list(SUPPORTED_FORMATS)}."
        )

    if frame.empty:
        logger.warning("Painel vazio: nada a exportar em %s.", basename)
        return []

    written: list[Path] = []
    for fmt in formats:
        path = output_dir / f"{basename}.{fmt}"
        try:
            written.append(_WRITERS[fmt](frame, path))
        except Exception as exc:  # noqa: BLE001 — um formato não derruba os outros
            logger.error("Falha ao exportar %s em %s: %s", basename, fmt, exc)

    return written
