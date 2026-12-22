"""Tests for Walmart WFS stock (location WFS_US): the report import
(db/inventory.py import_wfs_report) and the Cash forecast basis
(db/cashflow_module.py — WFS stock counted, a WFS shipment matched to it).

Run from the repo root:  python3 -m unittest tests.test_wfs_stock

Synthetic products and a synthetic calendar on a temporary DB.
"""
import io
from datetime import date, timedelta

import openpyxl

from tests.test_shipments_on_the_way import Base, Y   # quiets streamlit's logger first
from db import cashflow_module as cf                    # noqa: E402
from db.inventory import import_wfs_report              # noqa: E402

HEAD = ["Item name", "GTIN", "Item ID", "SKU", "Status", "Daily sales", "Daily units sold",
        "Available units", "Reserved units", "Inbound units", "Unavailable units", "Aged units"]


def report(rows):
    """A Walmart-shaped .xlsx: rows = [(sku, available, reserved, inbound, unavailable)]."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEAD)
    for sku, av, rs, ib, un in rows:
        ws.append([f"Mug {sku}", "000", "1", sku, "In Stock", "$1.00", 0.5, av, rs, ib, un, 0])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class WfsImport(Base):
    def snap(self, day):
        return {r[0]: tuple(r[1:]) for r in self.conn.execute(
            "SELECT asin, units_available, units_reserved, units_inbound, units_unsellable "
            "FROM inventory_snapshots WHERE location='WFS_US' AND snapshot_date=?", (day,))}

    def test_imports_by_catalog_sku(self):
        n, w, unmapped = import_wfs_report(report([("S1", 30, 2, 5, 1), ("s2", 7, 0, 0, 0)]),
                                           f"{Y}-03-10")
        self.assertEqual((n, unmapped), (2, []))
        self.assertEqual(self.snap(f"{Y}-03-10"), {"A1": (30, 2, 5, 1), "A2": (7, 0, 0, 0)})

    def test_unknown_sku_is_reported_not_imported(self):
        n, _, unmapped = import_wfs_report(report([("S1", 3, 0, 0, 0), ("NOPE", 9, 0, 0, 0)]),
                                           f"{Y}-03-10")
        self.assertEqual((n, unmapped), (1, ["NOPE"]))

    def test_refuses_a_file_without_the_units_columns(self):
        wb = openpyxl.Workbook()
        wb.active.append(["SKU", "Name"])
        wb.active.append(["S1", "x"])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        n, w, _ = import_wfs_report(buf, f"{Y}-03-10")
        self.assertEqual(n, 0)
        self.assertTrue(w and "Not a Walmart" in w[0])
        self.assertEqual(self.snap(f"{Y}-03-10"), {})


class WfsInBasis(Base):
    def test_wfs_stock_counts_in_the_stock_value(self):
        self.reports_now()
        import_wfs_report(report([("S1", 30, 2, 0, 1)]), f"{Y}-03-10")
        b = self.basis()
        self.assertEqual(b["units_by_location"]["WFS_US"], {"A1": 30})   # available + inbound
        self.assertAlmostEqual(b["by_location"]["WFS_US"], 30 * 2.0)

    def test_a_wfs_shipment_is_matched_in_the_wfs_report_not_amazons(self):
        self.reports_now(f"{Y}-02-01")
        import_wfs_report(report([("S1", 10, 0, 0, 0)]), f"{Y}-02-01")
        self.reports_now()
        import_wfs_report(report([("S1", 10, 0, 40, 0)]), f"{Y}-03-10")   # its 40 inbound
        sid = self.shipment("WFS one", "US", f"{Y}-02-15", {"S1": 4},
                            status="shipped", shipped=f"{Y}-03-01")
        e = self.entry(self.basis(), sid)
        self.assertEqual(e["status"], "arrived")
        self.assertEqual(e["seen"], ("WFS_US", f"{Y}-03-10"))

    def test_an_amazon_us_shipment_is_not_matched_to_wfs_inbound(self):
        self.reports_now(f"{Y}-02-01")
        import_wfs_report(report([("S1", 10, 0, 0, 0)]), f"{Y}-02-01")
        self.reports_now()
        import_wfs_report(report([("S1", 10, 0, 40, 0)]), f"{Y}-03-10")
        sid = self.shipment("AWD one", "US", f"{Y}-02-15", {"S1": 4},
                            status="shipped", shipped=f"{Y}-03-01")
        self.assertEqual(self.entry(self.basis(), sid)["status"], "counted")

    def test_the_runway_counts_no_wfs_stock(self):
        from db.cashflow_module import amazon_basis
        self.reports_now()
        import_wfs_report(report([("S1", 30, 0, 0, 0), ("S2", 5, 0, 0, 0)]), f"{Y}-03-10")
        b = self.basis()
        a = amazon_basis(b)
        self.assertEqual(a["units_by_asin"].get("A1", 0), b["units_by_asin"]["A1"] - 30)
        self.assertEqual(a["units_by_asin"].get("A2", 0), b["units_by_asin"].get("A2", 0) - 5)
        self.assertEqual(b["units_by_location"]["WFS_US"], {"A1": 30, "A2": 5})   # untouched
        plain = {"units_by_asin": {"A1": 3}, "units_by_location": {"FBA_US": {"A1": 3}}}
        self.assertIs(amazon_basis(plain), plain)          # no WFS: the same basis

    def test_a_draft_to_walmart_is_no_amazon_cover(self):
        self.reports_now()
        import_wfs_report(report([("S1", 30, 0, 0, 0)]), f"{Y}-03-10")
        self.shipment("Walmart spring", "US", f"{Y}-03-11", {"S1": 100})
        b = self.basis()
        self.assertEqual(b["incoming_units_by_asin"], {"A1": 1000})          # value: counted
        a = cf.amazon_basis(b)
        self.assertEqual(a["incoming_units_by_asin"], {})                    # Amazon: not cover
        self.assertEqual([e for e in a["incoming"] if e.get("to_wfs")], [])
        self.assertNotIn("WFS_US", a["units_by_location"])

    def test_wfs_is_counted_however_old_its_report(self):
        import_wfs_report(report([("S1", 30, 0, 0, 0)]), f"{Y}-02-01")
        self.reports_now()                                  # Amazon round 5 weeks later
        b = self.basis()
        self.assertEqual(b["units_by_location"]["WFS_US"], {"A1": 30})
        self.assertNotIn("WFS_US", [x["location"] for x in b["stale"]])

    def test_walmart_reserved_is_not_amazons(self):
        self.reports_now()
        import_wfs_report(report([("S1", 30, 7, 0, 0)]), f"{Y}-03-10")
        self.assertEqual(self.basis()["reserved"]["units"], 0)

    def test_amazon_sales_never_come_off_walmart_stock(self):
        from db.occasions import stock_now
        today = date.today()
        day = (today - timedelta(days=5)).isoformat()
        self.report("FBA_US", day, {"A1": (100, 0, 0)})
        self.report("AWD_US", day, {"A1": (50, 0, 0)})
        import_wfs_report(report([("S1", 300, 0, 0, 0)]), day)
        self.conn.execute(
            "INSERT INTO orders (order_id, order_date, asin, marketplace, quantity, order_status) "
            "VALUES ('T-1', ?, 'A1', 'amazon.com', 200, 'Shipped')",
            ((today - timedelta(days=4)).isoformat(),))
        self.conn.execute(
            "INSERT INTO orders (order_id, order_date, asin, marketplace, quantity, order_status) "
            "VALUES ('T-2', ?, 'A1', 'amazon.com', 0, 'Shipped')", (today.isoformat(),))
        self.conn.commit()
        b = self.basis()
        now = stock_now(b, conn=self.conn, today=today)
        self.assertEqual(now["onhand"]["A1"], 300)          # Amazon's 150 sold out; WFS whole
        self.assertEqual(stock_now(cf.amazon_basis(b), conn=self.conn,
                                   today=today)["onhand"].get("A1", 0), 0)

    def test_goes_to_wfs(self):
        self.assertTrue(cf.goes_to_wfs("WFS - APR", None))
        self.assertTrue(cf.goes_to_wfs("US", "Walmart DC 123"))
        self.assertFalse(cf.goes_to_wfs("AWD APR", "Amazon AWD"))


if __name__ == "__main__":
    import unittest
    unittest.main()
