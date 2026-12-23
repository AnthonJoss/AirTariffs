"""Pruebas del modo marítimo sin BD: lector, detector y extracción con libros sintéticos que reproducen
los formatos reales que TariffsUpload ya resolvía (Maersk Rate Output, ZIM, REEFER FAK, ONE, layout alto).

Correr: .venv/bin/python -m unittest discover -s tests -v
"""
import io
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ocean import detector, ports as ocean_ports, reader  # noqa: E402
from ocean.extract import extract, parse_date, parse_fee_codes, split_ports, to_number  # noqa: E402

TODAY = "2026-01-01"


def book(sheets: dict[str, list[list]]) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def ports(*codes, **typed):
    out = {c: {"id": i + 1, "name": c, "port_type": "ocean"} for i, c in enumerate(codes)}
    for c, pt in typed.items():
        out[c] = {"id": 900 + len(out), "name": c, "port_type": pt}
    return out


def mapping_of(table, file_name="x.xlsx"):
    det = detector.detect_all(table["raw_headers"], file_name, table["name"])
    for m, h in zip(det, table["headers"]):
        m["header"] = h
    return [m for m in det if m["role"] != "ignore"]


def run(table, maps, cfg=None, known=None, mode="code", resolved=None, groups=None):
    cfg = {"company_id": 1446, **(cfg or {})}
    return extract(table["rows"], maps, cfg, resolved or {}, {"mode": mode, "known": known, "groups": groups or {}},
                   sheet=table["name"], today=TODAY)


class Numbers(unittest.TestCase):
    def test_to_number(self):
        self.assertEqual(to_number("1,925"), 1925)
        self.assertEqual(to_number("1.500,50"), 1500.5)
        self.assertEqual(to_number("USD 1,500"), 1500)
        self.assertEqual(to_number("$19,30"), 19.3)
        self.assertEqual(to_number(2250), 2250)
        self.assertIsNone(to_number("N/A"))
        self.assertIsNone(to_number(""))

    def test_dates(self):
        self.assertEqual(parse_date("2026-02-28"), "2026-02-28")
        self.assertEqual(parse_date("10/19/26"), "2026-10-19")
        self.assertEqual(parse_date("3/1/2026"), "2026-03-01")
        self.assertEqual(parse_date("September 30, 2026"), "2026-09-30")
        self.assertEqual(parse_date("30-Sep-2026"), "2026-09-30")
        self.assertIsNone(parse_date("13/45/2026"))
        self.assertIsNone(parse_date("TBA"))

    def test_fee_codes(self):
        self.assertEqual(parse_fee_codes("NBF(251,USD,Container)/PCA(150,USD,Container)/CFC(0,USD)"),
                         [("NBF", 251.0), ("PCA", 150.0)])


class Ports(unittest.TestCase):
    def test_split(self):
        self.assertEqual(split_ports("CNSHA/CNNGB"), ["CNSHA", "CNNGB"])
        self.assertEqual(split_ports("CNSHA CNNGB"), ["CNSHA", "CNNGB"])
        self.assertEqual(detector.detect_role("Rate"), ("ignore", 0))
        self.assertEqual(split_ports("HOUSTON, TX MOBILE, AL", mode="name"), ["HOUSTON, TX", "MOBILE, AL"])
        self.assertEqual(split_ports("LONG BEACH, CA", mode="name"), ["LONG BEACH, CA"])
        # Nombres con espacio que no se parten (antes "VUNG TAU" → "VUNG", "TAU" en modo código)
        self.assertEqual(split_ports("VUNG TAU"), ["VUNG TAU"])
        known = {"NINGBO", "QINGDAO", "HONG KONG"}
        self.assertEqual(split_ports("NINGBO QINGDAO HONG KONG", "name", known), ["NINGBO", "QINGDAO", "HONG KONG"])
        self.assertEqual(split_ports("VUNG TAU", "name", known), ["VUNG TAU"])
        self.assertEqual(split_ports("AS1", groups={"AS1": ["CNSHA", "KRPUS"]}), ["CNSHA", "KRPUS"])


