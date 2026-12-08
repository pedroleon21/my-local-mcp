import asyncio
import html as html_lib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server import Server
from mcp.server.sse import SseServerTransport
from mcp.types import TextContent, Tool
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from catalog import CATALOGO, CATALOG_BY_CODE

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mcp-ust")

PUBLIC_PREFIX = os.environ.get("MCP_PUBLIC_PREFIX", "").rstrip("/")
UST_DEFAULT_DEV = os.environ.get("UST_DEFAULT_DEV", "").strip()
UST_DATA_FILE = Path(os.environ.get("UST_DATA_FILE", "/app/data/ust_database.json"))

db_lock = asyncio.Lock()
app_mcp = Server("mcp-ust")

MONTH_NAMES_PT = {
    1: "janeiro",
    2: "fevereiro",
    3: "março",
    4: "abril",
    5: "maio",
    6: "junho",
    7: "julho",
    8: "agosto",
    9: "setembro",
    10: "outubro",
    11: "novembro",
    12: "dezembro",
}

ITEM_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "codigo": {
            "type": "string",
            "description": "Código do item no catálogo UST (ex: 'A.9', 'P.1', 'P.5', 'T.2', 'IM.1').",
        },
        "qty": {
            "type": "number",
            "description": "Quantidade do item (padrão: 1). Pode ser decimal (ex: 0.5, 1.5, 2).",
            "default": 1,
            "minimum": 0.01,
        },
        "description": {
            "type": "string",
            "description": "Descrição técnica da atividade executada neste item.",
        },
        "context": {
            "type": "string",
            "description": "Contexto opcional (ex: 'Backend', 'Frontend', 'Análise', 'Banco', 'Teste'). Se omitido, aplica a regra padrão do catálogo.",
        },
        "ust_unit": {
            "type": "number",
            "description": "Valor unitário de UST opcional (sobrescreve o valor do catálogo; obrigatório quando o catálogo tem UST variável como 'P.6' ou 'A.2').",
            "minimum": 0,
        },
    },
    "required": ["codigo"],
}

