"""Rol de cada columna de un Excel marítimo (port de `excel-detector.ts` de TariffsUpload).

Puntaje por palabra clave: exacta 100, prefijo 85, contiene 70, tokens comunes 50 + 5 por token;
menos de 45 → `ignore`. Encima de eso, las reglas del 2026-12-07 (formato "REEFER FAK Rate Summary"):

- Encabezados exactos POR / DEL (y sus "Name"): no van como palabra clave porque por prefijo "por"
  capturaría "Port ..." y "del" capturaría "Delta".
- Columnas de término (Origin Term, Destination Term, POL Terminal: valores CY/SD) → ignore.
- Ruteo POR → POL → POD → DEL: con POR, el POL pasa a vía; con DEL, el POD es candidato a vía.
  Hay una sola vía: gana POL. La vía igual al origen la descarta la extracción.
- Tarifas por periodo (Q4 2026 Rate, Q1 2027 Rate, H2 2026 Rate): solo cuenta la más reciente.
- Contexto reefer (archivo u hoja con reefer/refrigerated/RF): la tarifa sin tamaño de contenedor
  en el encabezado → cost_40reefer.
"""
import re

from .containers import COST_ROLES

ROLE_KEYWORDS: dict[str, list[str]] = {
    "origin_code": [
        "pol", "port of loading", "origin", "origen", "orig", "loading port",
        "puerto origen", "pod_orig", "from", "desde", "salida", "load port",
        "origin code", "orig code", "pol code",
    ],
    "origin_name": ["origin name", "origen nombre", "orig name", "loading port name", "pol name"],
    "destination_code": [
        "pod", "port of discharge", "destination", "destino", "dest", "discharge port",
        "puerto destino", "to", "hacia", "llegada", "dest code", "pod code", "destination code",
    ],
    "destination_name": ["destination name", "destino nombre", "dest name", "discharge port name", "pod name"],
    "via_code": [
        "via", "transbordo", "transit", "hub", "transshipment", "ts port",
        "via port", "puerto transbordo", "via code", "vsport",
    ],
    "via_name": ["via name", "transbordo nombre", "hub name", "transit port name"],
    "cost_20": [
        "20'", "20ft", "20gp", "20dc", "20dv", "gp20", "dry20", "20 gp",
        "20' dry", "20 dry", "rate 20", "tarifa 20", "20 std", "20'(usd)", "20' (usd)", "20'usd",
    ],
    "cost_40": [
        "40'", "40ft", "40gp", "40dc", "40dv", "gp40", "dry40", "40 gp",
        "40' dry", "40 dry", "rate 40", "tarifa 40", "40 std", "40'(usd)", "40' (usd)", "40'usd",
    ],
    "cost_40hc": [
        "40hc", "40hq", "40hi", "40 hc", "40 hq", "40 hi", "hc40", "hq40", "40high", "40 high", "40hc'",
        "40hc (usd)", "40hc(usd)", "40hcusd", "40'hc", "40' hc", "40'hq",
    ],
    "cost_45": ["45'", "45ft", "45hc", "45 hc", "hc45", "rate 45", "45'(usd)", "45' (usd)"],
    "cost_40reefer": [
        "reefer", "rf", "40rf", "40 rf", "40r", "refrigerado", "refrigerated",
        "40hcr", "40hc reefer", "40' reefer", "rate rf", "40'rf",
    ],
    "cost_45reefer": ["45rf", "45 rf", "45 reefer", "45hcr", "45' reefer", "45 ref", "45 refrigerated"],
    "cost_40nor": [
        "nor", "non operative", "non-operative", "no operative", "40nor", "40 nor", "non op reefer", "non-op reefer",
    ],
    "cost_40flatrack": [
        "flat rack", "flatrack", "40' flat rack", "40'flat rack", "40fr", "40 fr",
        "fr40", "40'fr", "flat rack 40", "40' fr", "flat rack (40)",
    ],
    # Angosto a propósito: "reefer"/"40 rf" a secas es 40HC reefer (cost_40reefer), el caso real dominante.
    "cost_40reeferstd": [
        "40 reefer std", "40' reefer std", "reefer std 40", "40rf std", "standard reefer", "40 standard reefer",
        "40' reefer (std)", "non hc reefer", "non-hc reefer", "40 non hc reefer", "reefer non hc",
    ],
    "commodity_indicator": [
        "commodity", "mercancia", "mercancía", "carga", "cargo type", "tipo carga",
        "tipo de carga", "product type", "producto", "tipo mercancia",
    ],
    # Código de contenedor por fila (D2/D4…): layout "alto" con una sola columna de costo (cost_generic).
    "load_type_indicator": [
        "load type", "container type", "equipment type", "tipo de contenedor", "tipo contenedor",
        "tipo de equipo", "tipo equipo", "container size", "size type", "size/type", "equipment", "tipo unidad",
    ],
    # Varios códigos de recargo en una celda: "NBF(251,USD,Container)/PCA(150,USD,Container)" (ZIM).
    "fee_code_indicator": ["subject to tariff", "frt terms", "subject to tariff (frt terms)"],
    "free_time": [
        "free time", "freetime", "free_time", "dias libres", "días libres", "storage free", "detention",
        "demurrage days", "ft days",
    ],
    "f_end": [
        "f_end", "fecha vigencia", "fecha de vigencia", "vigencia", "expiration", "expiry", "expiry date",
        "valid until", "validity", "validity date", "fecha fin", "end date", "rate valid until",
        "valid thru", "valid through", "expiring", "expiring date", "expire", "expires", "expiration date",
        "valid to", "valid till", "validity to",
    ],
    "comment": [
        "comment", "comments", "remarks", "notes", "nota", "notas", "observation", "observacion", "obs",
        "remark", "note", "surcharge", "surcharges", "sc surcharges", "additional", "descripcion", "description",
    ],
}

