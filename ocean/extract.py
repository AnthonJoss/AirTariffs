"""Filas de Excel → tarifas marítimas normalizadas (port de `extractRows` de TariffsUpload).

Una fila de Excel puede dar varias rutas (celdas con varios puertos o un grupo de puertos) y cada ruta
lleva un contenedor por columna de costo con valor. Reglas que se conservan de TariffsUpload:

- Celda con varios puertos: `;` `|` `/` o salto de línea siempre separan; "HOUSTON, TX MOBILE, AL" se
  separa por grupos "NOMBRE, XX"; en modo código, los espacios separan códigos; en modo nombre se usan
  los nombres conocidos para no partir "HONG KONG". Cualquier pieza puede ser un grupo de puertos
  (`port_groups`) y se expande a sus puertos.
- Una vía igual al origen no aporta nada y se descarta.
- La fila cuya fecha de fin (columna f_end) ya pasó no se sube.
- Fila refrigerada ("Special Equipment"/"Cargo Nature" con RF/RQ/REEFER) en un layout de secos: su 40HC
  se sube como 40HC reefer y sus 20'/40'/45' se omiten (no tienen equivalente reefer).
- Layout "alto": un código de contenedor por fila (D2/D4…) + una sola columna de costo.
- Celda con varios recargos "NBF(251,USD,Container)/…" (ZIM): cada código → fee (sin mapear → 71).
- Maersk (1030): VP1/PSE/OCE del Rate Output aplanado como fees extra.
- Hapag (`ocean/hapag.py`): los recargos llegan ya clasificados en `_charges` por columna de tarifa. Solo ahí el
  flete puede ser negativo; lo que no puede ser ≤ 0 es el total.
- `cost` de la tarifa = flete base + extras; el flete va como feed con el fee del contenedor.
"""
import re
from datetime import date

from .containers import (
    COST_ROLES, DEFAULT_FEE_CODE_FEE_ID, LOAD_TYPE_KEY, LOAD_TYPE_LABEL, LOAD_TYPE_TO_FEE, ROLE_TO_LOAD,
    freight_fee_id,
)
from .reader import maersk_fee_header

MAERSK_COMPANY_ID = 1030
# code → (fee_id, nombre, fee_comment, mapa de montos del Excel → monto guardado)
MAERSK_FEE_RULES = {
    "VP1": (71, "Others (Value Protect Starter)", "VPE", {}),
    "PSE": (4, "Security Fee (ISPS)", None, {}),
    "OCE": (109, "EBS (Emergency Operational Cost Exports)", None, {100.0: 125.0}),
}
MAERSK_FEE_CONTAINERS = ("20", "40", "40hc", "45")

APPLY_TO = ("all", "20", "40", "40hc", "45", "reefer", "45reefer", "nor", "flatrack", "reeferstd")

# ─── Números y fechas ─────────────────────────────────────────────────────────