class PortNames(unittest.TestCase):
    PORTS = [("MANZANILLO", 1548, None, "Manzanillo(MXZLO)"), ("MANZANILLO", 49072, None, "Manzanillo(PAMIT)")]
    PANAMA = {"manzanillo": (147, 49072, None, "Manzanillo(PAMIT)")}
    MEXICO = {"manzanillo, mexico": (148, 1548, None, "Manzanillo(MXZLO)")}

    def ids(self, names, overrides):
        with mock.patch.object(ocean_ports, "_name_index", return_value=(self.PORTS, [], overrides)):
            return {k: v["id"] for k, v in ocean_ports.resolve_names(names, 1030).items()}

    def test_full_name_alias_wins_over_short_one(self):
        got = self.ids(["Manzanillo, Mexico", "MANZANILLO ,MEXICO", "Manzanillo, Panama", "Manzanillo"],
                       {**self.PANAMA, **self.MEXICO})
        self.assertEqual(got, {"MANZANILLO, MEXICO": 1548, "MANZANILLO ,MEXICO": 1548,
                               "MANZANILLO, PANAMA": 49072, "MANZANILLO": 49072})

    def test_without_full_name_alias_keeps_short_one(self):
        self.assertEqual(self.ids(["Manzanillo, Panama"], self.PANAMA), {"MANZANILLO, PANAMA": 49072})


class Detection(unittest.TestCase):
    def roles(self, headers, file_name="x.xlsx", sheet="s"):
        return {m["header"]: m["role"] for m in detector.detect_all(headers, file_name, sheet) if m["role"] != "ignore"}

    def test_classic(self):
        r = self.roles(["POL", "POD", "Via", "20GP\n(USD)", "40GP", "40HQ\n(USD)", "45HQ\n(USD)", "40HR\n(USD)",
                        "Free time", "Expiring \nDate", "Note", "TRANSIT TIME", "DESTINATION SURCHARGE", "Col_20"])
        self.assertEqual(r["POL"], "origin_code")
        self.assertEqual(r["POD"], "destination_code")
        self.assertEqual(r["Via"], "via_code")
        self.assertEqual(r["20GP\n(USD)"], "cost_20")
        self.assertEqual(r["40HQ\n(USD)"], "cost_40hc")
        self.assertEqual(r["45HQ\n(USD)"], "cost_45")
        self.assertEqual(r["40HR\n(USD)"], "cost_40reefer")
        self.assertEqual(r["Expiring \nDate"], "f_end")
        self.assertNotIn("TRANSIT TIME", r)
        self.assertNotEqual(r.get("DESTINATION SURCHARGE"), "destination_code")  # recargo, no el destino
        self.assertNotIn("Col_20", r)

    def test_reefer_fak_por_pol_del(self):
        r = self.roles(["Service Scope", "POR", "POR Name", "Origin Term", "POL", "POL Name", "DEL", "DEL Name",
                        "Destination Term", "Q4 2026 Rate", "Q1 2027 Rate", "Delta", "Rate Status", "Surcharge Note"],
                       "REEFER FAK Rate Summary.xlsx", "Sales Summary")
        self.assertEqual(r, {"POR": "origin_code", "POR Name": "origin_name", "POL": "via_code", "POL Name": "via_name",
                             "DEL": "destination_code", "DEL Name": "destination_name",
                             "Q1 2027 Rate": "cost_40reefer", "Surcharge Note": "comment"})

    def test_one_code_columns(self):
        det = detector.detect_all(["Origin", "Code", "Via", "Code", "Destination", "Code", "20'", "40'", "40HC"])
        self.assertEqual([m["role"] for m in det][:6], ["origin_name", "origin_code", "via_name", "via_code",
                                                        "destination_name", "destination_code"])

    def test_short_keywords_inside_words(self):
        r = self.roles(["POL", "POD", "SEA amount to be", "#SVC_VALID_FROM", "#SVC_VALID_TO", "SERVICE CODE",
                        "Rate Type", "Name Account"])
        self.assertEqual(r, {"POL": "origin_code", "POD": "destination_code", "#SVC_VALID_TO": "f_end"})

    def test_duplicate_cost_keeps_fak(self):
        r = self.roles(["POL", "POD", "20' STD SEA", "20' STD MFR", "20' STD FAK Rate"])
        self.assertEqual(r["20' STD FAK Rate"], "cost_20")
        self.assertNotIn("20' STD SEA", r)


