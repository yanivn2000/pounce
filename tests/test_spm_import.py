"""Tests for the SPM (3PL UK) stock import: the Excel report SPM sends
(Client, SKU, Name, StockLevel) and the older CSV export (OnHand, InTransit,
OnOrder) (db/inventory.py import_spm_csv).

Run from the repo root:  python3 -m unittest tests.test_spm_import

Synthetic SKUs on a temporary DB (tests.test_shipments_on_the_way.Base); the
app's own DB file is never opened.
"""
import io
import unittest
from unittest import mock

import pandas as pd

from db import inventory as inv                # noqa: E402
from tests.test_shipments_on_the_way import Base   # noqa: E402

DAY = "2031-03-10"


class Upload(io.BytesIO):
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def xlsx(rows, title=None) -> bytes:
    """An .xlsx like SPM's report: optional title row, then the header."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    if title:
        ws.append([title])
    for r in rows:
        ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


class SpmImport(Base):
    def setUp(self):
        super().setUp()
        for sku, asin in (("SKU_01", "A1"), ("SKU_02", "A2")):
            self.conn.execute("INSERT INTO sku_asin_map (sku, asin) VALUES (?, ?)", (sku, asin))
        self.conn.commit()

    def stored(self):
        return {r[0]: (r[1], r[2]) for r in self.conn.execute(
            "SELECT asin, units_available, units_inbound FROM inventory_snapshots "
            "WHERE location = '3PL_UK' AND snapshot_date = ?", (DAY,))}

    def test_the_report_spm_sends(self):
        data = xlsx([["Client", "SKU", "Name", "StockLevel"],
                     ["Client Co", "SKU_01", "Mug one", 264],
                     ["Client Co", "sku 02", "Mug two", 0],          # case / space slip
                     ["Client Co", "SKU_09", "Unknown", 5]], title="Inventory export")
        n, w, unmapped = inv.import_spm_csv(Upload(data, "SPM.xlsx"), DAY)
        self.assertEqual(n, 2)
        self.assertEqual(unmapped, ["SKU_09"])
        self.assertEqual(self.stored(), {"A1": (264, 0), "A2": (0, 0)})

    def test_the_older_csv_export(self):
        csv = b"SKU,Name,OnHand,InTransit,OnOrder\nSKU_01,Mug one,10,3,2\nSKU_02,Mug two,4,,\n"
        n, w, unmapped = inv.import_spm_csv(Upload(csv, "spm.csv"), DAY)
        self.assertEqual((n, unmapped), (2, []))
        self.assertEqual(self.stored(), {"A1": (10, 5), "A2": (4, 0)})

    def test_no_stock_column_is_refused(self):
        csv = b"SKU,Name,Qty Shipped\nSKU_01,Mug one,10\n"
        n, w, unmapped = inv.import_spm_csv(Upload(csv, "spm.csv"), DAY)
        self.assertEqual(n, 0)
        self.assertIn("No stock column", w[0])
        self.assertEqual(self.stored(), {})

    def test_excel_97_goes_to_xlrd(self):
        frame = pd.DataFrame([["Client", "SKU", "Name", "StockLevel"],
                              ["Client Co", "SKU_01", "Mug one", "7"]])
        with mock.patch.object(inv.pd, "read_excel", return_value=frame) as rd:
            n, w, _ = inv.import_spm_csv(Upload(inv._OLE2_MAGIC + b"\0" * 64, "SPM.xlt"), DAY)
        self.assertEqual(rd.call_args.kwargs["engine"], "xlrd")
        self.assertEqual((n, self.stored()), (1, {"A1": (7, 0)}))


if __name__ == "__main__":
    unittest.main()
