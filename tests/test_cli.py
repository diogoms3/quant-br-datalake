"""Testes da CLI: parsing de argumentos e pipeline ponta a ponta, com a rede mockada."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pytest
import responses

from quant_br.cli import _build_parser, _default_basename, _resolve_specs, run

URL_CDI = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.12/dados"
URL_CVM = "https://dados.cvm.gov.br/dados/FI/DOC/INF_DIARIO/DADOS/inf_diario_fi_202506.zip"

CDI_PAYLOAD = [
    {"data": "08/07/2025", "valor": "1.0"},
    {"data": "09/07/2025", "valor": "1.0"},
]

CSV_CVM = (
    "TP_FUNDO_CLASSE;CNPJ_FUNDO_CLASSE;ID_SUBCLASSE;DT_COMPTC;VL_TOTAL;VL_QUOTA;"
    "VL_PATRIM_LIQ;CAPTC_DIA;RESG_DIA;NR_COTST\n"
    "CLASSES - FIF;00.017.024/0001-53;;2025-06-02;100.0;10.000000;100.0;0.0;0.0;1\n"
    "CLASSES - FIF;00.017.024/0001-53;;2025-06-03;110.0;11.000000;110.0;0.0;0.0;1\n"
)

EXIT_OK = 0
EXIT_FALHA = 2


@pytest.fixture(autouse=True)
def _isola_o_disco(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nenhum teste escreve no data/ do repositório."""
    monkeypatch.setattr("quant_br.cli.CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr("quant_br.cli.RAW_DIR", tmp_path / "raw")


def _zip_cvm() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("inf_diario_fi_202506.csv", CSV_CVM.encode("latin-1"))
    return buffer.getvalue()


# --- parsing de argumentos -------------------------------------------------


def test_a_fonte_e_obrigatoria():
    with pytest.raises(SystemExit):
        _build_parser().parse_args([])


def test_subcomando_bacen():
    args = _build_parser().parse_args(["bacen", "--series", "cdi", "--inicio", "01/01/2025"])

    assert args.fonte == "bacen"
    assert args.inicio == date(2025, 1, 1)
    assert args.calendario == "util"  # dia útil é o padrão


def test_subcomando_cvm():
    args = _build_parser().parse_args(
        ["cvm", "--cnpj", "00.017.024/0001-53", "--inicio", "01/06/2025"]
    )

    assert args.fonte == "cvm"
    assert args.cnpj == "00.017.024/0001-53"


def test_data_fora_do_formato_br_e_rejeitada():
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["bacen", "--series", "cdi", "--inicio", "2025-01-01"])


def test_resolve_specs_aceita_apelido_e_codigo():
    specs = _resolve_specs("cdi,11,cdi")  # duplicata é ignorada

    assert [s.code for s in specs] == [12, 11]


def test_default_basename_muitas_series():
    specs = _resolve_specs("cdi,selic,usd,ipca")

    nome = _default_basename(specs, date(2025, 1, 1), date(2025, 6, 30))

    assert nome == "painel_4_series_20250101_20250630"


# --- pipeline ponta a ponta ------------------------------------------------


@responses.activate
def test_bacen_ponta_a_ponta(tmp_path: Path):
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    args = _build_parser().parse_args(
        [
            "bacen",
            "--series",
            "cdi",
            "--inicio",
            "08/07/2025",
            "--fim",
            "09/07/2025",
            "--formato",
            "csv",
            "--output-dir",
            str(tmp_path),
            "--acumular",
        ]
    )

    assert run(args) == EXIT_OK

    saida = list(tmp_path.glob("*.csv"))
    assert len(saida) == 1
    conteudo = saida[0].read_text(encoding="utf-8-sig")
    assert "cdi_diario_indice_100" in conteudo


@responses.activate
def test_cvm_ponta_a_ponta(tmp_path: Path):
    responses.add(responses.GET, URL_CVM, body=_zip_cvm(), status=200)

    args = _build_parser().parse_args(
        [
            "cvm",
            "--cnpj",
            "00.017.024/0001-53",
            "--inicio",
            "02/06/2025",
            "--fim",
            "03/06/2025",
            "--formato",
            "csv",
            "--output-dir",
            str(tmp_path),
        ]
    )

    assert run(args) == EXIT_OK
    assert list(tmp_path.glob("*.csv"))


@responses.activate
def test_serie_que_falha_derruba_so_ela_e_o_exit_code_vira_1(tmp_path: Path):
    # A Selic morre com 200+HTML; o CDI sobrevive. Exit 1 = sucesso parcial.
    responses.add(
        responses.GET,
        "https://api.bcb.gov.br/dados/serie/bcdata.sgs.11/dados",
        body="<html>erro</html>",
        status=200,
        content_type="text/html",
    )
    responses.add(responses.GET, URL_CDI, json=CDI_PAYLOAD, status=200)

    args = _build_parser().parse_args(
        [
            "bacen",
            "--series",
            "selic,cdi",
            "--inicio",
            "08/07/2025",
            "--fim",
            "09/07/2025",
            "--formato",
            "csv",
            "--output-dir",
            str(tmp_path),
        ]
    )

    assert run(args) == 1  # parcial: perdeu uma série, entregou a outra
    assert list(tmp_path.glob("*.csv"))


def test_intervalo_invertido_devolve_exit_2(tmp_path: Path):
    args = _build_parser().parse_args(
        [
            "bacen",
            "--series",
            "cdi",
            "--inicio",
            "09/07/2025",
            "--fim",
            "08/07/2025",
            "--output-dir",
            str(tmp_path),
        ]
    )

    assert run(args) == EXIT_FALHA


def test_cnpj_invalido_devolve_exit_2(tmp_path: Path):
    args = _build_parser().parse_args(
        ["cvm", "--cnpj", "123", "--inicio", "02/06/2025", "--output-dir", str(tmp_path)]
    )

    assert run(args) == EXIT_FALHA