TOOLS_DEFINITIONS = [
    {
        "name": "list_catalog",
        "description": (
            "Lista os itens do catálogo oficial de UST com código, área, valor unitário em UST, "
            "contexto padrão e descrição. Permite filtrar por área, código ou termo de busca."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "area": {
                    "type": "string",
                    "description": "Filtrar por área (ex: 'Análise', 'Programação', 'Teste', 'Implantação').",
                },
                "codigo": {
                    "type": "string",
                    "description": "Filtrar por código exato ou prefixo (ex: 'P.1', 'DB.').",
                },
                "search": {
                    "type": "string",
                    "description": "Busca textual na descrição, área ou código.",
                },
            },
        },
    },
    {
        "name": "calculate_estimate",
        "description": (
            "Calcula deterministicamente uma estimativa de UST a partir de uma lista de itens do catálogo, "
            "aplica as regras de contexto, agrupa o resumo e gera o texto formatado em Textile para colar no Redmine "
            "(sem salvar no histórico)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": ITEM_INPUT_SCHEMA,
                    "minItems": 1,
                    "description": "Lista de itens do catálogo para calcular.",
                },
                "activity": {
                    "type": "string",
                    "description": "Atividade principal da demanda (padrão: 'Manutenção/Desenvolvimento').",
                },
                "ticket": {
                    "type": "string",
                    "description": "Número da demanda no Redmine (ex: '18366' ou '#18366').",
                },
                "dev": {
                    "type": "string",
                    "description": "Nome do desenvolvedor (usa UST_DEFAULT_DEV do .env se omitido).",
                },
            },
            "required": ["items"],
        },
    },
    {
        "name": "save_estimate",
        "description": (
            "Calcula e armazena uma nova estimativa no banco JSON persistente vinculada a uma demanda (ticket), "
            "retornando o registro salvo e o texto formatado para o Redmine."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket": {
                    "type": "string",
                    "description": "Número da demanda no Redmine (ex: '18366' ou '#18366').",
                },
                "activity": {
                    "type": "string",
                    "description": "Título / Atividade Principal da demanda.",
                },
                "items": {
                    "type": "array",
                    "items": ITEM_INPUT_SCHEMA,
                    "minItems": 1,
                    "description": "Lista de itens da estimativa.",
                },
                "dev": {
                    "type": "string",
                    "description": "Nome do desenvolvedor (usa UST_DEFAULT_DEV do .env se omitido).",
                },
                "date": {
                    "type": "string",
                    "description": "Data ISO-8601 opcional (padrão: data/hora atual em UTC).",
                },
            },
            "required": ["ticket", "activity", "items"],
        },
    },
    {
        "name": "update_estimate",
        "description": (
            "Edita uma estimativa já armazenada no banco JSON (localizando por 'id' ou por 'ticket'), "
            "recalculando os totais e retornando o registro atualizado e o texto Redmine."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": "ID numérico da estimativa no histórico.",
                },
                "ticket": {
                    "type": "string",
                    "description": "Número da demanda para localizar a estimativa (caso 'id' não seja informado).",
                },
                "new_ticket": {
                    "type": "string",
                    "description": "Novo número de ticket caso deseje alterar o ticket vinculado.",
                },
                "activity": {
                    "type": "string",
                    "description": "Nova Atividade Principal (opcional).",
                },
                "dev": {
                    "type": "string",
                    "description": "Novo nome do desenvolvedor (opcional).",
                },
                "date": {
                    "type": "string",
                    "description": "Nova data ISO-8601 (opcional).",
                },
                "items": {
                    "type": "array",
                    "items": ITEM_INPUT_SCHEMA,
                    "description": "Substitui completamente a lista de itens da estimativa (opcional).",
                },
                "add_items": {
                    "type": "array",
                    "items": ITEM_INPUT_SCHEMA,
                    "description": "Adiciona novos itens ao final da estimativa existente (opcional).",
                },
                "remove_item_indices": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": "Lista de posições (base 1, ex: [2, 3]) dos itens a remover antes de adicionar novos.",
                },
            },
        },
    },
    {
        "name": "get_estimate_history",
        "description": (
            "Consulta o histórico de estimativas armazenadas, permitindo filtrar por demanda (ticket), "
            "ID, mês (YYYY-MM), desenvolvedor ou texto na atividade."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket": {
                    "type": "string",
                    "description": "Filtrar por número da demanda Redmine (aceita '18366' ou '#18366').",
                },
                "id": {
                    "type": "integer",
                    "description": "Buscar uma estimativa específica pelo ID.",
                },
                "month": {
                    "type": "string",
                    "description": "Filtrar por mês no formato YYYY-MM (ex: '2026-08').",
                },
                "dev": {
                    "type": "string",
                    "description": "Filtrar por nome do desenvolvedor (busca parcial).",
                },
                "search": {
                    "type": "string",
                    "description": "Busca textual na atividade ou descrição dos itens.",
                },
                "include_redmine_textile": {
                    "type": "boolean",
                    "description": "Incluir o texto formatado Redmine em cada estimativa retornada (padrão: true quando filtrar por 'id' ou 'ticket', false caso contrário).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Quantidade máxima de registros retornados (1-200, padrão: 50).",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                },
            },
        },
    },
    {
        "name": "get_tracking_summary",
        "description": (
            "Gera o acompanhamento com agregadores das estimativas armazenadas: total geral, "
            "resumo por mês (YYYY-MM com lista de demandas), por desenvolvedor, por área e por código do catálogo."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "month": {
                    "type": "string",
                    "description": "Filtrar acompanhamento para um mês específico (YYYY-MM).",
                },
                "dev": {
                    "type": "string",
                    "description": "Filtrar acompanhamento por desenvolvedor (busca parcial).",
                },
                "date_from": {
                    "type": "string",
                    "description": "Data inicial YYYY-MM-DD (inclusiva).",
                },
                "date_to": {
                    "type": "string",
                    "description": "Data final YYYY-MM-DD (inclusiva).",
                },
            },
        },
    },
    {
        "name": "render_redmine_output",
        "description": "Gera a saída Textile pronta para copiar e colar no Redmine de uma estimativa já salva (por 'id' ou 'ticket').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "ID da estimativa salva."},
                "ticket": {"type": "string", "description": "Número da demanda Redmine."},
            },
        },
    },
    {
        "name": "delete_estimate",
        "description": "Remove uma estimativa do histórico persistente em JSON (localizando por 'id' ou por 'ticket').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "ID numérico da estimativa no histórico."},
                "ticket": {"type": "string", "description": "Número da demanda Redmine (caso 'id' não seja informado)."},
            },
        },
    },
    {
        "name": "export_database_json",
        "description": "Exporta o banco completo de estimativas no formato JSON compatível com backup do Estimador HTML.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "import_database_json",
        "description": "Importa registros de backup JSON (formato do Estimador HTML) fazendo merge por ID ou substituição.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "records": {
                    "type": "array",
                    "description": "Array de estimativas no formato JSON do backup.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["merge", "replace"],
                    "description": "'merge' mantém existentes e adiciona/atualiza por ID (padrão); 'replace' substitui todo o banco.",
                    "default": "merge",
                },
            },
            "required": ["records"],
        },
    },
]


def to_decimal(value: Any, field_name: str = "valor") -> Decimal:
    """Parse numeric value into a finite Decimal safely."""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as err:
        raise ValueError(f"Valor numérico inválido para '{field_name}': {value}") from err
    if not d.is_finite():
        raise ValueError(f"Valor inválido para '{field_name}': {value}")
    return d


def quantize_2(d: Decimal) -> Decimal:
    """Round Decimal to 2 decimal places using half-up."""
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def format_ust_ptbr(value: Decimal | float | int) -> str:
    """Format UST numeric value as Brazilian comma decimal with 2 places."""
    d = quantize_2(Decimal(str(value)))
    return f"{d:.2f}".replace(".", ",")


