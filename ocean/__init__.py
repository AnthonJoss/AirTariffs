"""Subida de tarifas marítimas (FCL) desde Excel: detección de columnas, extracción y alta en MySQL.

Porta a Python las reglas de TariffsUpload (Next.js, repo fbill/TariffsUpload) sin su diseño de
"generar SQL como texto y ejecutarlo": aquí se insertan las filas con parámetros, en una transacción,
y cada subida queda como un lote que se puede deshacer (`ocean.db`).

Módulos:
- `containers`: roles de costo → `loads.id` (load_type_id) → fee del flete.
- `detector`:   rol de cada columna por palabras clave + reglas POR/POL/DEL y contexto reefer.
- `reader`:     hojas del libro como filas `{encabezado: texto}` (y el aplanado del Rate Output de Maersk).
- `extract`:    filas del Excel → tarifas normalizadas (una por ruta × contenedor) con sus fees.
- `ports`:      códigos o nombres de puerto → `transports.id` (en lote, no una consulta por código).
- `db`:         alta, historial de lotes, reemplazo de lo anterior y reversa.
- `profiles`:   mapeo de columnas confirmado por naviera, para aplicarlo solo la próxima vez.
"""

TYPE_TARIFF_OCEAN = 1