_US_THOUSANDS = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")
_EU_THOUSANDS = re.compile(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$")


def to_number(raw) -> float | None:
    """'1500', '1,500', '1.500,00', 'USD 1,500', '$1500.50' → float. Vacío o texto → None."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = re.sub(r"[^\d.,\-]", "", str(raw))
    if not s or not re.search(r"\d", s):
        return None
    if _US_THOUSANDS.match(s):
        s = s.replace(",", "")
    elif _EU_THOUSANDS.match(s):
        s = s.replace(".", "").replace(",", ".")
    elif s.count(",") == 1 and "." not in s:
        s = s.replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        m = re.match(r"-?\d+(\.\d+)?", s)
        return float(m.group(0)) if m else None


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _ymd(y: int, m: int, d: int) -> str | None:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_date(raw: str) -> str | None:
    """ISO (las celdas de fecha reales ya llegan así), M/D/YYYY o M/D/YY (orden de EE. UU., convención de
    las navieras) y texto con nombre de mes ("September 30, 2026", "30-Sep-2026") → 'YYYY-MM-DD'."""
    s = (raw or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return _ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"^(\d{1,2})[/\-](\d{1,2})[/\-](\d{4}|\d{2})\b", s)
    if m:
        y = int(m.group(3))
        if len(m.group(3)) == 2:
            y += 2000 if y <= 79 else 1900
        return _ymd(y, int(m.group(1)), int(m.group(2)))
    mdy = re.match(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", s)
    dmy = re.match(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-]+([A-Za-z]{3,9})\.?,?[\s\-]+(\d{4})\b", s)
    if mdy:
        name, day, year = mdy.group(1), mdy.group(2), mdy.group(3)
    elif dmy:
        name, day, year = dmy.group(2), dmy.group(1), dmy.group(3)
    else:
        return None
    mon = name[:3].lower()
    if mon not in _MONTHS:
        return None
    return _ymd(int(year), _MONTHS.index(mon) + 1, int(day))


# ─── Puertos de una celda ─────────────────────────────────────────────────────

_STRONG = re.compile(r"[;|/\r\n]+")
_CODE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}$")  # UN/LOCODE (CNSHA): "VUNG TAU" no se parte, "CNSHA CNNGB" sí
_NAME_STATE = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'.\- ]*?,\s*[A-Z]{2}\b")


def _split_known_words(part: str, known: set[str]) -> list[str]:
    """"NINGBO QINGDAO HONG KONG" → 3 puertos (palabras sueltas o de a dos). Solo si TODAS las piezas son
    puertos conocidos: si no, la celda queda entera ("VUNG TAU" no se parte aunque "VUNG" no exista)."""
    words = part.split()
    out, i = [], 0
    while i < len(words):
        if words[i].upper() in known:
            out.append(words[i])
            i += 1
            continue
        if i + 1 < len(words) and f"{words[i]} {words[i + 1]}".upper() in known:
            out.append(f"{words[i]} {words[i + 1]}")
            i += 2
            continue
        return [part]
    return out


def split_ports(cell: str, mode: str = "code", known: set[str] | None = None,
                groups: dict[str, list[str]] | None = None) -> list[str]:
    cell = (cell or "").strip()
    if not cell:
        return []
    groups = groups or {}
    out: list[str] = []
    for part in (p.strip() for p in _STRONG.split(cell)):
        if not part:
            continue
        whole = groups.get(part.upper())
        if whole:
            out.extend(whole)
            continue
        matches = _NAME_STATE.findall(part)
        if len(matches) > 1:
            cands = [m.strip() for m in matches]
        elif mode == "code" and re.search(r"\s", part) and all(_CODE.match(t) for t in part.split()):
            cands = part.split()  # "CNSHA CNNGB": varios códigos; "VUNG TAU" no se parte
        elif known and re.search(r"\s", part) and "," not in part:
            cands = _split_known_words(part, known)
        else:
            cands = [part]
        for c in cands:
            g = groups.get(c.upper())
            out.extend(g if g else [c])
    return out


# ─── Recargos dentro de texto ─────────────────────────────────────────────────

_FEE_CODE = re.compile(r"([A-Za-z]{2,8})\(\s*(\d+(?:[.,]\d+)?)")


_VALIDITY = re.compile(
    r"valid(?:ity)?\s+(?:from\s+(?P<start>[\w/.,-]+(?:\s+\d{1,2},?\s+\d{4})?)\s+)?"
    r"(?:through|thru|until|till|to)\s+(?P<end>[A-Za-z]+\s+\d{1,2},?\s+\d{4}|[\w/-]+)",
    re.I,
)


def validity_from_text(text: str) -> tuple[str | None, str | None]:
    """"Rates are valid from 2026-10-01 through 2026-12-31." → ("2026-10-01", "2026-12-31")."""
    m = _VALIDITY.search(text or "")
    if not m:
        return None, None
    clean = lambda v: parse_date(v.strip().rstrip(".,;")) if v else None  # noqa: E731
    return clean(m.group("start")), clean(m.group("end"))


def parse_fee_codes(raw: str) -> list[tuple[str, float]]:
    out = []
    for code, amount in _FEE_CODE.findall(raw or ""):
        a = float(amount.replace(",", "."))
        if a > 0:
            out.append((code.upper(), a))
    return out


_TR = re.compile(r"<tr[^>]*>(.*?)</tr>", re.I | re.S)
_TD = re.compile(r"<td[^>]*>(.*?)</td>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def parse_comment_costs(text: str) -> list[tuple[str, float]]:
    """'BAF: 50', 'THC=30', 'EFS - 20' o una tabla HTML (código en la 1.ª celda, primer número después)."""
    text = text or ""
    out: list[tuple[str, float]] = []
    if re.search(r"<t[dr]", text, re.I):
        for row in _TR.findall(text):
            if re.search(r"<th", row, re.I):
                continue
            cells = [_TAG.sub("", c).strip() for c in _TD.findall(row)]
            if len(cells) < 2 or not cells[0]:
                continue
            for c in cells[1:]:
                m = re.search(r"(\d+(?:[.,]\d+)?)", c)
                if m:
                    a = float(m.group(1).replace(",", "."))
                    if a > 0:
                        out.append((cells[0], a))
                    break
        return out
    seen = set()

    def push(label, raw):
        a = float(raw.replace(",", "."))
        if label and a > 0 and (label, a) not in seen:
            seen.add((label, a))
            out.append((label, a))

    for m in re.finditer(r"([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9 ]{0,19}?) *[:=\-/] *(?:[A-Z$]{1,4} +)?(\d+(?:[.,]\d+)?)", text):
        push(m.group(1).strip(), m.group(2))
    if out:
        return out
    for m in re.finditer(r"\b([A-Za-zÀ-ÿ]{2,8})\s+(\d+(?:[.,]\d+)?)(?=\s*(?:[|,;\n\r]|$))", text):
        push(m.group(1).strip(), m.group(2))
    return out


# ─── Extracción ───────────────────────────────────────────────────────────────

_REEFER_COL = re.compile(r"^(special equipment|cargo nature)(\s*\(col [A-Z]+\))?$", re.I)


def _is_reefer_row(raw: dict) -> bool:
    for h, v in raw.items():
        if h != "_row" and _REEFER_COL.match(h.strip()):
            if {"RF", "RQ", "REEFER"} & set(re.split(r"[^A-Z]+", str(v).upper())):
                return True
    return False


def _label(header: str) -> str:
    return re.sub(r" \(col [A-Z]+\)$", "", header)


def _text_hit(ef: dict, raw: dict, comment_maps: list[dict]) -> bool:
    """`text_condition: {terms, column?}`: el fee aplica solo si la fila menciona alguno de los términos
    (palabra completa, sin mayúsculas) en esa columna o, sin columna, en las columnas de comentario."""
    tc = ef.get("text_condition") or {}
    terms = [t.strip() for t in tc.get("terms") or [] if str(t).strip()]
    if not terms:
        return True
    cols = [tc["column"]] if tc.get("column") else [m["header"] for m in comment_maps]
    text = " ".join(str(raw.get(c, "")) for c in cols)
    return any(re.search(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", text, re.I) for t in terms)


def _fee_applies(ef: dict, key: str, o: str, d: str, v: str, ports: dict, mode: str) -> bool:
    if ef.get("apply_to", "all") not in ("all", key):
        return False
    pick = {"origin": o, "destination": d, "via": v}
    pc = ef.get("port_condition")
    if pc:
        code = pick.get(pc.get("target"), "")
        props = ports.get(code) if code else None
        if not props or props.get("port_type") != pc.get("value"):
            return False
    codes = ef.get("port_codes")
    if codes and codes.get("codes"):
        value = pick.get(codes.get("target"), "")
        lst = [str(c).strip() for c in codes["codes"] if str(c).strip()]
        if mode == "name":
            vl = value.lower()
            hit = any(c.lower() in vl or vl in c.lower() for c in lst) if vl else False
        else:
            hit = value.upper() in {c.upper() for c in lst}
        if hit if codes.get("exclude") else not hit:
            return False
    cf = ef.get("country_filter")
    if cf and cf.get("terms"):
        value = pick.get(cf.get("target"), "").lower()
        if not any(t.strip() and t.strip().lower() in value for t in cf["terms"]):
            return False
    return True


def collect_port_cells(rows: list[dict], mappings: list[dict]) -> list[str]:
    """Celdas crudas de origen, vía y destino (para resolver todos los puertos de una vez)."""
    cols = [m["header"] for m in mappings if m["role"] in ("origin_code", "destination_code", "via_code")]
    return [str(r.get(c, "")).strip().upper() for r in rows for c in cols if str(r.get(c, "")).strip()]


def extract(rows: list[dict], mappings: list[dict], cfg: dict, ports: dict, split: dict,
            sheet: str = "", file_name: str = "", today: str | None = None) -> dict:
    """`ports`: código/nombre (en mayúsculas) → {id, name, port_type}. `split`: {mode, known, groups}.

    Devuelve {routes, stats}. Cada ruta: origen/vía/destino (código + id o None), contenedores con su
    flete, extras, total y comentario final, y overrides por fila (commodity, free time, f_end).
    """
    today = today or date.today().isoformat()
    by_role: dict[str, dict] = {}
    for m in mappings:
        by_role.setdefault(m["role"], m)
    comment_maps = [m for m in mappings if m["role"] == "comment"]
    company_id = cfg.get("company_id")
    mode = split.get("mode", "code")
    extra_fees = cfg.get("extra_fees") or []
    commodity_map = {str(k): int(v) for k, v in (cfg.get("commodity_mappings") or {}).items() if v}
    load_map = {str(k): int(v) for k, v in (cfg.get("load_type_mappings") or {}).items() if v}
    fee_code_map = {str(k).upper(): int(v) for k, v in (cfg.get("fee_code_mappings") or {}).items()}
    free_text = (cfg.get("comment") or "").strip()

    def cell(raw, role):
        m = by_role.get(role)
        return str(raw.get(m["header"], "")).strip() if m else ""

    stats = {"excel_rows": len(rows), "expired_skipped": 0, "reefer_dry_skipped": 0, "no_rate_skipped": 0,
             "no_port_skipped": 0}
    routes = []
    has_reefer_col = "cost_40reefer" in by_role
    lt_ind, generic = by_role.get("load_type_indicator"), by_role.get("cost_generic")
    fee_code_col = by_role.get("fee_code_indicator")

    comment_cols = [m["header"] for m in mappings if m["role"] == "comment"]
    for raw in rows:
        excel_row = raw.get("_row")
        o_cell, d_cell, v_cell = (cell(raw, r).upper() for r in ("origin_code", "destination_code", "via_code"))
        sp = dict(mode=mode, known=split.get("known"), groups=split.get("groups"))
        origins, destins = split_ports(o_cell, **sp), split_ports(d_cell, **sp)
        vias = split_ports(v_cell, **sp) if v_cell else []
        if not origins or not destins:
            stats["no_port_skipped"] += 1
            continue

        f_end = parse_date(cell(raw, "f_end")) if "f_end" in by_role else None
        f_start = None
        if not f_end:  # ONE: "Rates are valid from 2026-10-01 through 2026-12-31." en la columna de comentarios
            f_start, f_end = validity_from_text(" ".join(str(raw.get(h, "")) for h in comment_cols))
        f_start = f_start or parse_date(raw.get("_f_start") or "")
        if f_end and f_end < today:
            stats["expired_skipped"] += 1
            continue

        free_time = None
        if "free_time" in by_role:
            m = re.search(r"\d+", cell(raw, "free_time"))
            free_time = int(m.group(0)) if m else None

        commodity_label = cell(raw, "commodity_indicator") or None
        commodity_id = commodity_map.get(commodity_label) if commodity_label else None

        reefer_row = _is_reefer_row(raw) and not has_reefer_col

        row_lt = None
        if lt_ind:
            code = str(raw.get(lt_ind["header"], "")).strip()
            row_lt = load_map.get(code) if code else None

        fee_code_costs = []
        if fee_code_col:
            for code, amount in parse_fee_codes(str(raw.get(fee_code_col["header"], ""))):
                mapped = fee_code_map.get(code)
                if mapped == 0:
                    continue  # el usuario eligió ignorarlo
                fee_code_costs.append({"fee_id": mapped or DEFAULT_FEE_CODE_FEE_ID, "name": code, "amount": amount,
                                       "fee_comment": None})

        # Bases por contenedor de esta fila (independientes de la combinación de puertos).
        row_charges: dict[int, list[dict]] = {}
        bases: list[tuple[int, str, float]] = []  # (load_type_id, key, base)
        for role in COST_ROLES:
            m = by_role.get(role)
            if not m:
                continue
            val = to_number(raw.get(m["header"]))
            # Por encabezado y no por contenedor: si el usuario cambia el rol de la columna, los recargos la siguen.
            charges = (raw.get("_charges") or {}).get(m["header"]) or []
            if val is None or val + sum(e["amount"] for e in charges) <= 0:
                continue
            if reefer_row:
                if role == "cost_40hc":
                    role = "cost_40reefer"
                elif role in ("cost_20", "cost_40", "cost_45"):
                    stats["reefer_dry_skipped"] += 1
                    continue
            lt, key = ROLE_TO_LOAD[role]
            bases.append((lt, key, val))
            row_charges[lt] = charges
        if generic and row_lt in LOAD_TYPE_LABEL:
            val = to_number(raw.get(generic["header"]))
            if val is not None and val > 0:
                bases.append((row_lt, LOAD_TYPE_KEY[row_lt], val))
        if not bases:
            stats["no_rate_skipped"] += 1
            continue

        source_note = " | ".join(p for p in (
            f"Origin: {cell(raw, 'origin_code')}", f"Destination: {cell(raw, 'destination_code')}",
            f"Via: {cell(raw, 'via_code')}" if v_cell else "",
            f"Commodity: {commodity_label}" if commodity_label else "",
        ) if p)

        def note_for(key):
            parts = []
            for m in comment_maps:
                cc = m.get("comment_containers") or []
                if cc and key not in cc:
                    continue
                v = str(raw.get(m["header"], "")).strip()
                if v:
                    parts.append(f"{_label(m['header'])}: {v}")
            if commodity_label:
                parts.append(f"Commodity: {commodity_label}")
            if free_text:
                parts.append(free_text)
            parts.append(source_note)
            return "<br>".join(parts)

        origin_name, destin_name = cell(raw, "origin_name") or None, cell(raw, "destination_name") or None
        row_fees = [ef for ef in extra_fees if _text_hit(ef, raw, comment_maps)]

        for o in origins:
            for d in destins:
                # La vía igual al origen se conserva (POL = origen): así quedan las cargas anteriores y el
                # reemplazo por "mismas rutas" las encuentra.
                via_opts = vias or [""]
                for v in via_opts:
                    containers = []
                    for lt, key, base in bases:
                        extras = []
                        for ef in row_fees:
                            if not _fee_applies(ef, key, o, d, v, ports, mode):
                                continue
                            amount, fee_comment = 0.0, ef.get("fee_comment") or None
                            src = ef.get("source")
                            if src == "comment_parse" and ef.get("column"):
                                pairs = parse_comment_costs(str(raw.get(ef["column"], "")))
                                if pairs:
                                    amount = sum(a for _, a in pairs)
                                    fee_comment = " | ".join(f"{lbl}: {a:g}" for lbl, a in pairs)
                            elif src == "excel" and ef.get("column"):
                                amount = to_number(raw.get(ef["column"])) or 0.0
                            elif src == "manual":
                                amount = float(ef.get("amount") or 0)
                            if amount > 0:
                                extras.append({"fee_id": int(ef["fee_id"]), "name": ef.get("name") or "",
                                               "amount": round(amount, 2), "fee_comment": fee_comment})
                        extras.extend(fee_code_costs)
                        extras.extend(dict(e) for e in row_charges.get(lt, []))
                        if company_id == MAERSK_COMPANY_ID and key in MAERSK_FEE_CONTAINERS:
                            for code, (fee_id, name, fcomment, amap) in MAERSK_FEE_RULES.items():
                                a = to_number(raw.get(maersk_fee_header(code, key)))
                                if a and a > 0:
                                    extras.append({"fee_id": fee_id, "name": name, "amount": amap.get(a, a),
                                                   "fee_comment": fcomment})
                        total = round(base + sum(e["amount"] for e in extras), 2)
                        containers.append({
                            "load_type_id": lt, "key": key, "label": LOAD_TYPE_LABEL[lt],
                            "fee_id": freight_fee_id(lt, company_id), "base": round(base, 2),
                            "extras": extras, "total": total, "note": note_for(key),
                        })
                    routes.append({
                        "sheet": sheet, "excel_row": excel_row,
                        "origin": {"code": o, "name": origin_name}, "via": {"code": v} if v else None,
                        "destination": {"code": d, "name": destin_name},
                        "containers": containers, "commodity_id": commodity_id, "commodity_label": commodity_label,
                        "free_time": free_time, "f_end": f_end, "f_start": f_start,
                    })

    # Ids de los puertos y lo que falta.
    missing: dict[str, dict] = {}
    for r in routes:
        for role, p in (("origin", r["origin"]), ("destination", r["destination"]), ("via", r["via"])):
            if not p:
                continue
            hit = ports.get(p["code"].upper())
            p["id"] = hit["id"] if hit else None
            if hit:
                p["resolved"] = hit.get("name")
            else:
                e = missing.setdefault(p["code"], {"code": p["code"], "roles": [], "rows": []})
                if role not in e["roles"]:
                    e["roles"].append(role)
                if r["excel_row"] not in e["rows"]:
                    e["rows"].append(r["excel_row"])
    stats["routes"] = len(routes)
    stats["tariffs"] = sum(len(r["containers"]) for r in routes)
    return {"routes": routes, "missing_ports": list(missing.values()), "stats": stats}


def final_comment(route: dict, container: dict, file_name: str) -> str:
    """`tariffs.comments`, mismo formato que TariffsUpload (lo reconocen los reportes viejos)."""
    parts = [
        f"Src: {file_name}",
        f"ORIG CODE = {route['origin']['code']}",
        f"ORIGIN NAME = {route['origin']['name']}" if route["origin"].get("name") else "",
        f"VIA CODE = {route['via']['code']}" if route.get("via") else "",
        f"DEST CODE = {route['destination']['code']}",
        f"DESTINATION NAME = {route['destination']['name']}" if route["destination"].get("name") else "",
        f"CONTAINER = {container['label']}",
        f"Note: {container['note']}" if container.get("note") else "",
    ]
    return " | ".join(p for p in parts if p)


def fee_catalog_check(routes: list[dict]) -> set[int]:
    """Todos los fee_id que usaría el insert (para validarlos contra `fees`)."""
    out = set()
    for r in routes:
        for c in r["containers"]:
            out.add(c["fee_id"])
            out.update(e["fee_id"] for e in c["extras"])
    return out


__all__ = [
    "APPLY_TO", "LOAD_TYPE_TO_FEE", "extract", "final_comment", "parse_date", "split_ports", "to_number",
    "collect_port_cells", "parse_fee_codes", "parse_comment_costs", "fee_catalog_check",
]