class Extraction(unittest.TestCase):
    def test_basic_with_vias_and_expired(self):
        data = book({"Rates": [
            ["POL", "POD", "Via", "20'", "40'", "40HC", "Valid until", "Remarks"],
            ["CNSHA/CNNGB", "USLAX", "CNSHA", 1500, 1900, "1,925", "2026-03-31", "Subject to GRI"],
            ["CNSHA", "USNYC", "", 0, "", "", "2026-03-31", ""],             # sin tarifa
            ["CNSHA", "USSAV", "", 1000, 1200, 1200, "2025-10-01", ""],      # vencida
        ]})
        t = reader.read_workbook(data)[0]
        res = run(t, mapping_of(t), resolved=ports("CNSHA", "CNNGB", "USLAX"))
        self.assertEqual(res["stats"]["expired_skipped"], 1)
        self.assertEqual(res["stats"]["no_rate_skipped"], 1)
        # La vía igual al origen se conserva (así están las cargas anteriores de TariffsUpload).
        routes = {(r["origin"]["code"], r["via"]["code"] if r["via"] else None) for r in res["routes"]}
        self.assertEqual(routes, {("CNSHA", "CNSHA"), ("CNNGB", "CNSHA")})
        c = {x["label"]: x for x in res["routes"][0]["containers"]}
        self.assertEqual(c["40HC"]["base"], 1925)
        self.assertEqual(c["40HC"]["fee_id"], 3)
        self.assertEqual(res["routes"][0]["f_end"], "2026-03-31")
        self.assertIn("Remarks: Subject to GRI", c["20'"]["note"])

    def test_reefer_row_on_dry_layout(self):
        data = book({"S": [
            ["POL", "POD", "20'", "40'", "40HC", "Special Equipment"],
            ["CNSHA", "USLAX", 1000, 1500, 1600, "RF; RQ"],
        ]})
        t = reader.read_workbook(data)[0]
        res = run(t, mapping_of(t), resolved=ports("CNSHA", "USLAX"), cfg={"company_id": 87})
        cs = res["routes"][0]["containers"]
        self.assertEqual([(c["load_type_id"], c["fee_id"]) for c in cs], [(18, 28)])  # COSCO usa el fee 28
        self.assertEqual(res["stats"]["reefer_dry_skipped"], 2)

    def test_tall_layout_and_zim_fee_codes(self):
        data = book({"S": [
            ["POL", "POD", "Container Type", "Rate", "Subject To Tariff (FRT Terms)"],
            ["ILHFA", "USNYC", "D2", 2000, "NBF(251,USD,Container)/PCA(150,USD,Container)"],
            ["ILHFA", "USNYC", "D4", 2500, "NBF(251,USD,Container)"],
            ["ILHFA", "USNYC", "XX", 9999, ""],
        ]})
        t = reader.read_workbook(data)[0]
        maps = mapping_of(t) + [{"header": "Rate", "role": "cost_generic"}]
        res = run(t, maps, resolved=ports("ILHFA", "USNYC"), cfg={
            "company_id": 22, "load_type_mappings": {"D2": 8, "D4": 10}, "fee_code_mappings": {"NBF": 5, "PCA": 0}})
        cs = [c for r in res["routes"] for c in r["containers"]]
        self.assertEqual([(c["load_type_id"], c["base"], c["total"]) for c in cs], [(8, 2000, 2251), (10, 2500, 2751)])
        self.assertEqual(cs[0]["extras"], [{"fee_id": 5, "name": "NBF", "amount": 251.0, "fee_comment": None}])
        self.assertEqual(res["stats"]["no_rate_skipped"], 1)  # XX sin mapear

    def test_extra_fees_conditions(self):
        data = book({"S": [["POL", "POD", "20'", "40HC", "BAF"], ["USCHI", "KRPUS", 1000, 1500, 80],
                           ["USLAX", "KRPUS", 900, 1300, 70]]})
        t = reader.read_workbook(data)[0]
        maps = mapping_of(t)
        fees = [
            {"source": "manual", "fee_id": 9, "name": "Rail", "amount": 300, "apply_to": "40hc",
             "port_condition": {"target": "origin", "value": "ramp"}},
            {"source": "excel", "fee_id": 5, "name": "BAF", "column": "BAF", "apply_to": "all"},
            {"source": "manual", "fee_id": 15, "name": "ISPS", "amount": 10, "apply_to": "all",
             "port_codes": {"target": "origin", "codes": ["USLAX"], "exclude": True}},
        ]
        res = run(t, maps, resolved=ports("USLAX", "KRPUS", USCHI="ramp"), cfg={"extra_fees": fees})
        by = {(r["origin"]["code"], c["label"]): c["total"] for r in res["routes"] for c in r["containers"]}
        self.assertEqual(by[("USCHI", "40HC")], 1500 + 300 + 80 + 10)
        self.assertEqual(by[("USCHI", "20'")], 1000 + 80 + 10)
        self.assertEqual(by[("USLAX", "40HC")], 1300 + 70)

    def test_extra_fee_text_condition(self):
        data = book({"S": [["POL", "POD", "40HC", "Remarks"], ["USCHI", "KRPUS", 1500, "Subject to AMS,EFS,AGW"],
                           ["USLAX", "KRPUS", 1300, "Subject to AGW. Not EFSX"]]})
        t = reader.read_workbook(data)[0]
        maps = [{**m, "role": "comment"} if m["header"] == "Remarks" else m for m in mapping_of(t)]
        fees = [{"source": "manual", "fee_id": 109, "name": "EFS", "amount": 50, "apply_to": "all",
                 "text_condition": {"terms": ["efs"]}}]
        res = run(t, maps, resolved=ports("USCHI", "USLAX", "KRPUS"), cfg={"extra_fees": fees})
        by = {r["origin"]["code"]: r["containers"][0]["total"] for r in res["routes"]}
        self.assertEqual(by, {"USCHI": 1550, "USLAX": 1300})

    def test_missing_ports_reported(self):
        data = book({"S": [["POL", "POD", "40HC"], ["CNSHA", "XXABC", 1000]]})
        t = reader.read_workbook(data)[0]
        res = run(t, mapping_of(t), resolved=ports("CNSHA"))
        self.assertEqual(res["missing_ports"], [{"code": "XXABC", "roles": ["destination"], "rows": [2]}])