def format_qty(value: Decimal | float | int) -> str:
    """Format quantity cleanly without trailing zeroes when integer."""
    d = Decimal(str(value)).normalize()
    if d == d.to_integral_value():
        return str(int(d))
    return format(d, "f").rstrip("0").rstrip(".").replace(".", ",")


def normalize_number(d: Decimal) -> int | float:
    """Convert Decimal to int if exact integer, else rounded float."""
    q = d.normalize()
    if q == q.to_integral_value():
        return int(q)
    return float(d)


def normalize_ticket(ticket: str | None) -> str:
    """Normalize Redmine ticket identifier (strip leading '#')."""
    if not ticket:
        return "N/A"
    cleaned = str(ticket).strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:].strip()
    return cleaned or "N/A"


def now_iso_utc() -> str:
    """Return current UTC timestamp in JS-compatible ISO format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def resolve_default_context(catalog_item: dict) -> str:
    """Replicate selectCatalogItem context inference rule from Criador de estimativa.html."""
    codigo = catalog_item["codigo"]
    desc_lower = catalog_item["descricao"].lower()
    if codigo.startswith("P."):
        if "back-end" in desc_lower:
            return "Backend"
        if "front-end" in desc_lower:
            return "Frontend"
        return "Teste Unitário"
    if codigo.startswith("DB."):
        return "Banco"
    return catalog_item["area"]


def html_to_textile(html_str: str) -> str:
    """Convert Quill HTML descriptions into Redmine Textile syntax."""
    if not html_str:
        return ""
    text = html_str
    text = re.sub(r"<p><br\s*/?></p>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<p>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(?:ul|ol)>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<li>", "* ", text, flags=re.IGNORECASE)
    text = re.sub(r"</li>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<(?:strong|b)>(.*?)</(?:strong|b)>", r"*\1*", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<(?:em|i)>(.*?)</(?:em|i)>", r"_\1_", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<u>(.*?)</u>", r"+\1+", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text).replace("\xa0", " ")
    return text.strip()


def normalize_description_html(desc: str | None) -> str:
    """Ensure plain text descriptions are wrapped as <p>...</p> for HTML backup compatibility."""
    if not desc:
        return ""
    trimmed = str(desc).strip()
    if not trimmed:
        return ""
    if re.search(r"<[a-zA-Z][^>]*>", trimmed):
        return trimmed
    paragraphs = [f"<p>{html_lib.escape(line.strip())}</p>" for line in trimmed.splitlines() if line.strip()]
    return "".join(paragraphs)


def build_item_record(raw_item: dict, base_id_ms: int, idx: int) -> dict:
    """Validate a single requested item against the catalog and compute exact UST."""
    raw_code = str(raw_item.get("codigo", "")).strip().upper()
    if not raw_code:
        raise ValueError(f"Item #{idx + 1} está sem 'codigo'.")

    catalog_item = CATALOG_BY_CODE.get(raw_code)
    if not catalog_item:
        raise ValueError(
            f"Código '{raw_code}' não encontrado no catálogo UST. Use list_catalog para consultar os códigos válidos."
        )

    qty_dec = to_decimal(raw_item.get("qty", 1), "qty")
    if qty_dec <= 0:
        raise ValueError(f"Quantidade inválida para '{raw_code}': deve ser maior que zero.")

    if raw_item.get("ust_unit") is not None:
        ust_unit_dec = to_decimal(raw_item["ust_unit"], "ust_unit")
    else:
        ust_unit_dec = to_decimal(catalog_item["ust"], "ust")

    if ust_unit_dec < 0:
        raise ValueError(f"UST unitária negativa não permitida para '{raw_code}'.")

    total_dec = quantize_2(ust_unit_dec * qty_dec)
    context = str(raw_item.get("context") or "").strip() or resolve_default_context(catalog_item)
    description_html = normalize_description_html(raw_item.get("description"))

    return {
        "id": base_id_ms + idx,
        "catalogItem": dict(catalog_item),
        "context": context,
        "description": description_html,
        "ustUnit": normalize_number(quantize_2(ust_unit_dec)),
        "qty": normalize_number(qty_dec),
        "totalUst": normalize_number(total_dec),
    }


def compute_summary_groups(items: list[dict]) -> tuple[list[dict], Decimal]:
    """Group items by (context, codigo, ustUnit) and compute exact grand total."""
    groups: dict[tuple[str, str, str], dict] = {}
    grand_total = Decimal("0.00")

    for item in items:
        cat = item.get("catalogItem") or {}
        codigo = str(cat.get("codigo", ""))
        context = str(item.get("context") or cat.get("area") or "")
        ust_unit_dec = quantize_2(to_decimal(item.get("ustUnit", 0), "ustUnit"))
        qty_dec = to_decimal(item.get("qty", 1), "qty")
        item_total_dec = quantize_2(ust_unit_dec * qty_dec)
        grand_total += item_total_dec

        key = (context, codigo, str(ust_unit_dec))
        if key not in groups:
            groups[key] = {
                "context": context,
                "codigo": codigo,
                "ust_unit_dec": ust_unit_dec,
                "qty_dec": Decimal("0"),
                "total_dec": Decimal("0.00"),
            }
        groups[key]["qty_dec"] += qty_dec
        groups[key]["total_dec"] += item_total_dec

    summary_list = [
        {
            "context": g["context"],
            "codigo": g["codigo"],
            "qty": normalize_number(g["qty_dec"]),
            "ustUnit": normalize_number(g["ust_unit_dec"]),
            "totalUst": normalize_number(quantize_2(g["total_dec"])),
        }
        for g in groups.values()
    ]
    return summary_list, quantize_2(grand_total)


def render_redmine_textile(estimate: dict) -> str:
    """Render estimate in the exact Redmine Textile format produced by Criador de estimativa.html."""
    items = estimate.get("items") or []
    summary_groups, grand_total = compute_summary_groups(items)
    total_str = format_ust_ptbr(grand_total)

    dev_name = str(estimate.get("dev") or "").strip() or "NÃO INFORMADO"
    activity = str(estimate.get("activity") or "").strip() or "Manutenção/Desenvolvimento"

    lines = [
        f"*Dev:* {dev_name}",
        f"*Qtde:* {total_str}",
        f"*Atividade:* {activity}",
        "",
        "h3. Estimativas",
        "",
    ]

    for idx, item in enumerate(items, start=1):
        cat = item.get("catalogItem") or {}
        codigo = cat.get("codigo", "")
        area = cat.get("area", "")
        context = item.get("context") or area
        ust_unit_str = format_ust_ptbr(item.get("ustUnit", 0))
        desc_textile = html_to_textile(item.get("description") or "") or "Descrição..."
        lines.append(f"*{idx}) {context} — {codigo} {area} ({ust_unit_str} UST)*")
        lines.append("*Atividade:*")
        lines.append(desc_textile)
        lines.append("")

    lines.append("h3. Resumo das USTs")
    lines.append("")

    for group in summary_groups:
        qty_str = format_qty(group["qty"])
        unit_str = format_ust_ptbr(group["ustUnit"])
        sub_str = format_ust_ptbr(group["totalUst"])
        lines.append(
            f"* *{group['context']} ({group['codigo']}):* {qty_str} un × {unit_str} UST = {sub_str} UST"
        )

    lines.append("")
    lines.append(f"*Total: {total_str} UST*")
    return "\n".join(lines)


def load_database_sync() -> list[dict]:
    """Load persisted JSON estimates list."""
    if not UST_DATA_FILE.exists():
        return []
    raw = UST_DATA_FILE.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError(f"Arquivo de dados inválido em {UST_DATA_FILE}: esperado array JSON.")
    return data


def save_database_sync(records: list[dict]) -> None:
    """Persist estimates JSON atomically."""
    UST_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = UST_DATA_FILE.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(records, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, UST_DATA_FILE)


def parse_entry_datetime(entry: dict) -> datetime:
    """Parse ISO date string of an estimate entry for sorting and monthly grouping."""
    raw_date = str(entry.get("date") or "")
    try:
        if raw_date.endswith("Z"):
            return datetime.fromisoformat(raw_date[:-1] + "+00:00")
        dt = datetime.fromisoformat(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)


def collect_rule_warnings(items: list[dict]) -> list[str]:
    """Emit non-blocking Anexo VIII catalog observations and limits."""
    warnings: list[str] = []
    consultoria_total = Decimal("0.00")

    for idx, item in enumerate(items, start=1):
        cat = item.get("catalogItem") or {}
        codigo = str(cat.get("codigo") or "")
        ust_unit = to_decimal(item.get("ustUnit", 0), "ustUnit")
        qty = to_decimal(item.get("qty", 1), "qty")
        total = quantize_2(ust_unit * qty)

        if codigo.startswith("CON."):
            consultoria_total += total
        if codigo == "P.6" and ust_unit == 0:
            warnings.append(
                f"Item #{idx} (P.6): está com 0,00 UST; informe 'ust_unit' igual à UST da função/método testado, se aplicável."
            )
        if codigo == "A.2" and (ust_unit < Decimal("6") or ust_unit > Decimal("30")):
            warnings.append(
                f"Item #{idx} (A.2): catálogo prevê de 6,00 a 30,00 UST acordadas previamente."
            )
        if codigo == "P.3" and qty > 1 and ust_unit >= Decimal("2"):
            warnings.append(
                f"Item #{idx} (P.3): catálogo prevê 2,00 UST para o primeiro e 0,50 UST para os demais repetidos no mesmo sistema."
            )

    if consultoria_total > Decimal("6"):
        warnings.append(
            f"Itens de consultoria (CON.*) somam {format_ust_ptbr(consultoria_total)} UST; o Anexo VIII limita consultoria a 6,00 UST por dia."
        )
    return warnings


def find_estimate_index(records: list[dict], est_id: int | None, ticket: str | None) -> int:
    """Find a unique estimate index by ID or ticket, raising clear error if ambiguous/missing."""
    if est_id is not None:
        for idx, rec in enumerate(records):
            if int(rec.get("id", -1)) == int(est_id):
                return idx
        raise ValueError(f"Estimativa com id={est_id} não encontrada.")

    if ticket is not None:
        target = normalize_ticket(ticket)
        matches = [
            (idx, rec)
            for idx, rec in enumerate(records)
            if normalize_ticket(rec.get("ticket")) == target
        ]
        if not matches:
            raise ValueError(f"Nenhuma estimativa encontrada para a demanda '{target}'.")
        if len(matches) > 1:
            ids_info = [
                {"id": rec.get("id"), "date": rec.get("date"), "activity": rec.get("activity"), "totalUst": rec.get("totalUst")}
                for _, rec in matches
            ]
            raise ValueError(
                f"Existem {len(matches)} estimativas para a demanda '{target}'. "
                f"Informe o 'id' exato para editar/renderizar: {json.dumps(ids_info, ensure_ascii=False)}"
            )
        return matches[0][0]

    raise ValueError("Informe 'id' ou 'ticket' para localizar a estimativa.")


async def execute_tool(name: str, arguments: dict) -> str:
    """Dispatch UST MCP tools."""
    args = arguments or {}

    if name == "list_catalog":
        area_filter = str(args.get("area") or "").strip().lower()
        code_filter = str(args.get("codigo") or "").strip().lower()
        search_filter = str(args.get("search") or "").strip().lower()

        filtered = []
        for item in CATALOGO:
            if area_filter and area_filter not in item["area"].lower():
                continue
            if code_filter and not item["codigo"].lower().startswith(code_filter):
                continue
            if search_filter:
                haystack = f"{item['codigo']} {item['area']} {item['descricao']}".lower()
                if search_filter not in haystack:
                    continue
            filtered.append({**item, "default_context": resolve_default_context(item)})

        areas = list(dict.fromkeys(item["area"] for item in CATALOGO))
        return json.dumps(
            {
                "total": len(filtered),
                "areas": areas,
                "items": filtered,
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "calculate_estimate":
        raw_items = args.get("items") or []
        if not raw_items:
            raise ValueError("Informe ao menos um item em 'items'.")

        base_ms = int(time.time() * 1000)
        built_items = [build_item_record(item, base_ms, idx) for idx, item in enumerate(raw_items)]
        summary, total_dec = compute_summary_groups(built_items)
        dev_name = str(args.get("dev") or "").strip() or UST_DEFAULT_DEV or "NÃO INFORMADO"
        ticket = normalize_ticket(args.get("ticket")) if args.get("ticket") else None
        activity = str(args.get("activity") or "").strip() or "Manutenção/Desenvolvimento"

        estimate_preview = {
            "dev": dev_name,
            "ticket": ticket,
            "activity": activity,
            "totalUst": normalize_number(total_dec),
            "items": built_items,
        }
        return json.dumps(
            {
                "dev": dev_name,
                "ticket": ticket,
                "activity": activity,
                "totalUst": normalize_number(total_dec),
                "totalUstFormatted": format_ust_ptbr(total_dec),
                "summary": summary,
                "warnings": collect_rule_warnings(built_items),
                "items": built_items,
                "redmine_textile": render_redmine_textile(estimate_preview),
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "save_estimate":
        raw_items = args.get("items") or []
        if not raw_items:
            raise ValueError("Adicione itens antes de salvar.")
        activity = str(args.get("activity") or "").strip()
        if not activity:
            raise ValueError("Preencha 'activity' (Atividade Principal) antes de salvar.")

        ticket = normalize_ticket(args.get("ticket"))
        dev_name = str(args.get("dev") or "").strip() or UST_DEFAULT_DEV or "NÃO INFORMADO"
        date_str = str(args.get("date") or "").strip() or now_iso_utc()

        base_ms = int(time.time() * 1000)
        built_items = [build_item_record(item, base_ms + 1, idx) for idx, item in enumerate(raw_items)]
        summary, total_dec = compute_summary_groups(built_items)

        async with db_lock:
            records = load_database_sync()
            existing_ids = {int(r.get("id", 0)) for r in records}
            entry_id = base_ms
            while entry_id in existing_ids:
                entry_id += 1

            entry = {
                "id": entry_id,
                "date": date_str,
                "dev": dev_name,
                "ticket": ticket,
                "activity": activity,
                "totalUst": normalize_number(total_dec),
                "items": built_items,
            }
            records.append(entry)
            save_database_sync(records)

        return json.dumps(
            {
                "status": "saved",
                "estimate": entry,
                "summary": summary,
                "warnings": collect_rule_warnings(built_items),
                "redmine_textile": render_redmine_textile(entry),
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "update_estimate":
        est_id = int(args["id"]) if args.get("id") is not None else None
        lookup_ticket = args.get("ticket")

        async with db_lock:
            records = load_database_sync()
            idx = find_estimate_index(records, est_id, lookup_ticket)
            current = dict(records[idx])

            current_items = list(current.get("items") or [])
            remove_indices = set(int(i) for i in (args.get("remove_item_indices") or []))
            if remove_indices:
                current_items = [
                    it for pos, it in enumerate(current_items, start=1) if pos not in remove_indices
                ]

            base_ms = int(time.time() * 1000)
            if args.get("items") is not None:
                raw_new = args["items"]
                if not raw_new:
                    raise ValueError("'items' não pode ficar vazio ao substituir os itens.")
                current_items = [build_item_record(it, base_ms, i) for i, it in enumerate(raw_new)]
            elif args.get("add_items"):
                added = [build_item_record(it, base_ms, i) for i, it in enumerate(args["add_items"])]
                current_items.extend(added)

            if not current_items:
                raise ValueError("A estimativa não pode ficar sem itens após edição.")

            summary, total_dec = compute_summary_groups(current_items)

            if args.get("new_ticket"):
                current["ticket"] = normalize_ticket(args["new_ticket"])
            if args.get("activity") is not None:
                act = str(args["activity"]).strip()
                if not act:
                    raise ValueError("'activity' não pode ser vazio.")
                current["activity"] = act
            if args.get("dev") is not None:
                current["dev"] = str(args["dev"]).strip() or UST_DEFAULT_DEV or "NÃO INFORMADO"
            if args.get("date") is not None:
                current["date"] = str(args["date"]).strip()

            current["items"] = current_items
            current["totalUst"] = normalize_number(total_dec)
            current["updatedAt"] = now_iso_utc()

            records[idx] = current
            save_database_sync(records)

        return json.dumps(
            {
                "status": "updated",
                "estimate": current,
                "summary": summary,
                "warnings": collect_rule_warnings(current_items),
                "redmine_textile": render_redmine_textile(current),
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "get_estimate_history":
        async with db_lock:
            records = load_database_sync()

        est_id = int(args["id"]) if args.get("id") is not None else None
        ticket_filter = normalize_ticket(args["ticket"]) if args.get("ticket") else None
        month_filter = str(args.get("month") or "").strip()
        dev_filter = str(args.get("dev") or "").strip().lower()
        search_filter = str(args.get("search") or "").strip().lower()
        limit = max(1, min(200, int(args.get("limit", 50))))

        include_textile = args.get("include_redmine_textile")
        if include_textile is None:
            include_textile = (est_id is not None) or (ticket_filter is not None)

        matched = []
        for rec in sorted(records, key=parse_entry_datetime, reverse=True):
            if est_id is not None and int(rec.get("id", -1)) != est_id:
                continue
            if ticket_filter is not None and normalize_ticket(rec.get("ticket")) != ticket_filter:
                continue
            if month_filter:
                dt = parse_entry_datetime(rec)
                if f"{dt.year}-{dt.month:02d}" != month_filter:
                    continue
            if dev_filter and dev_filter not in str(rec.get("dev") or "").lower():
                continue
            if search_filter:
                items_text = " ".join(
                    f"{(it.get('catalogItem') or {}).get('codigo', '')} {it.get('context', '')} {it.get('description', '')}"
                    for it in (rec.get("items") or [])
                )
                haystack = f"{rec.get('ticket', '')} {rec.get('activity', '')} {items_text}".lower()
                if search_filter not in haystack:
                    continue

            out_rec = dict(rec)
            if include_textile:
                out_rec["redmine_textile"] = render_redmine_textile(rec)
            matched.append(out_rec)

        total_matched = len(matched)
        limited = matched[:limit]
        total_ust_matched = sum(
            (to_decimal(r.get("totalUst", 0), "totalUst") for r in matched),
            Decimal("0.00"),
        )
        return json.dumps(
            {
                "total_matched": total_matched,
                "returned": len(limited),
                "total_ust_matched": normalize_number(quantize_2(total_ust_matched)),
                "estimates": limited,
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "get_tracking_summary":
        async with db_lock:
            records = load_database_sync()

        month_filter = str(args.get("month") or "").strip()
        dev_filter = str(args.get("dev") or "").strip().lower()
        date_from = str(args.get("date_from") or "").strip()
        date_to = str(args.get("date_to") or "").strip()

        by_month: dict[str, dict] = {}
        by_dev: dict[str, dict] = {}
        by_area: dict[str, dict] = {}
        by_code: dict[str, dict] = {}
        grand_total = Decimal("0.00")
        filtered_count = 0

        for rec in sorted(records, key=parse_entry_datetime, reverse=True):
            dt = parse_entry_datetime(rec)
            ym = f"{dt.year}-{dt.month:02d}"
            ymd = f"{dt.year}-{dt.month:02d}-{dt.day:02d}"

            if month_filter and ym != month_filter:
                continue
            if dev_filter and dev_filter not in str(rec.get("dev") or "").lower():
                continue
            if date_from and ymd < date_from:
                continue
            if date_to and ymd > date_to:
                continue

            filtered_count += 1
            rec_total = quantize_2(to_decimal(rec.get("totalUst", 0), "totalUst"))
            grand_total += rec_total

            if ym not in by_month:
                by_month[ym] = {
                    "month": ym,
                    "label": f"{MONTH_NAMES_PT.get(dt.month, dt.month)} de {dt.year}",
                    "count": 0,
                    "total_dec": Decimal("0.00"),
                    "estimates": [],
                }
            by_month[ym]["count"] += 1
            by_month[ym]["total_dec"] += rec_total
            by_month[ym]["estimates"].append(
                {
                    "id": rec.get("id"),
                    "date": rec.get("date"),
                    "ticket": rec.get("ticket"),
                    "activity": rec.get("activity"),
                    "dev": rec.get("dev"),
                    "totalUst": normalize_number(rec_total),
                }
            )

            dev_name = str(rec.get("dev") or "NÃO INFORMADO")
            if dev_name not in by_dev:
                by_dev[dev_name] = {"dev": dev_name, "count": 0, "total_dec": Decimal("0.00")}
            by_dev[dev_name]["count"] += 1
            by_dev[dev_name]["total_dec"] += rec_total

            for item in rec.get("items") or []:
                cat = item.get("catalogItem") or {}
                area = str(cat.get("area") or item.get("context") or "Outros")
                code = str(cat.get("codigo") or "?")
                item_qty = to_decimal(item.get("qty", 1), "qty")
                item_total = quantize_2(to_decimal(item.get("totalUst", 0), "totalUst"))

                if area not in by_area:
                    by_area[area] = {
                        "area": area,
                        "item_count": 0,
                        "qty_dec": Decimal("0"),
                        "total_dec": Decimal("0.00"),
                    }
                by_area[area]["item_count"] += 1
                by_area[area]["qty_dec"] += item_qty
                by_area[area]["total_dec"] += item_total

                if code not in by_code:
                    by_code[code] = {
                        "codigo": code,
                        "area": area,
                        "item_count": 0,
                        "qty_dec": Decimal("0"),
                        "total_dec": Decimal("0.00"),
                    }
                by_code[code]["item_count"] += 1
                by_code[code]["qty_dec"] += item_qty
                by_code[code]["total_dec"] += item_total

        months_out = [
            {
                "month": m["month"],
                "label": m["label"],
                "count": m["count"],
                "totalUst": normalize_number(quantize_2(m["total_dec"])),
                "estimates": m["estimates"],
            }
            for _, m in sorted(by_month.items(), reverse=True)
        ]
        devs_out = [
            {
                "dev": d["dev"],
                "count": d["count"],
                "totalUst": normalize_number(quantize_2(d["total_dec"])),
            }
            for d in sorted(by_dev.values(), key=lambda x: x["total_dec"], reverse=True)
        ]
        areas_out = [
            {
                "area": a["area"],
                "item_count": a["item_count"],
                "total_qty": normalize_number(a["qty_dec"]),
                "totalUst": normalize_number(quantize_2(a["total_dec"])),
            }
            for a in sorted(by_area.values(), key=lambda x: x["total_dec"], reverse=True)
        ]
        codes_out = [
            {
                "codigo": c["codigo"],
                "area": c["area"],
                "item_count": c["item_count"],
                "total_qty": normalize_number(c["qty_dec"]),
                "totalUst": normalize_number(quantize_2(c["total_dec"])),
            }
            for c in sorted(by_code.values(), key=lambda x: x["total_dec"], reverse=True)
        ]

        return json.dumps(
            {
                "total_estimates": filtered_count,
                "totalUst": normalize_number(quantize_2(grand_total)),
                "totalUstFormatted": format_ust_ptbr(grand_total),
                "by_month": months_out,
                "by_dev": devs_out,
                "by_area": areas_out,
                "by_catalog_code": codes_out,
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "render_redmine_output":
        est_id = int(args["id"]) if args.get("id") is not None else None
        ticket = args.get("ticket")
        async with db_lock:
            records = load_database_sync()
            idx = find_estimate_index(records, est_id, ticket)
            entry = records[idx]
        return json.dumps(
            {
                "id": entry.get("id"),
                "ticket": entry.get("ticket"),
                "activity": entry.get("activity"),
                "totalUst": entry.get("totalUst"),
                "redmine_textile": render_redmine_textile(entry),
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "delete_estimate":
        est_id = int(args["id"]) if args.get("id") is not None else None
        ticket = args.get("ticket")
        async with db_lock:
            records = load_database_sync()
            idx = find_estimate_index(records, est_id, ticket)
            removed = records.pop(idx)
            save_database_sync(records)
        return json.dumps(
            {
                "status": "deleted",
                "deleted_estimate": {
                    "id": removed.get("id"),
                    "ticket": removed.get("ticket"),
                    "activity": removed.get("activity"),
                    "totalUst": removed.get("totalUst"),
                },
                "remaining": len(records),
            },
            indent=2,
            ensure_ascii=False,
        )

    if name == "export_database_json":
        async with db_lock:
            records = load_database_sync()
        return json.dumps(records, indent=2, ensure_ascii=False)

    if name == "import_database_json":
        incoming = args.get("records")
        if not isinstance(incoming, list):
            raise ValueError("'records' deve ser um array JSON de estimativas.")
        mode = str(args.get("mode") or "merge").strip().lower()
        if mode not in {"merge", "replace"}:
            raise ValueError("'mode' deve ser 'merge' ou 'replace'.")

        async with db_lock:
            current = [] if mode == "replace" else load_database_sync()
            by_id = {int(r["id"]): r for r in current if "id" in r}
            imported = 0
            for rec in incoming:
                if not isinstance(rec, dict) or "items" not in rec:
                    continue
                rec_id = int(rec.get("id") or int(time.time() * 1000))
                rec_copy = dict(rec)
                rec_copy["id"] = rec_id
                _, total_dec = compute_summary_groups(rec_copy.get("items") or [])
                rec_copy["totalUst"] = normalize_number(total_dec)
                by_id[rec_id] = rec_copy
                imported += 1

            merged = sorted(by_id.values(), key=parse_entry_datetime)
            save_database_sync(merged)

        return json.dumps(
            {
                "status": "imported",
                "mode": mode,
                "imported_count": imported,
                "total_records": len(merged),
            },
            indent=2,
            ensure_ascii=False,
        )

    raise ValueError(f"Unknown tool: {name}")


@app_mcp.list_tools()
async def list_tools() -> list[Tool]:
    return [Tool(**t) for t in TOOLS_DEFINITIONS]


@app_mcp.call_tool()
async def call_tool(name: str, arguments: dict):
    output = await execute_tool(name, arguments or {})
    return [TextContent(type="text", text=output)]


sse = SseServerTransport(f"{PUBLIC_PREFIX}/messages/")


async def handle_sse(request: Request):
    async with sse.connect_sse(
        request.scope, request.receive, request._send
    ) as (read_stream, write_stream):
        await app_mcp.run(
            read_stream,
            write_stream,
            app_mcp.create_initialization_options(),
        )


async def handle_messages(request: Request):
    await sse.handle_post_message(request.scope, request.receive, request._send)


async def handle_jsonrpc(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {"code": -32700, "message": "Parse error"},
                "id": None,
            },
            status_code=400,
        )

    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    logger.info("JSON-RPC method: %s, id: %s", method, req_id)

    if method == "initialize":
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "mcp-ust", "version": "1.0.0"},
                },
            }
        )
    if method == "notifications/initialized":
        return Response(status_code=204)
    if method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})
    if method == "tools/list":
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": TOOLS_DEFINITIONS},
            }
        )
    if method == "tools/call":
        tool_name = params.get("name")
        args = params.get("arguments") or {}
        try:
            output = await execute_tool(tool_name, args)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": output}],
                        "isError": False,
                    },
                }
            )
        except ValueError as err:
            if str(err).startswith("Unknown tool:"):
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": str(err)},
                    },
                    status_code=400,
                )
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(err)}],
                        "isError": True,
                    },
                }
            )
        except Exception as err:
            logger.exception("Error calling tool %s", tool_name)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(err)}],
                        "isError": True,
                    },
                }
            )

    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        },
        status_code=400,
    )


async def root_handler(request: Request):
    if request.method == "POST":
        return await handle_jsonrpc(request)

    accept = request.headers.get("accept", "")
    if "text/event-stream" in accept:
        return await handle_sse(request)

    prefix = PUBLIC_PREFIX or ""
    record_count = len(load_database_sync()) if UST_DATA_FILE.exists() else 0
    return JSONResponse(
        {
            "name": "mcp-ust",
            "status": "ok",
            "default_dev": UST_DEFAULT_DEV or None,
            "catalog_items": len(CATALOGO),
            "stored_estimates": record_count,
            "endpoints": {
                "http_mcp": f"{prefix}/",
                "streamable_http": f"{prefix}/mcp",
                "sse": f"{prefix}/sse",
                "messages": f"{prefix}/messages/",
                "health": f"{prefix}/healthz",
            },
            "tools": [t["name"] for t in TOOLS_DEFINITIONS],
        }
    )


async def healthz(request: Request):
    record_count = len(load_database_sync()) if UST_DATA_FILE.exists() else 0
    return JSONResponse(
        {
            "status": "ok",
            "service": "mcp-ust",
            "default_dev": UST_DEFAULT_DEV or None,
            "catalog_items": len(CATALOGO),
            "stored_estimates": record_count,
        }
    )


middleware = [
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
    )
]

starlette_app = Starlette(
    middleware=middleware,
    routes=[
        Route("/", endpoint=root_handler, methods=["GET", "POST", "OPTIONS"]),
        Route("/mcp", endpoint=root_handler, methods=["GET", "POST", "OPTIONS"]),
        Route("/healthz", endpoint=healthz, methods=["GET"]),
        Route("/sse", endpoint=handle_sse, methods=["GET"]),
        Route("/messages/", endpoint=handle_messages, methods=["POST", "OPTIONS"]),
    ],
)

if __name__ == "__main__":
    port = int(os.environ.get("MCP_HTTP_PORT", "8000"))
    uvicorn.run(starlette_app, host="0.0.0.0", port=port)
