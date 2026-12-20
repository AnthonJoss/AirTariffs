"""Formatos guardados: el mapeo de columnas que el usuario confirmó para una naviera y un formato de Excel.

En TariffsUpload cada formato raro (Maersk, ZIM, COSCO…) terminaba escrito en el código, y el usuario
volvía a mapear las mismas columnas en cada subida. Aquí, al subir con éxito, se guarda por
(naviera, firma de encabezados) el mapeo y las opciones (modo de puerto, códigos de contenedor, códigos
de recargo, commodities, fees extra). La próxima vez que llega un Excel con los mismos encabezados se
aplica solo; si la firma la tiene otra naviera, se sugiere esa naviera.
"""
import hashlib
import json
import os

from db_conn import db_conn

PROFILE = os.getenv("MYSQL_PROFILE", "local")

SCHEMA = """
CREATE TABLE ocean_upload_profiles (
    id           INT UNSIGNED NOT NULL AUTO_INCREMENT,
    company_id   INT NOT NULL,
    sig_hash     CHAR(64) NOT NULL,
    sheet_name   VARCHAR(120) NULL,
    headers      TEXT NOT NULL,
    mappings     MEDIUMTEXT NOT NULL,
    options      MEDIUMTEXT NULL,
    uses         INT UNSIGNED NOT NULL DEFAULT 1,
    updated_by   VARCHAR(120) NULL,
    created_at   TIMESTAMP NULL,
    updated_at   TIMESTAMP NULL,
    PRIMARY KEY (id),
    UNIQUE KEY ocean_upload_profiles_company_sig_unique (company_id, sig_hash),
    KEY ocean_upload_profiles_sig_index (sig_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# Opciones que se recuerdan junto con el mapeo (las demás son de cada subida: contrato, vigencia…).
OPTION_KEYS = ("lookup_mode", "load_type_mappings", "fee_code_mappings", "commodity_mappings", "extra_fees")

_ready = False


def ensure_table() -> None:
    global _ready
    if _ready:
        return
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() AND table_name = 'ocean_upload_profiles'")
        if not cur.fetchone()[0]:
            cur.execute(SCHEMA)
            conn.commit()
    _ready = True


def sig_hash(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def find(signatures: list[str], company_id: int | None = None) -> dict[str, dict]:
    """Por firma: el formato guardado de esa naviera o, sin naviera elegida, el más usado de cualquiera."""
    hashes = {sig_hash(s): s for s in signatures if s}
    if not hashes:
        return {}
    ensure_table()
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT p.sig_hash, p.company_id, c.fullname, p.sheet_name, p.mappings, p.options, p.uses, "
            f"p.updated_by, p.updated_at FROM ocean_upload_profiles p LEFT JOIN companies c ON c.id = p.company_id "
            f"WHERE p.sig_hash IN ({','.join(['%s'] * len(hashes))}) ORDER BY p.uses DESC, p.updated_at DESC",
            list(hashes),
        )
        out: dict[str, dict] = {}
        for h, cid, cname, sheet, mappings, options, uses, by, at in cur.fetchall():
            sig = hashes[h]
            prev = out.get(sig)
            mine = company_id is not None and cid == company_id
            if prev and (prev["company_id"] == company_id or not mine):
                continue
            out[sig] = {
                "company_id": cid, "carrier": cname, "sheet_name": sheet, "mappings": json.loads(mappings),
                "options": json.loads(options) if options else {}, "uses": uses, "updated_by": by,
                "updated_at": at.strftime("%Y-%m-%d %H:%M") if at else None,
            }
        return out


def save(company_id: int, sheet_name: str, signature: str, mappings: list[dict], options: dict,
         updated_by: str | None) -> None:
    ensure_table()
    clean_maps = [{"header": m["header"], "role": m["role"],
                   **({"comment_containers": m["comment_containers"]} if m.get("comment_containers") else {})}
                  for m in mappings if m.get("role") and m["role"] != "ignore"]
    opts = {k: options.get(k) for k in OPTION_KEYS if options.get(k)}
    vals = (sheet_name[:120], signature, json.dumps(clean_maps, ensure_ascii=False),
            json.dumps(opts, ensure_ascii=False), (updated_by or None) and updated_by[:120])
    with db_conn(PROFILE) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ocean_upload_profiles (company_id, sig_hash, sheet_name, headers, mappings, options, uses, "
            "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,1,%s,NOW(),NOW()) "
            "ON DUPLICATE KEY UPDATE sheet_name=%s, headers=%s, mappings=%s, options=%s, uses=uses+1, "
            "updated_by=%s, updated_at=NOW()",
            (company_id, sig_hash(signature), *vals, *vals),
        )
        conn.commit()


def apply(detected: list[dict], saved: list[dict]) -> list[dict]:
    """Roles guardados sobre el mapeo detectado (por nombre de encabezado); lo no guardado queda en ignore."""
    by_header = {m["header"]: m for m in saved}
    out = []
    for m in detected:
        s = by_header.get(m["header"])
        if s:
            out.append({**m, "role": s["role"], "confidence": 100, "from_profile": True,
                        **({"comment_containers": s["comment_containers"]} if s.get("comment_containers") else {})})
        else:
            out.append({**m, "role": "ignore", "confidence": 0, "from_profile": True})
    return out