# Roles que el usuario puede asignar a mano (los que no tienen palabras clave incluidos).
ALL_ROLES = (
    "origin_code", "origin_name", "destination_code", "destination_name", "via_code", "via_name",
    *COST_ROLES, "cost_generic", "commodity_indicator", "load_type_indicator", "fee_code_indicator",
    "free_time", "f_end", "extra_fee", "comment", "ignore",
)

EXACT_HEADER_ROLES = {
    "por": "origin_code",
    "place of receipt": "origin_code",
    "por name": "origin_name",
    "place of receipt name": "origin_name",
    "del": "destination_code",
    "place of delivery": "destination_code",
    "del name": "destination_name",
    "place of delivery name": "destination_name",
    "delta": "ignore",
    "status": "ignore",
    "rate status": "ignore",
    "service scope": "ignore",
}

_TOKEN_SPLIT = re.compile(r"[\s_\-/]+")
_TERM_COL = re.compile(r"\bterm(inal)?s?\b")
_PERIOD_RATE = re.compile(r"^(q[1-4]|h[12])\s*'?(\d{4}|\d{2})\b.*\brate\b")
_SIZE_IN_HEADER = re.compile(r"(?<!\d)(20|40|45)(?!\d)")
_REEFER_CTX = re.compile(r"reefer|refrigerated|\brf\b", re.I)
_PLACEHOLDER = re.compile(r"^col_\d+$")
_POL = {"pol", "port of loading", "loading port", "load port", "pol code"}
_POD = {"pod", "port of discharge", "discharge port", "pod code"}
_PORT_ROLES = {"origin_code", "origin_name", "destination_code", "destination_name", "via_code", "via_name"}
# Tokens que no identifican un rol: "SERVICE CODE" no es origen, "Rate Type" no es un 20', "(USD)" no decide nada.
_GENERIC_TOKENS = {"code", "name", "port", "date", "type", "rate", "rates", "usd", "(usd)", "us$", "$", "time", "of",
                   "the", "and", "to", "dry", "std", "ft", "info", "amount", "no", "number", "per", "cost", "price"}
_SURCHARGE = re.compile(r"surcharge|charge|\bfees?\b|\bthc\b|\bbaf\b|\bcaf\b|\blss\b")
_TRANSIT = re.compile(r"\btransit\s*(time|days?)\b|^t/?t$|\btt\b")
_FAVORED = re.compile(r"\bfak\b|all[\s-]*in|\btotal\b|\bfinal\b|\bnet\b")


def _bounded(k: str, h: str) -> bool:
    """`k` aparece en `h` como palabra (no dentro de otra): 'to' no está en 'amount to be'…sí; en 'bto' no."""
    return re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", h) is not None


