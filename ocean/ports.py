"""Puertos de un Excel marítimo → `transports.id`, en lote.

TariffsUpload hacía una o dos consultas POR código (y en modo nombre varias por palabra). Aquí:
- Modo código: una consulta para todos los códigos en `transports` y otra en `transport_providers`
  de la naviera. Si un código existe con varios tipos, gana el puerto (type_id 2), luego la ciudad (3).
  Las tarifas marítimas usan puertos y rampas (2) y, de destino, ciudades del interior (3). Aeropuertos (1)
  no: "LOS" (Los Angeles partido) salía como el aeropuerto de Lagos.
- Modo nombre: se cargan una vez los nombres de puertos (~1.2k) y de la naviera y se compara en memoria,
  con las mismas reglas: override exacto de la naviera (primero el nombre completo, "Manzanillo, Mexico",
  y luego lo que va antes de la coma), LIKE más corto, luego palabra por palabra.
- Grupos de puertos (`port_groups`): un nombre de grupo en la celda se expande a sus puertos.
"""
import os
import re

from db_conn import db_conn

PROFILE = os.getenv("MYSQL_PROFILE", "local")
TYPE_PREFERENCE = {2: 0, 3: 1}


def _marks(n: int) -> str:
    return ",".join(["%s"] * n)


def normalize_name(raw: str) -> str:
    """'Ningbo(CNNGB)' → 'NINGBO'; 'Hong Kong SAR, CN' → 'HONG KONG SAR'."""
    s = re.sub(r"\s*\([^)]*\)\s*$", "", (raw or "").strip())
    if "," in s:
        s = s[: s.index(",")]
    return s.strip().upper()


def alias_key(raw: str) -> str:
    """Clave para comparar un alias con la celda: sin mayúsculas ni espacios de más ("Manzanillo ,Mexico")."""
    return re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", (raw or "").strip())).lower()


def load_groups(mode: str) -> dict[str, list[str]]:
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pg.name, t.codigo, t.fullname FROM port_groups pg "
            "JOIN port_group_transports pgt ON pgt.port_group_id = pg.id "
            "JOIN transports t ON t.id = pgt.transport_id WHERE pg.name IS NOT NULL"
        )
        out: dict[str, list[str]] = {}
        for name, codigo, fullname in cur.fetchall():
            key = (name or "").strip().upper()
            val = (codigo or "").strip().upper() if mode == "code" else normalize_name(fullname or "")
            if key and val:
                out.setdefault(key, []).append(val)
        return out


def _name_index(company_id: int | None):
    """(puertos [(nombre normalizado, id, port_type, fullname)], proveedores [...], overrides de la naviera).

    El nombre se compara sin el código entre paréntesis: "TAU" encontraba "Augusta(ITAUG)".
    """
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, fullname, port_type FROM transports WHERE type_id = 2 AND fullname IS NOT NULL")
        ports = [(normalize_name(f), i, pt, f) for i, f, pt in cur.fetchall()]
        cur.execute(
            "SELECT tp.fullname, tp.transport_id, t.port_type, t.fullname, tp.company_id, tp.id "
            "FROM transport_providers tp JOIN transports t ON t.id = tp.transport_id WHERE tp.fullname IS NOT NULL"
        )
        prov, overrides = [], {}
        for f, tid, pt, tname, cid, tpid in cur.fetchall():
            prov.append((normalize_name(f), tid, pt, tname))
            if company_id and cid == company_id:
                key = alias_key(f)
                if key not in overrides or tpid > overrides[key][0]:  # el más nuevo gana (ORDER BY id DESC)
                    overrides[key] = (tpid, tid, pt, tname)
        return [p for p in ports if p[0]], [p for p in prov if p[0]], overrides


# Palabras que no identifican un puerto: con ellas "SIAM CONTAINER TERMINAL" caía en cualquier "...Terminal".
_NAME_STOPWORDS = {"PORT", "PUERTO", "TERMINAL", "CONTAINER", "CITY", "HARBOR", "HARBOUR", "BAY", "SAN", "SANTA",
                   "NEW", "NORTH", "SOUTH", "EAST", "WEST", "PORTO", "DEL", "DE", "LA", "EL", "THE", "AND"}


def known_names() -> set[str]:
    """Nombres conocidos para separar "NINGBO QINGDAO HONG KONG" sin partir "HONG KONG"."""
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute("SELECT fullname FROM transports WHERE type_id = 2 AND fullname IS NOT NULL")
        a = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT fullname FROM transport_providers WHERE fullname IS NOT NULL")
        b = [r[0] for r in cur.fetchall()]
    return {t for t in (normalize_name(n) for n in a + b) if t}


def resolve_codes(codes, company_id: int | None) -> dict[str, dict]:
    codes = sorted({str(c).strip().upper() for c in codes if c and str(c).strip()})
    out: dict[str, dict] = {}
    if not codes:
        return out
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        for i in range(0, len(codes), 500):
            chunk = codes[i : i + 500]
            cur.execute(
                f"SELECT id, UPPER(codigo), fullname, port_type, type_id FROM transports "
                f"WHERE codigo IN ({_marks(len(chunk))}) AND type_id IN (2, 3) ORDER BY id",
                chunk,
            )
            for tid, code, name, pt, type_id in cur.fetchall():
                cur_best = out.get(code)
                rank = TYPE_PREFERENCE.get(type_id, 9)
                if cur_best is None or rank < cur_best["_rank"]:
                    out[code] = {"id": tid, "name": name, "port_type": pt, "type_id": type_id,
                                 "source": "transports", "_rank": rank}
        rest = [c for c in codes if c not in out]
        if rest and company_id:
            for i in range(0, len(rest), 500):
                chunk = rest[i : i + 500]
                cur.execute(
                    f"SELECT UPPER(tp.codigo), tp.transport_id, t.fullname, t.port_type, t.type_id "
                    f"FROM transport_providers tp JOIN transports t ON t.id = tp.transport_id "
                    f"WHERE tp.company_id = %s AND tp.codigo IN ({_marks(len(chunk))}) ORDER BY tp.id",
                    [company_id, *chunk],
                )
                for code, tid, name, pt, type_id in cur.fetchall():
                    out.setdefault(code, {"id": tid, "name": name, "port_type": pt, "type_id": type_id,
                                          "source": "transport_providers", "_rank": 9})
    for v in out.values():
        v.pop("_rank", None)
    return out


