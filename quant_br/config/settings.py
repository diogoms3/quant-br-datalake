"""Configuração central: paths, parâmetros de rede e catálogo de séries.

Camada sem lógica de negócio (CLAUDE.md §8): só constantes e um catálogo tipado.

Os códigos do catálogo do SGS foram todos validados contra a API real.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

#: Onde o pacote escreve dado (cache, bruto, saídas).
#:
#: **Nunca** derivado da localização do pacote: instalado como biblioteca, isso escreveria
#: dentro do `site-packages` — um diretório que pode ser somente-leitura, é apagado a cada
#: reinstalação e é compartilhado entre projetos. O padrão é `./data` no diretório de
#: trabalho de quem chama, e `QBR_DATA_DIR` sobrescreve. Assim cada projeto que usa a
#: biblioteca tem o seu próprio lago, e um cron pode apontar todos para um volume comum.
DATA_DIR: Final[Path] = Path(os.getenv("QBR_DATA_DIR", "data")).resolve()
RAW_DIR: Final[Path] = DATA_DIR / "raw"
PROCESSED_DIR: Final[Path] = DATA_DIR / "processed"
LOG_DIR: Final[Path] = DATA_DIR / "logs"

#: Cache incremental do payload bruto. Sem ele, um cron diário que acompanha séries desde
#: 2010 rebaixa 15 anos de histórico toda madrugada para achar uma linha nova.
CACHE_DIR: Final[Path] = DATA_DIR / "cache"

#: Calendário de feriados bancários da ANBIMA. Vive **dentro do pacote** (e não em `data/`,
#: que é ignorado pelo git e não viaja no wheel) porque é dado de referência: sem ele, todo
#: cálculo em dias úteis — base 252, a convenção de CDI e Selic — quebra.
CALENDAR_DIR: Final[Path] = Path(__file__).resolve().parent / "calendars"
ANBIMA_HOLIDAYS_FILE: Final[Path] = CALENDAR_DIR / "feriados_anbima.xlsx"

#: Base de dias úteis por ano: a convenção brasileira para anualizar taxas diárias.
BUSINESS_DAYS_PER_YEAR: Final[int] = 252

#: Unidade que marca uma série como taxa efetiva ao dia (Selic, CDI) — a única espécie que
#: faz sentido capitalizar. Câmbio é preço; IPCA é variação mensal. Compor qualquer um dos
#: dois produziria um número sem significado.
DAILY_RATE_UNIT: Final[str] = "% a.d."

# ---------------------------------------------------------------------------
# Rede (CLAUDE.md §4: timeout e retry não são opcionais)
# ---------------------------------------------------------------------------
BACEN_SGS_BASE_URL: Final[str] = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{codigo}/dados"

#: Informes diários de fundos da CVM: um ZIP por mês, com todos os fundos.
CVM_INF_DIARIO_URL: Final[str] = (
    "https://dados.cvm.gov.br/dados/FI/DOC/INF_DIARIO/DADOS/inf_diario_fi_{ano}{mes:02d}.zip"
)

#: Arquivo consolidado de negociação da B3 — o download é em duas etapas: pede-se um token
#: e só então se baixa o arquivo.
B3_REQUESTNAME_URL: Final[str] = "https://arquivos.b3.com.br/api/download/requestname"
B3_DOWNLOAD_URL: Final[str] = "https://arquivos.b3.com.br/api/download/"

#: (connect, read). O BACEN é lento sob carga: read generoso, connect curto.
HTTP_TIMEOUT: Final[tuple[float, float]] = (
    float(os.getenv("QBR_CONNECT_TIMEOUT", "5")),
    float(os.getenv("QBR_READ_TIMEOUT", "30")),
)
HTTP_MAX_ATTEMPTS: Final[int] = int(os.getenv("QBR_MAX_ATTEMPTS", "4"))
HTTP_BASE_DELAY: Final[float] = float(os.getenv("QBR_BASE_DELAY", "1.0"))
USER_AGENT: Final[str] = "quant-br-datalake/0.1 (+https://github.com/)"

#: O SGS rejeita janelas muito longas em algumas séries diárias (limite ~10 anos).
SGS_MAX_WINDOW_DAYS: Final[int] = 3650

# ---------------------------------------------------------------------------
# Catálogo de séries
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SeriesSpec:
    """Metadado de uma série temporal do SGS.

    Attributes:
        code: Código numérico da série no SGS.
        name: Nome legível, usado como nome da coluna e do arquivo de saída.
        unit: Unidade do valor (`% a.d.`, `% a.a.`, `BRL`, `índice`, ...).
        frequency: Frequência nativa de publicação (`D`, `M`, `A`).
        description: Descrição de negócio da série.
    """

    code: int
    name: str
    unit: str
    frequency: str
    description: str


#: Séries de referência. Chave = apelido usado na CLI (`--series selic,cdi,ipca`).
SGS_SERIES: Final[dict[str, SeriesSpec]] = {
    "selic": SeriesSpec(11, "selic_diaria", "% a.d.", "D", "Taxa Selic efetiva diária"),
    "selic_meta": SeriesSpec(432, "selic_meta", "% a.a.", "D", "Meta Selic definida pelo Copom"),
    "selic_252": SeriesSpec(1178, "selic_anual_252", "% a.a.", "D", "Selic anualizada base 252"),
    "cdi": SeriesSpec(12, "cdi_diario", "% a.d.", "D", "Taxa CDI efetiva diária"),
    "cdi_252": SeriesSpec(4389, "cdi_anual_252", "% a.a.", "D", "CDI anualizado base 252"),
    "usd": SeriesSpec(1, "usd_brl", "BRL", "D", "Câmbio livre USD/BRL — venda (PTAX)"),
    "eur": SeriesSpec(21619, "eur_brl", "BRL", "D", "Câmbio livre EUR/BRL — venda"),
    "ipca": SeriesSpec(433, "ipca_mensal", "% a.m.", "M", "IPCA — variação mensal"),
    "igpm": SeriesSpec(189, "igpm_mensal", "% a.m.", "M", "IGP-M — variação mensal"),
    "poupanca": SeriesSpec(195, "poupanca_mensal", "% a.m.", "M", "Rendimento da poupança"),
}


def resolve_series(identifier: str) -> SeriesSpec:
    """Resolve um apelido (`"cdi"`) ou código numérico (`"12"`) para um `SeriesSpec`.

    Códigos numéricos fora do catálogo são aceitos: o SGS tem milhares de séries e o
    catálogo é conveniência, não uma allowlist.

    Args:
        identifier: Apelido do catálogo ou código numérico do SGS.

    Returns:
        O `SeriesSpec` correspondente. Códigos desconhecidos recebem metadado genérico.

    Raises:
        ValueError: Se o identificador não for nem apelido conhecido nem código numérico.
    """
    key = identifier.strip().lower()
    if key in SGS_SERIES:
        return SGS_SERIES[key]

    if key.isdigit():
        code = int(key)
        for spec in SGS_SERIES.values():
            if spec.code == code:
                return spec
        return SeriesSpec(code, f"sgs_{code}", "desconhecida", "D", f"Série SGS {code}")

    known = ", ".join(sorted(SGS_SERIES))
    raise ValueError(f"Série desconhecida: {identifier!r}. Apelidos válidos: {known}.")