def _container(h: str) -> tuple[str, int] | None:
    """Columna con un tamaño de contenedor en el encabezado (20/40/45 + HC/HQ/RF/NOR/FR).

    Antes de las palabras clave: con ellas "45HQ (USD)" salía cost_20 (empataba por "(usd)") y "40HR" también.
    """
    m = _SIZE_IN_HEADER.search(h)
    if not m:
        return None
    rest = h.replace(m.group(1), " ", 1)
    reefer = re.search(r"reefer|refrig|\brf\b|\brh\b|\bhr\b|\bhrf\b|\brq\b|(?<=\d)(rf|rh|hr|r)\b", h) is not None
    hc = re.search(r"\bh[cq]\b|high\s*cube|(?<=\d)'?\s*h[cqi]|\bhc\b|\bhq\b|\bhrf?\b|\brh\b", h) is not None
    size = m.group(1)
    if re.search(r"\bnor\b|non[\s-]?op", h):
        return ("cost_40nor", 90) if size == "40" else None
    if re.search(r"flat\s*rack|\bfr\b|(?<=\d)'?\s*fr\b", h):
        return ("cost_40flatrack", 90) if size == "40" else None
    if size == "45":
        return ("cost_45reefer", 90) if reefer else ("cost_45", 90)
    if size == "40":
        if reefer:
            if re.search(r"std|standard|non[\s-]?hc", h):
                return "cost_40reeferstd", 90
            return "cost_40reefer", 90
        # "40' STD / HC" es la misma tarifa para 40' y 40'HC: queda como 40' (el usuario puede cambiarla).
        if hc and not re.search(r"\bstd\b|\bdv\b|\bgp\b|\bdc\b", rest):
            return "cost_40hc", 90
        return "cost_40", 90
    if size == "20":
        if reefer:
            return None  # 20' reefer: no hay load type en el modo marítimo; que lo decida el usuario
        return "cost_20", 90
    return None


def detect_role(header: str) -> tuple[str, int]:
    h = _norm(header)
    if not h or _PLACEHOLDER.match(h):
        return "ignore", 0
    if _TRANSIT.search(h):
        return "ignore", 0
    if "valid" in h:  # "VALID_TO" es una fecha de fin, no el destino; "VALID_FROM" no es el origen
        return ("ignore", 0) if re.search(r"from|start|eff", h) else ("f_end", 75)
    cont = _container(h)
    if cont and not _SURCHARGE.search(h):
        return cont
    best_role, best = "ignore", 0
    h_tokens = [t for t in _TOKEN_SPLIT.split(h) if t not in _GENERIC_TOKENS]
    # ¿Puede el encabezado ser parte de una palabra clave? "orig" → "origin" sí; "rate" → "rate 20" no.
    loose = len(h) >= 3 and h not in _GENERIC_TOKENS
    for role, keywords in ROLE_KEYWORDS.items():
        for kw in keywords:
            k = kw.lower()
            if h == k:
                score = 100
            elif len(k) <= 3 and not (h.startswith(k) and _bounded(k, h[: len(k) + 1])):
                score = 0  # "to", "rf", "nor", "pol": solo exactos o al inicio ("POL code"), nunca en medio
            elif (h.startswith(k) and _bounded(k, h[: len(k) + 1])) or (loose and k.startswith(h) and _bounded(h, k)):
                score = 85
            elif _bounded(k, h) or (loose and _bounded(h, k)):
                score = 70
            else:
                k_tokens = _TOKEN_SPLIT.split(k)
                common = [t for t in h_tokens if t in k_tokens and len(t) > 1]
                score = 50 + len(common) * 5 if common else 0
            if score > best:
                best, best_role = score, role
    # "DESTINATION SURCHARGE" no es el destino: es un recargo (va al comentario).
    if best_role in _PORT_ROLES and _SURCHARGE.search(h):
        return "comment", 60
    if best < 45:
        return "ignore", best
    return best_role, min(best, 100)


def _norm(h: str) -> str:
    return " ".join((h or "").lower().split())


def _period_key(h: str):
    m = _PERIOD_RATE.match(h)
    if not m:
        return None
    period, year = m.group(1), int(m.group(2))
    if year < 100:
        year += 2000
    # Q1..Q4 → 1..4; H1/H2 → fin del semestre (2/4) para ordenar contra trimestres.
    n = int(period[1])
    return year, (n if period[0] == "q" else n * 2)


