"""Cotización de Hapag-Lloyd en Excel ("Quotation_Q2612ATL00872_….xlsx") → una fila por servicio.

La hoja "Detail" trae UNA FILA POR CARGO (flete y recargos) de cada servicio (`Srv ID`), con los
encabezados debajo de la carátula (fila 18). Se aplana como el Rate Output de Maersk: una fila por
servicio, una columna por contenedor y los recargos como fees (`_charges`) y como tabla en Comments.

Mismas reglas que los PDF de Hapag (Lucila, `analizar_pdf.py` de MailReader):
- El flete (Lumpsum) puede ser NEGATIVO: los recargos van aparte y el total es la suma.
- Export y Freight Surcharges → fee. Import Surcharges → solo comentario, salvo destino Venezuela.
- Cargos condicionados por peso (Lower/Upper Value: OAO, OAD…) → solo comentario.
"40'STD/HC" es la misma tarifa para 40' y 40HC: salen las dos columnas.
"""
import re

from . import detector

SCAN = 40
_REQUIRED = {"srv id", "charge type", "container", "charge code", "amount", "port of loading", "port of discharge"}

# Encabezado de la hoja aplanada por rol de contenedor (los reconoce `detector`).
_ROLE_HEADER = {
    "cost_20": "20'", "cost_40": "40'", "cost_40hc": "40HC", "cost_45": "45HC", "cost_40reefer": "40HC Reefer",
    "cost_45reefer": "45HC Reefer", "cost_40nor": "40HC NOR", "cost_40flatrack": "40' Flat Rack",
}

# código → (fees.id, nombre). El glosario del archivo abrevia ("Emergency Fuel Ori"); estos van completos para
# que el comentario del fee quede igual que en las cargas por PDF.
_FEES = {
    "PCO": (20, "Port Charges Origin"),
    "EFO": (71, "Emergency Fuel Origin"),
    "FOI": (13, "Fuel Origin Inland"),
    "OLF": (19, "Origin Landfreight"),
    "MFS": (109, "Marine Fuel Surcharge"),
    "MFR": (109, "Marine Fuel Recovery"),
}
_BY_MODE = {"EFO", "FOI"}  # el PDF los nombra con el transporte: "Emergency Fuel Origin Rail"
_FEE_WORDS = (
    (r"marine\s*fuel|emergency\s+fuel", 109), (r"emission|\bets\b", 23), (r"wharfage", 6), (r"pass\s*through", 79),
    (r"river\s+plate|plate\s+toll", 57),
)
OTHER_CHARGES = 71


class HapagError(ValueError):
    pass


def header_row(grid: list[list[str]]) -> int | None:
    for i, r in enumerate(grid[:SCAN]):
        if _REQUIRED <= {c.strip().lower() for c in r}:
            return i
    return None


def container_roles(raw: str) -> list[str]:
    n = " ".join(raw.lower().split())
    if re.search(r"\b(ot|tk|pl)\b|open\s*top|tank|platform", n.replace("'", " ")):
        return []
    if re.search(r"re$|\bre\b", n):
        n = re.sub(r"re$", " reefer", n)
    elif "40" in n and "hc" in n and re.search(r"std|gp|dv|dc", n):
        return ["cost_40", "cost_40hc"]
    hit = detector._container(n)
    return [hit[0]] if hit and hit[0] in _ROLE_HEADER else []


def _number(raw: str) -> float | None:
    try:
        return round(float(raw.replace(",", "")), 2)
    except ValueError:
        return None


def _below(grid: list[list[str]], label: str, top: int) -> str:
    """Valor de la carátula: el de la celda de abajo ("VALID TO" / 2027-03-31)."""
    for i, r in enumerate(grid[:top]):
        for c, v in enumerate(r):
            if v.strip().rstrip(":").upper() == label and i + 1 < len(grid) and c < len(grid[i + 1]):
                return grid[i + 1][c].strip()
    return ""


def _glossary(grids) -> dict[str, str]:
    out = {}
    for name, _, grid in grids:
        if name.strip().lower() != "glossary":
            continue
        for r in grid:
            cells = [c.strip() for c in r if c.strip()]
            if len(cells) == 2 and re.fullmatch(r"[A-Z0-9]{3}", cells[0]):
                out[cells[0]] = cells[1]
    return out


