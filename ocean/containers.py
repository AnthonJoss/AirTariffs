"""Contenedores marítimos: rol de la columna de costo → load_type_id (`loads.id`) → fee del flete (`fees.id`).

Fees verificados contra la BD (2026-12-19): 1 = O/F 20, 2 = O/F 40, 3 = O/F HC4, 39 = O/F 45,
41 = O/F FR40, 42 = O/F RH40 (Reefer HC40). El 40HC reefer tiene DOS fees con el mismo código
`O/F RH40` (28 y 42): por eso se fijan por id y no se resuelven por código.

`cost_40reefer` apunta a load_type 18 (40' HC refrigerated). En TariffsUpload apuntó a 3 ("Envelope")
hasta 2026-07-11: fee 42 se usa con load_type 18 en miles de tarifas reales.
"""

COST_ROLES = (
    "cost_20", "cost_40", "cost_40hc", "cost_45", "cost_40reefer", "cost_45reefer", "cost_40nor",
    "cost_40flatrack", "cost_40reeferstd",
)

# rol → (load_type_id, clave corta del contenedor)
ROLE_TO_LOAD = {
    "cost_20": (8, "20"),
    "cost_40": (9, "40"),
    "cost_40hc": (10, "40hc"),
    "cost_45": (11, "45"),
    "cost_40reefer": (18, "reefer"),
    "cost_45reefer": (19, "45reefer"),
    "cost_40nor": (21, "nor"),
    "cost_40flatrack": (15, "flatrack"),
    "cost_40reeferstd": (17, "reeferstd"),
}

LOAD_TYPE_TO_FEE = {8: 1, 9: 2, 10: 3, 11: 39, 18: 42, 19: 39, 21: 42, 15: 41, 17: 42}

LOAD_TYPE_LABEL = {
    8: "20'", 9: "40'", 10: "40HC", 11: "45HC", 18: "40HC Reefer", 19: "45HC Reefer", 21: "40HC NOR",
    15: "40' Flat Rack", 17: "40' Reefer",
}

LOAD_TYPE_KEY = {lt: key for lt, key in ROLE_TO_LOAD.values()}

# Load types que el modo marítimo acepta al insertar (los del layout "alto" también salen de acá).
ALLOWED_LOAD_TYPES = frozenset(LOAD_TYPE_LABEL)

# Fee del 40HC reefer distinto por naviera: COSCO (87) siempre usó "Ocean Freight Reefer 40HC" (28).
REEFER_FEE_BY_COMPANY = {87: 28}

# "Other Charges": un código de recargo de una celda tipo ZIM que el usuario aún no mapeó sigue siendo
# un cargo real; no se descarta en silencio.
DEFAULT_FEE_CODE_FEE_ID = 71


def freight_fee_id(load_type_id: int, company_id: int | None) -> int:
    if load_type_id == 18 and company_id in REEFER_FEE_BY_COMPANY:
        return REEFER_FEE_BY_COMPANY[company_id]
    return LOAD_TYPE_TO_FEE[load_type_id]


def containers_catalog() -> list[dict]:
    """Para el office: los contenedores que se pueden mapear (layout "alto": código → load type)."""
    return [
        {"load_type_id": lt, "label": LOAD_TYPE_LABEL[lt], "key": LOAD_TYPE_KEY[lt], "fee_id": LOAD_TYPE_TO_FEE[lt]}
        for lt in LOAD_TYPE_LABEL
    ]