def resolve_names(names, company_id: int | None) -> dict[str, dict]:
    names = sorted({str(n).strip().upper() for n in names if n and str(n).strip()})
    if not names:
        return {}
    ports, prov, overrides = _name_index(company_id)

    def like(term, rows):
        t = re.compile(rf"(?<![A-Z0-9]){re.escape(term.upper())}(?![A-Z0-9])")
        best = None
        for full, tid, pt, tname in rows:
            if t.search(full) and (best is None or len(full) < len(best[0])):
                best = (full, tid, pt, tname)
        return best

    out = {}
    for n in names:
        term = n[: n.index(",")].strip() if "," in n else n.strip()
        if not term:
            continue
        hit, source = None, None
        # Primero el nombre completo: con el alias "Manzanillo" → Panamá, "Manzanillo, Mexico" necesita el suyo.
        ov = overrides.get(alias_key(n)) or overrides.get(alias_key(term))
        if ov:
            hit, source = (None, ov[1], ov[2], ov[3]), "override"
        if not hit:
            hit = like(term, ports) or like(term, prov)
            source = "like"
        if not hit:
            words = [w for w in re.split(r"[\s-]+", term) if len(w) >= 3 and w.upper() not in _NAME_STOPWORDS]
            for w in sorted(words, key=len, reverse=True):
                hit = like(w, ports) or like(w, prov)
                if hit:
                    source = "word"
                    break
        if hit:
            out[n] = {"id": hit[1], "name": hit[3], "port_type": hit[2], "type_id": 2, "source": source}
    return out


def resolve(values, company_id: int | None, mode: str = "code") -> dict[str, dict]:
    if mode != "name":
        return resolve_codes(values, company_id)
    out = resolve_names(values, company_id)
    # Una columna de nombres trae a veces códigos sueltos ("LAX", "USLAX"): se prueban como código.
    rest = [v for v in {str(x).strip().upper() for x in values if x} if v not in out and re.fullmatch(r"[A-Z0-9]{3,5}", v)]
    out.update(resolve_codes(rest, company_id))
    return out


def search(q: str, limit: int = 15) -> list[dict]:
    """Buscador de puertos/rampas/ciudades para corregir un puerto faltante desde el office."""
    q = (q or "").strip()
    if not q:
        return []
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, codigo, fullname, port_type, type_id FROM transports WHERE type_id IN (2, 3) "
            "AND (codigo LIKE %s OR fullname LIKE %s) "
            "ORDER BY (UPPER(codigo) = %s) DESC, (type_id = 2) DESC, (codigo LIKE %s) DESC, fullname LIMIT %s",
            (f"{q}%", f"%{q}%", q.upper(), f"{q}%", limit),
        )
        return [{"id": i, "code": (c or "").upper(), "name": n, "port_type": pt, "type_id": t}
                for i, c, n, pt, t in cur.fetchall()]


def save_alias(company_id: int, code: str, transport_id: int, fullname: str | None = None) -> dict:
    """Guarda el código de la naviera para un puerto (`transport_providers`): la próxima subida lo resuelve sola.

    Es lo que en TariffsUpload quedaba como "-- INSERT INTO transport_providers ... <ID_HERE>" para hacer a mano.
    """
    code = (code or "").strip().upper()
    if not code or len(code) > 45:
        raise ValueError("Invalid port code.")
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, type_id FROM transports WHERE id = %s", (transport_id,))
        row = cur.fetchone()
        if not row or row[1] not in (2, 3):
            raise ValueError("The selected place is not a port, ramp or city.")
        cur.execute(
            "SELECT id FROM transport_providers WHERE company_id = %s AND UPPER(codigo) = %s ORDER BY id DESC LIMIT 1",
            (company_id, code),
        )
        have = cur.fetchone()
        if have:
            cur.execute("UPDATE transport_providers SET transport_id = %s, fullname = COALESCE(%s, fullname), "
                        "updated_at = NOW() WHERE id = %s", (transport_id, fullname and fullname[:200], have[0]))
            alias_id = have[0]
        else:
            cur.execute(
                "INSERT INTO transport_providers (codigo, transport_id, company_id, fullname, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, NOW(), NOW())",
                (code, transport_id, company_id, (fullname or code)[:200]),
            )
            alias_id = cur.lastrowid
        conn.commit()
    return {"id": alias_id, "code": code, "transport_id": transport_id, "updated": bool(have)}


_CODE_LIKE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}$")


def suggest_mode(values: list[str]) -> str:
    """'code' si la mayoría de los valores parecen UN/LOCODE (CNSHA), si no 'name' ("Los Angeles,CA")."""
    parts = [p.strip().upper() for v in values for p in re.split(r"[;|/\r\n]+", v or "") if p.strip()]
    if not parts:
        return "code"
    codes = sum(1 for p in parts if _CODE_LIKE.match(p) or all(_CODE_LIKE.match(t) for t in p.split()))
    return "code" if codes / len(parts) >= 0.6 else "name"