def _fee(code: str, name: str, mode: str, is_import: bool) -> tuple[int, str]:
    if code in _FEES:
        fee_id, name = _FEES[code]
        return fee_id, f"{name} {mode}".strip() if code in _BY_MODE else name
    if is_import:  # solo llega aquí con destino Venezuela
        return (54 if code == "THD" else OTHER_CHARGES), name
    return next((f for rx, f in _FEE_WORDS if re.search(rx, name, re.I)), OTHER_CHARGES), name


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def flatten(grid: list[list[str]], h: int, grids) -> dict:
    """→ {grid, extra: [campos internos por fila], source}. `reader` arma la tabla con esto."""
    title = [c.strip().lower() for c in grid[h]]
    col: dict[str, int] = {}
    for i, t in enumerate(title):
        if t:
            col.setdefault(t, i)  # "Unit of Measure" está dos veces: la primera es la del monto

    def at(r, name):
        i = col.get(name)
        return r[i].strip() if i is not None and i < len(r) else ""

    glossary = _glossary(grids)
    valid_from, valid_to = _below(grid, "VALID FROM", h), _below(grid, "VALID TO", h)
    contract = re.sub(r"/\d+$", "", _below(grid, "QUOTATION NO.", h))

    services: dict[tuple, dict] = {}
    for n, r in enumerate(grid[h + 1:], start=h + 2):  # fila de Excel, 1-based
        srv, code, kind = at(r, "srv id"), at(r, "charge code"), at(r, "charge type").lower()
        if not srv or not code or not kind:
            continue  # pie de página
        pol = at(r, "port of loading un locode") or at(r, "port of loading")
        pod = at(r, "port of discharge un locode") or at(r, "port of discharge")
        origin = at(r, "origin un locode") or at(r, "origin") or pol
        dest = at(r, "destination un locode") or at(r, "destination") or pod
        commodity, container = at(r, "commodity"), at(r, "container")
        roles = container_roles(container)
        if not roles:
            raise HapagError(f'Hapag: container "{container}" (row {n}) is not supported.')
        via = pol if dest == pod or origin != pol else pod
        s = services.setdefault((srv, origin, pol, pod, dest, commodity), {
            "row": n, "origin": origin, "origin_name": at(r, "origin") or at(r, "port of loading"), "via": via,
            "dest": dest, "dest_name": at(r, "destination") or at(r, "port of discharge"), "commodity": commodity,
            "base": {}, "charges": {}, "lines": [], "not_subject": "",
        })
        amount, curr, unit = _number(at(r, "amount")), at(r, "curr."), at(r, "unit of measure")
        mode = at(r, "mode of transport")
        low, high = at(r, "lower value"), at(r, "upper value")
        is_import = kind.startswith("import")
        if amount is None:
            raise HapagError(f"Hapag: row {n} ({code}) has no amount.")
        per_container = unit.upper() in ("CTR", "")
        if not is_import and curr not in ("USD", "") and amount and per_container:
            raise HapagError(f"Hapag: row {n} ({code}) is in {curr}; only USD charges can be added to the rate.")

        if kind == "freight rate":
            if not per_container:
                raise HapagError(f"Hapag: the freight rate in row {n} is per {unit}, not per container.")
            for role in roles:
                if role in s["base"]:
                    raise HapagError(f"Hapag: service {srv} has two freight rates for {container} (row {n}).")
                s["base"][role] = amount
            s["not_subject"] = at(r, "not subject to charges")
            s["lines"].append((container, "Freight Rate", code, "", curr, amount, unit))
            continue

        fee_id, name = _fee(code, glossary.get(code, code), mode, is_import)
        cond = f" ({low} - {high} TON)" if low or high else ""
        s["lines"].append((container, at(r, "charge type"), code, name + cond, curr, amount, unit))
        to_fee = per_container and not cond and amount and (not is_import or (
            at(r, "port of discharge country").upper() == "VE" and curr == "USD"))
        if to_fee:
            for role in roles:
                s["charges"].setdefault(_ROLE_HEADER[role], []).append(
                    {"fee_id": fee_id, "name": name, "amount": amount, "fee_comment": name})
    if not services:
        raise HapagError("Hapag: the Detail sheet has no charges.")

    used = [role for role in _ROLE_HEADER if any(role in s["base"] for s in services.values())]
    out = [["Origin", "Origin Name", "Via", "Destination", "Destination Name", *(_ROLE_HEADER[r] for r in used),
            "Valid To", "Commodity", "Comments"]]
    extra = []
    for (srv, *_), s in services.items():
        if not s["base"]:
            raise HapagError(f"Hapag: service {srv} has surcharges but no freight rate.")
        out.append([s["origin"], s["origin_name"], s["via"], s["dest"], s["dest_name"],
                    *(f"{s['base'][r]:.10g}" if r in s["base"] else "" for r in used),
                    valid_to, s["commodity"], _comment(srv, s)])
        extra.append({"_row": s["row"], "_charges": s["charges"], "_f_start": valid_from})
    return {"grid": out, "extra": extra, "source": {
        "kind": "hapag_quotation", "contract": contract or None, "valid_from": valid_from or None,
        "valid_to": valid_to or None, "header_row": h + 1}}


def _comment(srv: str, s: dict) -> str:
    th, td = ('style="border:1px solid #999;padding:2px 6px;background:#eee;"',
              'style="border:1px solid #999;padding:2px 6px;"')
    heads = ("Container", "Charge Type", "Code", "Description", "Curr.", "Amount", "Unit")
    html = f"Service {_esc(srv)}<br>" + '<table style="border-collapse:collapse;font-size:12px"><thead><tr>'
    html += "".join(f"<th {th}>{t}</th>" for t in heads) + "</tr></thead><tbody>"
    for line in s["lines"]:
        cells = (f"{v:.10g}" if isinstance(v, float) else v for v in line)
        html += "<tr>" + "".join(f"<td {td}>{_esc(c)}</td>" for c in cells) + "</tr>"
    html += "</tbody></table>"
    return html + (f"Not subject to: {_esc(s['not_subject'])}" if s["not_subject"] else "")