class OneTwoRowHeader(unittest.TestCase):
    """Contrato ONE (DFN MRG): encabezado en dos filas con celdas combinadas y vigencia en el comentario."""

    def test_one_contract_layout(self):
        top = ["Type", "CMDT\n Seq.", "Commodity Group", None, "Route\n Seq.", "Origin", None, None, "O.Via", "D.Via",
               "Destination", None, None, "Rate(USD)", None, None, None, None, None, "SC Surcharges"]
        sub = [None, None, "Code", "Description", None, "Code", "Description", "Term", "Code", "Code", "Code",
               "Description", "Term", "Prefix", "CGO TYPE", 20, 40, "40HC", 45, None]
        row = [None, None, 81350, "Dried Fruits & Nuts", None, "USLAX", "LOS ANGELES, CA", "CY", "USLAX", None,
               "CNDLC", "DALIAN, LIAONING", "CY", "D", "DR", 645, 860, 860, None,
               "Rates are valid from 2027-01-01 through 2027-03-31.\nSubject to AGW."]
        old = list(row)
        old[19] = "Rates are valid through 2025-12-31."  # vencida (TODAY = 2026-01-01)
        t = reader.read_workbook(book({"TPW": [top, sub, row, old]}))[0]
        self.assertEqual(t["header_row"], 1)
        self.assertEqual(t["rows"][0]["_row"], 3)
        roles = {m["header"]: m["role"] for m in mapping_of(t, "DFN MRG 2027-01-01.xlsx")}
        self.assertEqual(roles["Origin Code"], "origin_code")
        self.assertEqual(roles["Origin Description"], "origin_name")
        self.assertEqual(roles["O.Via Code"], "via_code")
        self.assertEqual(roles["Destination Code"], "destination_code")
        self.assertEqual(roles["Destination Description"], "destination_name")
        self.assertEqual(roles["Commodity Group Description"], "commodity_indicator")
        self.assertEqual(roles["Rate(USD) 20"], "cost_20")
        self.assertEqual(roles["Rate(USD) 40HC"], "cost_40hc")
        self.assertEqual(roles["SC Surcharges"], "comment")
        self.assertNotIn("D.Via Code", roles)
        self.assertNotIn("Rate(USD) CGO TYPE", roles)
        res = run(t, mapping_of(t), resolved=ports("USLAX", "CNDLC"))
        self.assertEqual(res["stats"]["expired_skipped"], 1)
        r = res["routes"][0]
        self.assertEqual((r["f_start"], r["f_end"]), ("2027-01-01", "2027-03-31"))
        self.assertEqual(r["via"]["code"], "USLAX")
        self.assertEqual([c["label"] for c in r["containers"]], ["20'", "40'", "40HC"])


