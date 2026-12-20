"""Lo que exponen los endpoints `/ocean/*`: hojas + mapeo sugerido, preview (parse) y catálogos."""
import os

from db_conn import db_conn

from . import detector, ports, profiles, reader
from .containers import containers_catalog
from .extract import APPLY_TO, collect_port_cells, extract, split_ports

PROFILE = os.getenv("MYSQL_PROFILE", "local")
OCEAN_CARRIER_TYPE = 5  # company_types.type_id "Ocean Carrier"
MAX_ROUTES_RETURNED = 30000


class ParseError(ValueError):
    pass


def _detected(t: dict, file_name: str) -> list[dict]:
    det = detector.detect_all(t["raw_headers"], file_name, t["name"])
    for m, h in zip(det, t["headers"]):
        m["header"] = h  # la detección corre sobre el crudo; la clave de la fila es el deduplicado
    return det


def sheets(data: bytes, file_name: str, company_id: int | None = None) -> dict:
    tables = reader.read_workbook(data)
    if not tables:
        raise ParseError("The file has no sheet with data.")
    sigs = {t["name"]: reader.header_signature(t["raw_headers"]) for t in tables}
    try:
        saved = profiles.find(list(sigs.values()), company_id)
    except Exception:  # sin permiso para crear la tabla de formatos: se sigue con la detección
        saved = {}
    out, suggested = [], None
    for t in tables:
        info = reader.sheet_summary(t)
        det = _detected(t, file_name)
        prof = saved.get(sigs[t["name"]])
        info["signature"] = sigs[t["name"]]
        origin_col = next((m["header"] for m in det if m["role"] == "origin_code"), None)
        info["lookup_mode"] = ports.suggest_mode(info["distinct"].get(origin_col, [])) if origin_col else "code"
        info["detected"] = det
        info["profile"] = None
        info["mappings"] = det
        if prof:
            info["profile"] = {k: prof[k] for k in ("company_id", "carrier", "uses", "updated_by", "updated_at")}
            info["options"] = prof["options"]
            info["mappings"] = profiles.apply(det, prof["mappings"])
            info["lookup_mode"] = prof["options"].get("lookup_mode") or info["lookup_mode"]
            if not company_id and suggested is None:
                suggested = {"id": prof["company_id"], "name": prof["carrier"]}
        out.append(info)
    # Hojas sugeridas: las que tienen origen, destino y alguna tarifa (con formato guardado primero). Un libro
    # con una hoja por tráfico (ONE: TPW, WPW, TAE…) con el mismo encabezado se sugiere entero; una hoja
    # resumen ("Changes") o de free time no.
    def complete(s):
        roles = {m["role"] for m in s["mappings"]}
        return (any(r.startswith("origin") for r in roles) and any(r.startswith("destination") for r in roles)
                and any(r.startswith("cost_") for r in roles))
    usable = [s for s in out if complete(s) and not s["hidden"]]
    best = (next((s for s in usable if s["profile"]), None) or max(usable, key=lambda s: s["row_count"], default=None)
            or max(out, key=lambda s: s["row_count"]))
    suggested_sheets = [s["name"] for s in usable if s["signature"] == best["signature"]] or [best["name"]]
    default = best["name"]
    return {"sheets": out, "default_sheet": default, "suggested_sheets": suggested_sheets,
            "suggested_carrier": suggested,
            "maersk": any((s.get("source") or {}).get("kind") == "maersk_rate_output" for s in out)}


def _clean_mappings(raw, headers: list[str]) -> list[dict]:
    if not isinstance(raw, list):
        raise ParseError("mappings must be a list.")
    out = []
    for m in raw:
        h, role = m.get("header"), m.get("role")
        if h not in headers:
            raise ParseError(f'Column "{h}" is not in the sheet.')
        if role not in detector.ALL_ROLES:
            raise ParseError(f'Unknown role "{role}" for column "{h}".')
        if role != "ignore":
            out.append({"header": h, "role": role, "comment_containers": m.get("comment_containers") or []})
    roles = [m["role"] for m in out]
    if "origin_code" not in roles or "destination_code" not in roles:
        raise ParseError("Map the origin and destination columns.")
    if not any(r.startswith("cost_") for r in roles):
        raise ParseError("Map at least one rate column.")
    if "cost_generic" in roles and "load_type_indicator" not in roles:
        raise ParseError("A single rate column needs the container type column (load type indicator).")
    return out


def _clean_fees(raw) -> list[dict]:
    out = []
    for ef in raw or []:
        if not ef.get("fee_id"):
            raise ParseError("Every extra fee needs a fee.")
        if ef.get("apply_to", "all") not in APPLY_TO:
            raise ParseError(f"Unknown container for a fee: {ef.get('apply_to')}")
        if ef.get("source") not in ("excel", "manual", "comment_parse"):
            raise ParseError("Fee source must be excel, manual or comment_parse.")
        out.append(ef)
    return out


