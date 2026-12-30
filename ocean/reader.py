"""Hojas de un Excel marítimo como filas `{encabezado: texto}`.

Diferencia con TariffsUpload (SheetJS con `raw: false`): openpyxl entrega el valor real de la celda.
Un número con separador de miles ("1,925") llega como 1925 y una fecha como fecha, así que no hace
falta el parche de miles ni adivinar el formato de fecha de cada celda: las fechas salen en ISO.

Fila de encabezados: la primera (de las 10 primeras) con al menos 3 celdas con valor. Encabezados
repetidos se desambiguan con la letra de la columna ("Code", "Code (col E)"…): los exports de ONE
traen tres columnas "Code" (origen, vía, destino) y sin esto la última pisaba a las otras.

Rate Output de Maersk: cada tarifa es un bloque (fila BAS + una fila por recargo). Se aplana a una
fila por tarifa, con los recargos como tabla HTML en Comments y columnas internas `MFEE_*` con los
montos de VP1/PSE/OCE por contenedor (ver `extract.MAERSK_FEE_RULES`).

Cotización de Hapag (hoja "Detail", una fila por cargo): se aplana en `ocean/hapag.py`.
"""
import io
import re
from datetime import date, datetime
from pathlib import Path

import openpyxl

from . import hapag

EXCEL_SUFFIXES = (".xlsx", ".xlsm")
HEADER_SCAN = 10
SAMPLE_ROWS = 5
DISTINCT_CAP = 100

MAERSK_FEE_PREFIX = "MFEE_"
MAERSK_SHEET = "Tariffs"
_MAERSK_SCAN = 40
_MAERSK_GROUPS = {
    "20dry": ("20", "20 DRY"),
    "40dry": ("40", "40 DRY"),
    "40hdry": ("40hc", "40HC"),
    "45hdry": ("45", "45HC"),
}
MAERSK_FEE_CODES = ("VP1", "PSE", "OCE")
_FEE_SUFFIX = {"20": "A", "40": "B", "40hc": "C", "45": "D"}  # neutro: "_20" se detectaría como costo


class ExcelError(ValueError):
    pass


def maersk_fee_header(code: str, container_key: str) -> str:
    return f"{MAERSK_FEE_PREFIX}{code}_{_FEE_SUFFIX[container_key]}"