class MaerskRateOutput(unittest.TestCase):
    def test_flatten_and_fees(self):
        groups = ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "",
                  "20DRY", "", "", "40DRY", "", "", "40HDRY", "", ""]
        titles = ["From", "Load Port", "Discharge Port", "To", "Origin MOT", "Destination MOT", "Effective Date",
                  "Expiry Date", "Service Mode", "Commodity Name", "SOC", "NOR", "Empty", "IMO Class", "UN Number",
                  "Transit Time", "Charge Type", "Pay Term", "Charge Code", "Charge Name", "Rate Basis", "Comments",
                  "Rate", "Currency", "Structure", "Rate", "Currency", "Structure", "Rate", "Currency", "Structure"]
        base = ["USCHI", "USNYC", "CNSHA", "CNSHA", "RAIL", "", datetime(2026, 1, 1), datetime(2026, 3, 31), "CY/CY",
                "FAK", "N", "N", "N", "", "", 30]
        rows = [
            ["Maersk Rate Output"], groups, titles,
            base + ["Freight", "Prepaid", "BAS", "Basic Ocean Freight", "Container", "", 1000, "USD", "PC",
                    1500, "USD", "PC", 1600, "USD", "PC"],
            base + ["Surcharge", "Prepaid", "PSE", "Port Security", "Container", "", 15, "USD", "PC", 15, "USD", "PC",
                    15, "USD", "PC"],
            base + ["Surcharge", "Prepaid", "OCE", "Emergency", "Container", "", 100, "USD", "PC", 100, "USD", "PC",
                    "NA", "USD", "PC"],
        ]
        tables = reader.read_workbook(book({"Rate Output": rows}))
        self.assertEqual(len(tables), 1)
        t = tables[0]
        self.assertEqual(t["name"], "Tariffs")
        self.assertNotIn("MFEE_PSE_A", t["headers"])  # columnas internas, no se mapean
        maps = mapping_of(t)
        roles = {m["header"]: m["role"] for m in maps}
        self.assertEqual(roles["From"], "origin_code")
        self.assertEqual(roles["Via"], "via_code")
        self.assertEqual(roles["To"], "destination_code")
        self.assertEqual(roles["40HC"], "cost_40hc")
        res = run(t, maps, resolved=ports("USCHI", "CNSHA", "USNYC"), cfg={"company_id": 1030})
        c = {x["label"]: x for x in res["routes"][0]["containers"]}
        self.assertEqual(c["20'"]["total"], 1000 + 15 + 125)      # OCE 100 → 125 (amountMap)
        self.assertEqual(c["40HC"]["total"], 1600 + 15)          # OCE "NA" en 40HC
        self.assertIn("<table", c["20'"]["note"])                 # recargos como tabla en el comentario


if __name__ == "__main__":
    unittest.main()