def parse(data: bytes, file_name: str, cfg: dict) -> dict:
    """Preview: tarifas normalizadas de las hojas elegidas con su mapeo. No escribe nada.

    cfg: {company_id, lookup_mode: code|name, sheets: [{name, mappings: [{header, role, comment_containers?}]}],
          extra_fees, commodity_mappings, load_type_mappings, fee_code_mappings, comment}
    """
    company_id = int(cfg["company_id"]) if cfg.get("company_id") else None
    mode = "name" if cfg.get("lookup_mode") == "name" else "code"
    cfg = {**cfg, "company_id": company_id, "extra_fees": _clean_fees(cfg.get("extra_fees"))}
    wanted = cfg.get("sheets") or []
    if not wanted:
        raise ParseError("Choose at least one sheet.")
    tables = {t["name"]: t for t in reader.read_workbook(data)}
    plan = []
    for s in wanted:
        t = tables.get(s.get("name"))
        if not t:
            raise ParseError(f'Sheet "{s.get("name")}" not found.')
        plan.append((t, _clean_mappings(s.get("mappings"), t["headers"])))

    groups = ports.load_groups(mode)
    known = ports.known_names() if mode == "name" else None
    split = {"mode": mode, "known": known, "groups": groups}

    # Misma separación que la extracción: todos los puertos de todas las hojas se resuelven de una vez.
    values = set()
    for t, maps in plan:
        for c in collect_port_cells(t["rows"], maps):
            values.update(v.upper() for v in split_ports(c, mode, known, groups))
    resolved = ports.resolve(values, company_id, mode)

    routes, missing, stats_by_sheet = [], {}, []
    for t, maps in plan:
        res = extract(t["rows"], maps, cfg, resolved, split, sheet=t["name"], file_name=file_name)
        routes += res["routes"]
        stats_by_sheet.append({"sheet": t["name"], **res["stats"]})
        for mp in res["missing_ports"]:
            e = missing.setdefault(mp["code"], {"code": mp["code"], "roles": [], "rows": [], "sheets": []})
            e["roles"] = sorted(set(e["roles"]) | set(mp["roles"]))
            e["rows"] = (e["rows"] + mp["rows"])[:50]
            if t["name"] not in e["sheets"]:
                e["sheets"].append(t["name"])
    for i, r in enumerate(routes):
        r["key"] = i
    total = {k: sum(s[k] for s in stats_by_sheet) for k in stats_by_sheet[0] if k != "sheet"}
    total["ready_routes"] = sum(1 for r in routes if r["origin"]["id"] and r["destination"]["id"]
                                and (not r["via"] or r["via"]["id"]))
    truncated = len(routes) > MAX_ROUTES_RETURNED
    return {
        "routes": routes[:MAX_ROUTES_RETURNED], "truncated": truncated, "missing_ports": list(missing.values()),
        "stats": total, "stats_by_sheet": stats_by_sheet, "lookup_mode": mode,
    }


def save_profile(company_id: int, profile: dict, updated_by: str | None) -> int:
    """Tras subir con éxito: guarda el mapeo de cada hoja usada como formato de la naviera.

    profile: {sheets: [{name, signature, mappings}], lookup_mode, load_type_mappings, fee_code_mappings,
              commodity_mappings, extra_fees} (lo manda el office con el insert).
    """
    n = 0
    for s in profile.get("sheets") or []:
        if s.get("signature") and s.get("mappings"):
            profiles.save(int(company_id), s.get("name") or "", s["signature"], s["mappings"], profile, updated_by)
            n += 1
    return n


def carriers(q: str = "", limit: int = 20) -> list[dict]:
    """Navieras (company_types 5 = Ocean Carrier), con cuántas tarifas marítimas vigentes tienen."""
    sql = ("SELECT c.id, c.fullname, (SELECT COUNT(*) FROM tariffs t WHERE t.provider_id = c.id AND t.type_tariff = 1 "
           "AND t.active = 1 AND t.f_end >= CURDATE()) AS live FROM companies c "
           "WHERE EXISTS (SELECT 1 FROM company_types ct WHERE ct.company_id = c.id AND ct.type_id = %s) ")
    params: list = [OCEAN_CARRIER_TYPE]
    if q.strip():
        sql += "AND c.fullname LIKE %s "
        params.append(f"%{q.strip()}%")
    sql += "ORDER BY live DESC, c.fullname LIMIT %s"
    params.append(max(1, min(limit, 100)))
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return [{"id": i, "name": n, "live_tariffs": live} for i, n, live in cur.fetchall()]


def catalogs() -> dict:
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, fullname FROM commodities WHERE (mode IS NULL OR mode <> 'air') AND COALESCE(valid, 1) = 1 "
                    "ORDER BY (id = 4) DESC, fullname")
        commodities = [{"id": i, "name": n} for i, n in cur.fetchall()]
        cur.execute("SELECT id, code, fullname FROM fees WHERE type_tariff = 1 ORDER BY code")
        fees = [{"id": i, "code": c, "name": n} for i, c, n in cur.fetchall()]
    return {"commodities": commodities, "fees": fees, "containers": containers_catalog(), "roles": list(detector.ALL_ROLES)}