def col_ref(i: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    ref = ""
    n = i
    while True:
        ref = chr(65 + n % 26) + ref
        n = n // 26 - 1
        if n < 0:
            return ref


def cell_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return f"{v:.10g}"
    return str(v).strip()


def dedupe_headers(raw: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i, h in enumerate(raw):
        base = h.strip() if h and h.strip() else f"Col_{i + 1}"
        count = seen.get(base, 0)
        seen[base] = count + 1
        out.append(base if count == 0 else f"{base} (col {col_ref(i)})")
    return out


def _grid(ws) -> list[list[str]]:
    rows = [[cell_text(c) for c in r] for r in ws.iter_rows(values_only=True)]
    while rows and not any(rows[-1]):
        rows.pop()
    return rows


def _header_index(grid: list[list[str]]) -> int:
    for i, r in enumerate(grid[:HEADER_SCAN]):
        if sum(1 for c in r if c) >= 3:
            return i
    return 0


_SUB_LABELS = {"code", "description", "desc", "desc.", "name", "term", "transmode", "prefix", "type", "y/n",
               "from", "to", "port", "city", "country"}
_SUB_CONTAINER = re.compile(r"^(20|40|45)(\s?'|\s?(gp|dc|dv|st|std|hc|hq|rf|rh|nor|fr))?$", re.I)


def _sub_header(top: list[str], sub: list[str]) -> bool:
    """¿La fila de abajo es la segunda fila del encabezado? (ONE: "Origin" ▸ Code / Description,
    "Rate(USD)" ▸ 20 / 40 / 40HC / 45). Sí si trae etiquetas cortas bajo grupos y ninguna tarifa."""
    cells = [c for c in sub if c]
    if len(cells) < 3:
        return False
    labels = sum(1 for c in cells if c.lower() in _SUB_LABELS or _SUB_CONTAINER.match(c))
    rates = sum(1 for c in cells if re.fullmatch(r"\d[\d,.]*", c) and not _SUB_CONTAINER.match(c))
    # Bajo un grupo (celda de arriba vacía = parte de una celda combinada) tiene que haber al menos una etiqueta.
    under_group = sum(1 for i, c in enumerate(sub) if c and i < len(top) and not top[i])
    return labels >= 3 and rates == 0 and under_group >= 1


def _merge_header(top: list[str], sub: list[str], width: int) -> list[str]:
    """"Origin" + "Code" → "Origin Code"; el grupo de arriba se extiende a la derecha mientras abajo haya algo."""
    out, parent = [], ""
    for i in range(width):
        t = top[i] if i < len(top) else ""
        b = sub[i] if i < len(sub) else ""
        if t:
            parent = t
        elif not b:
            parent = ""
        p = t or parent
        out.append(f"{p} {b}".strip() if p and b else (p or b))
    return out


def _table(name: str, grid: list[list[str]], hidden: bool = False, source: dict | None = None) -> dict | None:
    if len(grid) < 2:
        return None
    h = _header_index(grid)
    title = grid[h]
    first_data = h + 1
    if h + 1 < len(grid) and _sub_header(title, grid[h + 1]):
        title = _merge_header(title, grid[h + 1], max(len(title), len(grid[h + 1])))
        first_data = h + 2
    # Columnas internas del aplanado de Maersk: viajan en las filas pero no se muestran ni se mapean.
    shown = next((i for i, t in enumerate(title) if t.startswith(MAERSK_FEE_PREFIX)), len(title))
    width = max(len(r) for r in grid)
    raw_all = [title[i] if i < len(title) else "" for i in range(width)]
    headers_all = dedupe_headers(raw_all)
    rows = []
    for idx, r in enumerate(grid[first_data:], start=first_data + 1):  # número de fila de Excel (1-based)
        if not any(r):
            continue
        rows.append({"_row": idx, **{headers_all[i]: (r[i] if i < len(r) else "") for i in range(width)}})
    headers = headers_all[:shown]
    raw_headers = [t if t else f"Col_{i + 1}" for i, t in enumerate(raw_all[:shown])]
    return {
        "name": name, "hidden": hidden, "header_row": h + 1, "headers": headers, "raw_headers": raw_headers,
        "rows": rows, "source": source,
    }


def _maersk_header_row(grid: list[list[str]]) -> int | None:
    for i, r in enumerate(grid[:_MAERSK_SCAN]):
        t = [c.lower() for c in r]
        if "load port" in t and "charge code" in t:
            return i
    return None


def _na(v: str) -> str:
    return "" if v.strip() == "NA" else v.strip()


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _maersk_flatten(sheet: str, grid: list[list[str]], h: int) -> dict:
    titles = [c.lower() for c in grid[h]]
    group_row = grid[h - 1] if h > 0 else []

    def at(label, test):
        for i, t in enumerate(titles):
            if test(t):
                return i
        raise ExcelError(f'Maersk: no se encontró la columna "{label}" en la fila de títulos')

    def exact(name):
        return lambda t: t == name.lower()

    col = {
        "from": at("From", lambda t: t.startswith("from")),
        "load_port": at("Load Port", exact("Load Port")),
        "discharge": at("Discharge Port", exact("Discharge Port")),
        "to": at("To", lambda t: t == "to" or t.startswith("to (")),
        "origin_mot": at("Origin MOT", exact("Origin MOT")),
        "dest_mot": at("Destination MOT", exact("Destination MOT")),
        "effective": at("Effective Date", exact("Effective Date")),
        "expiry": at("Expiry Date", exact("Expiry Date")),
        "service": at("Service Mode", exact("Service Mode")),
        "commodity": at("Commodity Name", exact("Commodity Name")),
        "soc": at("SOC", exact("SOC")), "nor": at("NOR", exact("NOR")), "empty": at("Empty", exact("Empty")),
        "imo": at("IMO Class", exact("IMO Class")), "un": at("UN Number", exact("UN Number")),
        "transit": at("Transit Time", exact("Transit Time")),
        "charge_type": at("Charge Type", exact("Charge Type")),
        "pay_term": at("Pay Term", lambda t: "payterm" in t or "pay term" in t),
        "charge_code": at("Charge Code", exact("Charge Code")),
        "charge_name": at("Charge Name", exact("Charge Name")),
        "rate_basis": at("Rate Basis", exact("Rate Basis")),
        "comments": at("Comments", exact("Comments")),
    }
    groups = []
    for c, g in enumerate(group_row):
        label = g.strip().lower()
        if not label or c <= col["rate_basis"]:
            continue
        if label not in _MAERSK_GROUPS:
            raise ExcelError(f'Maersk: grupo de tarifas "{g}" (columna {col_ref(c)}) no soportado')
        key, header = _MAERSK_GROUPS[label]
        groups.append({"key": key, "header": header, "col": c, "label": g.strip()})
    if not any(g["key"] in ("20", "40", "40hc") for g in groups):
        raise ExcelError("Maersk: no se encontraron grupos de tarifas 20DRY/40DRY/40HDRY")

    def cell(r, i):
        return r[i] if i < len(r) else ""

    data = [r for r in grid[h + 1:] if any(r)]
    blocks: list[list[list[str]]] = []
    for r in data:
        if cell(r, col["charge_code"]).strip() == "BAS":
            blocks.append([r])
        elif blocks:
            blocks[-1].append(r)
        else:
            raise ExcelError(f"Maersk: fila antes del primer BAS: {' | '.join(r[:4])}")

    # Columnas que el aplanado descarta: no deben traer información.
    for name, c in (("SOC", col["soc"]), ("NOR", col["nor"]), ("Empty", col["empty"]),
                    ("IMO Class", col["imo"]), ("UN Number", col["un"])):
        distinct = sorted({cell(r, c).strip() for r in data} - {"", "N"})
        if distinct:
            raise ExcelError(f'Maersk: la columna "{name}" tiene valores ({", ".join(distinct)}) que el aplanado descartaría')

    th = "border:1px solid #999;padding:2px 6px;background:#eee;"
    td = "border:1px solid #999;padding:2px 6px;"

    def table(block):
        h_ = '<table style="border-collapse:collapse;font-size:12px"><thead>'
        h_ += f'<tr><th style="{th}" colspan="5"></th>' + "".join(
            f'<th style="{th}" colspan="3">{_esc(g["label"])}</th>' for g in groups) + "</tr>"
        heads = ["Charge Code", "Charge Name", "Charge Type", "Pay Term", "Rate Basis"]
        heads += [t for _ in groups for t in ("Rate", "Currency", "Structure")]
        h_ += "<tr>" + "".join(f'<th style="{th}">{t}</th>' for t in heads) + "</tr></thead><tbody>"
        for r in block:
            cells = [cell(r, col[k]) for k in ("charge_code", "charge_name", "charge_type", "pay_term", "rate_basis")]
            for g in groups:
                cells += [cell(r, g["col"]), cell(r, g["col"] + 1), cell(r, g["col"] + 2)]
            h_ += "<tr>" + "".join(f'<td style="{td}">{_esc(_na(v))}</td>' for v in cells) + "</tr>"
        return h_ + "</tbody></table>"

    # Origen = From, vía = Discharge Port (titulada "Via"), destino = To. Load Port es informativo.
    fixed = [
        ("From", col["from"]), ("LoadingPt", col["load_port"]), ("Via", col["discharge"]), ("To", col["to"]),
        ("Origin MOT", col["origin_mot"]), ("Destination MOT", col["dest_mot"]),
        ("Effective Date", col["effective"]), ("Expiry Date", col["expiry"]),
        ("Service Mode", col["service"]), ("Commodity Name", col["commodity"]), ("Duration", col["transit"]),
        *[(g["header"], g["col"]) for g in groups],
    ]
    fee_cols = [(code, g) for code in MAERSK_FEE_CODES for g in groups]
    out = [[h_ for h_, _ in fixed] + ["Comments"] + [maersk_fee_header(code, g["key"]) for code, g in fee_cols]]
    for block in blocks:
        b = block[0]
        original = cell(b, col["comments"]).strip()
        row = [cell(b, c) if c not in [g["col"] for g in groups] else _na(cell(b, c)) for _, c in fixed]
        row.append((_esc(original) + "<br>" if original else "") + table(block))
        for code, g in fee_cols:
            charge = next((r for r in block if cell(r, col["charge_code"]).strip() == code), None)
            row.append(_na(cell(charge, g["col"])) if charge else "")
        out.append(row)

    title_raw = grid[h]
    columns = {}
    for h_, c in fixed:
        g = next((g for g in groups if g["col"] == c), None)
        t = cell(title_raw, c).strip()
        columns[h_] = {"ref": col_ref(c), "title": f"{g['label']} · {t}" if g else t}
    columns["Comments"] = {"ref": col_ref(col["comments"]), "title": cell(title_raw, col["comments"]).strip()}
    return _table(MAERSK_SHEET, out, source={"kind": "maersk_rate_output", "sheet": sheet, "header_row": h + 1,
                                             "columns": columns})


def is_excel(name: str) -> bool:
    return (name or "").lower().endswith(EXCEL_SUFFIXES)


def read_workbook(source) -> list[dict]:
    """Todas las hojas con datos. Un Rate Output de Maersk o una cotización de Hapag devuelven solo la hoja aplanada."""
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    elif isinstance(source, Path):
        source = str(source)
    try:
        wb = openpyxl.load_workbook(source, data_only=True, read_only=True)
    except Exception as e:  # zip corrupto, .xls viejo renombrado, etc.
        raise ExcelError(f"No se pudo leer el Excel ({e}). Si es .xls, guárdalo como .xlsx.") from e
    try:
        grids = [(ws.title, ws.sheet_state != "visible", _grid(ws)) for ws in wb.worksheets]
    finally:
        wb.close()
    for name, _, grid in grids:
        h = _maersk_header_row(grid)
        if h is not None:
            return [_maersk_flatten(name, grid, h)]
        h = hapag.header_row(grid)
        if h is not None:
            flat = hapag.flatten(grid, h, grids)
            table = _table(name, flat["grid"], source=flat["source"])
            for row, extra in zip(table["rows"], flat["extra"]):
                row.update(extra)  # internos (con "_"): recargos por contenedor, inicio de vigencia, fila real
            return [table]
    return [t for name, hidden, grid in grids if (t := _table(name, grid, hidden))]


def sheet_summary(t: dict) -> dict:
    """Lo que necesita el office para mapear: encabezados, muestras y valores distintos por columna."""
    distinct = {}
    for h in t["headers"]:
        seen: list[str] = []
        s = set()
        for r in t["rows"]:
            v = r.get(h, "")
            if v and v not in s:
                s.add(v)
                seen.append(v)
                if len(seen) >= DISTINCT_CAP:
                    break
        if seen:
            distinct[h] = sorted(seen)
    return {
        "name": t["name"], "hidden": t["hidden"], "header_row": t["header_row"], "headers": t["headers"],
        "row_count": len(t["rows"]),
        "sample_rows": [{h: r.get(h, "") for h in t["headers"]} for r in t["rows"][:SAMPLE_ROWS]],
        "distinct": distinct, "source": t["source"],
    }


_SIG_SPACES = re.compile(r"\s+")


def header_signature(raw_headers: list[str]) -> str:
    """Firma de un formato: encabezados normalizados, sin las columnas vacías (Col_N)."""
    parts = [_SIG_SPACES.sub(" ", h.strip().lower()) for h in raw_headers if h and not h.startswith("Col_")]
    return "|".join(parts)
