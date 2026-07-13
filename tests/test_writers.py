"""Testes dos writers de saída: CSV, JSON, Parquet e XLSX.

O `.xlsx` é entregável de cliente (CLAUDE.md §7): não basta o arquivo existir, ele precisa
sair formatado e com o dado íntegro.
"""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from quant_br.config.settings import SeriesSpec
from quant_br.exporters.writers import (
    SUPPORTED_FORMATS,
    export,
    write_csv,
    write_json,
    write_parquet,
    write_xlsx,
)
from quant_br.processors.timeseries import process_series

CDI = SeriesSpec(12, "cdi_diario", "% a.d.", "D", "Taxa CDI efetiva diária")


@pytest.fixture
def panel() -> pd.DataFrame:
    records = [
        {"data": "08/07/2025", "valor": "0.055131"},
        {"data": "09/07/2025", "valor": "0.055131"},
    ]
    return process_series(records, CDI, calendar="util")


def test_csv_sai_com_bom_para_o_excel_br(panel: pd.DataFrame, tmp_path: Path):
    path = write_csv(panel, tmp_path / "s.csv")

    # Sem o BOM, o Excel em pt-BR lê UTF-8 como Latin-1 e exibe "Ã§" no lugar de "ç".
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")

    voltou = pd.read_csv(path, encoding="utf-8-sig", parse_dates=["data"])
    assert voltou["cdi_diario"].iloc[0] == pytest.approx(0.055131)


def test_json_tem_datas_iso_e_metadata(panel: pd.DataFrame, tmp_path: Path):
    path = write_json(panel, tmp_path / "s.json")

    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["metadata"]["linhas"] == 2
    assert payload["dados"][0]["data"] == "2025-07-08"  # ISO-8601, não dd/MM/aaaa
    assert payload["dados"][0]["cdi_diario"] == pytest.approx(0.055131)


def test_parquet_preserva_tipagem(panel: pd.DataFrame, tmp_path: Path):
    path = write_parquet(panel, tmp_path / "s.parquet")

    voltou = pd.read_parquet(path)

    assert voltou["cdi_diario"].dtype == "float64"
    assert voltou["cdi_diario_is_observed"].dtype == "bool"  # a flag não vira 1.0/0.0
    assert isinstance(voltou.index, pd.DatetimeIndex)

    # `check_index_type=False`: o pyarrow grava timestamp em resolução de milissegundos, e
    # o índice volta como datetime64[ms] em vez de [s]. As datas são idênticas — é
    # normalização de resolução do formato, não perda de dado.
    pd.testing.assert_frame_equal(voltou, panel, check_index_type=False)
    assert list(voltou.index.date) == list(panel.index.date)


def test_xlsx_sai_formatado_para_o_cliente(panel: pd.DataFrame, tmp_path: Path):
    path = write_xlsx(panel, tmp_path / "s.xlsx")

    sheet = openpyxl.load_workbook(path).active

    # Cabeçalho na primeira linha, com o nome das colunas.
    assert sheet.cell(row=1, column=1).value == "data"
    assert sheet.cell(row=1, column=2).value == "cdi_diario"

    # Feio não serve: cabeçalho estilizado, painéis congelados, data em formato BR.
    assert sheet.cell(row=1, column=1).font.bold
    assert sheet.freeze_panes == "B2"
    assert sheet.cell(row=2, column=1).number_format == "dd/mm/yyyy"

    # E o dado tem de estar íntegro.
    assert sheet.cell(row=2, column=2).value == pytest.approx(0.055131)


def test_export_grava_todos_os_formatos(panel: pd.DataFrame, tmp_path: Path):
    escritos = export(panel, tmp_path, "painel", list(SUPPORTED_FORMATS))

    assert len(escritos) == 4
    assert {p.suffix for p in escritos} == {".csv", ".json", ".parquet", ".xlsx"}
    assert all(p.exists() for p in escritos)


def test_export_cria_o_diretorio_se_nao_existir(panel: pd.DataFrame, tmp_path: Path):
    destino = tmp_path / "nao" / "existe"

    escritos = export(panel, destino, "painel", ["csv"])

    assert escritos[0].exists()


def test_export_recusa_formato_desconhecido(panel: pd.DataFrame, tmp_path: Path):
    with pytest.raises(ValueError, match="não suportado"):
        export(panel, tmp_path, "painel", ["pdf"])


def test_export_de_painel_vazio_nao_escreve_nada(tmp_path: Path):
    escritos = export(pd.DataFrame(), tmp_path, "vazio", ["csv"])

    assert escritos == []
    assert not (tmp_path / "vazio.csv").exists()


def test_falha_em_um_formato_nao_impede_os_outros(
    panel: pd.DataFrame, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Perder o .xlsx não pode custar o .parquet que já estava pronto.
    def explode(frame: pd.DataFrame, path: Path) -> Path:
        raise OSError("disco cheio")

    monkeypatch.setitem(
        __import__("quant_br.exporters.writers", fromlist=["_WRITERS"])._WRITERS, "xlsx", explode
    )

    escritos = export(panel, tmp_path, "painel", ["csv", "xlsx", "parquet"])

    assert {p.suffix for p in escritos} == {".csv", ".parquet"}