def detect_all(headers: list[str], file_name: str | None = None, sheet_name: str | None = None) -> list[dict]:
    """Un mapeo por columna: {header, col, role, confidence}. `headers` son los encabezados CRUDOS
    (sin el sufijo " (col X)" que agrega la deduplicación): con sufijo el puntaje se ensucia."""
    out = []
    for i, raw in enumerate(headers):
        n = _norm(raw)
        if n in EXACT_HEADER_ROLES:
            role, conf = EXACT_HEADER_ROLES[n], 100
        elif _TERM_COL.search(n) and "subject to tariff" not in n and "frt terms" not in n:
            role, conf = "ignore", 0
        else:
            role, conf = detect_role(raw)
        out.append({"header": raw, "col": i, "role": role, "confidence": conf})

    # Formato ONE: "Origin | Code | Via | Code | Destination | Code": el código está en la columna "Code"
    # de al lado; la de la izquierda trae el nombre.
    pairs = {"origin_code": ("origin_name", "origin_code"), "via_code": ("via_name", "via_code"),
             "destination_code": ("destination_name", "destination_code")}
    for a, b in zip(out, out[1:]):
        if _norm(b["header"]) in ("code", "codes", "cod", "codigo", "código") and a["role"] in pairs:
            a["role"], b["role"] = pairs[a["role"]]
            a["confidence"] = b["confidence"] = 90

    # Encabezado en dos filas (ONE): "Origin Code" / "Origin Description", "Commodity Group Code" / "… Description".
    by_norm = {_norm(m["header"]): m for m in out}
    for m in out:
        n = _norm(m["header"])
        cm = re.match(r"^(.+?)\s+(description|desc\.?|name)$", n)
        code = by_norm.get(f"{cm.group(1)} code") if cm else None
        if not code:
            continue
        if code["role"] in pairs:
            m["role"], m["confidence"] = pairs[code["role"]][0], 90
        elif code["role"] == "commodity_indicator":  # el nombre ("Dried Fruits & Nuts") se lee mejor que 81350
            m["role"], m["confidence"], code["role"], code["confidence"] = "commodity_indicator", 90, "ignore", 0

    has_por = any(_norm(m["header"]) in ("por", "place of receipt") for m in out)
    has_del = any(_norm(m["header"]) in ("del", "place of delivery") for m in out)

    # POR → POL (vía) → POD (vía candidata) → DEL. Solo una vía: gana POL.
    if has_por or has_del:
        via_taken = False
        if has_por:
            for m in out:
                n = _norm(m["header"])
                if n in _POL:
                    m["role"], m["confidence"], via_taken = "via_code", 90, True
                elif n == "pol name":
                    m["role"], m["confidence"] = "via_name", 90
        if has_del:
            for m in out:
                n = _norm(m["header"])
                if n in _POD:
                    if via_taken:
                        m["role"], m["confidence"] = "ignore", 0
                    else:
                        m["role"], m["confidence"], via_taken = "via_code", 85, True
                elif n == "pod name":
                    m["role"], m["confidence"] = ("ignore", 0) if has_por else ("via_name", 85)

    # Tarifas por periodo: solo la más reciente.
    periods = [(k, m) for m in out if (k := _period_key(_norm(m["header"])))]
    latest = max(periods, key=lambda p: p[0])[1] if periods else None
    for _, m in periods:
        if m is not latest:
            m["role"], m["confidence"] = "ignore", 0

    # Contexto reefer: la tarifa sin tamaño de contenedor en el encabezado es 40HC reefer.
    reefer_ctx = bool(_REEFER_CTX.search(file_name or "") or _REEFER_CTX.search(sheet_name or ""))
    if reefer_ctx:
        for m in out:
            sizeless = not _SIZE_IN_HEADER.search(m["header"])
            if sizeless and (m is latest or (m["role"] in COST_ROLES and m["role"] != "cost_40reefer")):
                m["role"], m["confidence"] = "cost_40reefer", 80
    elif latest is not None and latest["role"] in COST_ROLES:
        # Sin contexto reefer no se sabe a qué contenedor va: que lo elija el usuario (antes caía en cost_20).
        latest["role"], latest["confidence"] = "ignore", 0

    # Varias columnas para el mismo contenedor ("20' STD SEA", "20' STD MFR", "20' STD FAK Rate"): la extracción
    # usaría solo la primera, así que se deja una sola marcada (la FAK / all-in / total si hay) y se ve en el mapeo.
    for role in COST_ROLES:
        same = [m for m in out if m["role"] == role]
        if len(same) > 1:
            keep = next((m for m in same if _FAVORED.search(_norm(m["header"]))), same[0])
            for m in same:
                if m is not keep:
                    m["role"], m["confidence"] = "ignore", 0

    # Un rol no-costo solo una vez: se queda la columna de mayor confianza.
    for m in out:
        if m["role"] == "ignore" or m["role"] in COST_ROLES:
            continue
        other = next((x for x in out if x["role"] == m["role"] and x is not m), None)
        if other is None:
            continue
        # A igual confianza gana la columna de más a la izquierda (origen antes que destino, etc.).
        if other["confidence"] > m["confidence"] or (other["confidence"] == m["confidence"] and other["col"] < m["col"]):
            m["role"] = "ignore"
        else:
            other["role"] = "ignore"
    return out
