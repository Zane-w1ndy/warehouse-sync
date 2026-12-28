"""v5.6 借出逾期看板、催还清单和 CSV 导出。"""
from contextlib import closing
import csv
from datetime import date, timedelta
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from server import WarehouseStore, build_server

if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection


REPORT = "/api/loans/overdue"
EXPORT = "/api/export/loans-overdue.csv"
AS_OF = "2024-03-01"


class OverdueLoanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "overdue.db"
        self.store = WarehouseStore(self.db, seed=False)
        self.part = self.store.create_part(dict(code="P1", name="轴套", stock=30, unit="件"))["id"]

    def lend(self, ref, due="2024-02-29", qty=1, borrower="甲组", part=None):
        return self.store.create_loan(dict(
            ref_no=ref, part_id=part or self.part, borrower=borrower, quantity=qty,
            loan_date="2024-01-01", due_date=due,
        ))["loan"]

    def start_http(self):
        self.server = build_server(host="127.0.0.1", port=0, db_path=self.db, password=uuid.uuid4().hex)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, path, status=200, method="GET"):
        with closing(http_connection(self.server)) as client:
            client.request(method, path)
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, path)
            if status == 200 and path.startswith(EXPORT):
                self.assertIn("text/csv", response.getheader("Content-Type"))
                self.assertEqual(response.getheader("Content-Disposition"), 'attachment; filename="loans-overdue.csv"')
                self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
                return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"), newline="")))
            self.assertIn("application/json", response.getheader("Content-Type"))
            return json.loads(body)

    def test_borrower_totals_conserve_remaining(self):
        self.lend("A1", qty=3)
        self.lend("B1", "2024-02-28", 4, "乙组")
        loan = self.lend("A2", "2024-02-20", 5)
        self.store.return_loan(loan["id"], {"quantity": 2})
        self.start_http()
        report = self.request(f"{REPORT}?as_of={AS_OF}")
        self.assertEqual([r["ref_no"] for r in report["items"]], ["A2", "B1", "A1"])
        self.assertEqual(report["by_borrower"], [
            dict(borrower="甲组", loan_count=2, remaining=6, earliest_due_date="2024-02-20", max_days_overdue=10),
            dict(borrower="乙组", loan_count=1, remaining=4, earliest_due_date="2024-02-28", max_days_overdue=2),
        ])
        self.assertEqual(report["totals"], dict(loan_count=3, borrower_count=2, remaining=10, max_days_overdue=10))
        self.assertEqual(sum(g["remaining"] for g in report["by_borrower"]),
                         sum(s["remaining"] for loan in report["items"] for s in loan["items"]))

    def test_partial_return_preserves_only_outstanding_slices(self):
        part = self.store.create_part(dict(code="P2", name="轴承", stock=3, batch="A", serial_no="S1",
                                           expiry_date="2090-01-01"))["id"]
        for batch, serial in [("B", "S2"), ("C", "S3")]:
            self.store.add_movement(part, dict(kind="inbound", quantity=2, batch=batch, serial_no=serial))
        loan = self.lend("L2", qty=7, part=part)
        other = self.store.create_location(dict(code="L2", name="归还库位"))
        self.store.return_loan(loan["id"], dict(serial_no="S2", location_id=other["id"]))
        self.store.return_loan(loan["id"], dict(batch="A", quantity=1))
        report = self.store.overdue_loans(AS_OF)
        self.assertEqual(len(report["items"]), 1)
        row = report["items"][0]
        self.assertEqual((row["id"], row["code"], row["name"], row["status"]), (loan["id"], "P2", "轴承", "partial"))
        self.assertEqual((row["quantity"], row["returned_quantity"], row["remaining"]), (7, 3, 4))
        self.assertCountEqual([(s["batch"], s["serial_no"], s["location_code"], s["expiry_date"], s["remaining"])
                               for s in row["items"]], [("A", "S1", "DEFAULT", "2090-01-01", 2),
                                                        ("C", "S3", "DEFAULT", "", 2)])
        self.assertEqual(report["by_borrower"][0]["remaining"], 4)
        self.assertEqual(report["by_borrower"][0]["loan_count"], 1)
        self.start_http()
        rows = self.request(f"{EXPORT}?as_of={AS_OF}")
        self.assertEqual([r["未还数量"] for r in rows], ["4"])
        self.assertIn("S3", rows[0]["未还明细"])
        self.assertNotIn("S2", rows[0]["未还明细"])

    def test_returned_undated_and_future_loans_excluded(self):
        loan = self.lend("DONE", qty=2)
        self.store.return_loan(loan["id"])
        self.lend("NO-DATE", "")
        self.lend("LATER", "2024-03-02")
        self.lend("OPEN")
        report = self.store.overdue_loans(AS_OF, days=0)
        self.assertEqual([r["ref_no"] for r in report["items"]], ["OPEN"])
        self.assertEqual(report["totals"]["remaining"], 1)

    def test_as_of_leap_day_and_inclusive_threshold(self):
        self.lend("EDGE", "2024-02-28", 2)
        self.lend("RECENT")
        self.start_http()
        query = f"?as_of={AS_OF}&days=2"
        report = self.request(REPORT + query)
        self.assertEqual([(l["ref_no"], l["days_overdue"]) for l in report["items"]], [("EDGE", 2)])
        self.assertEqual([r["借出单号"] for r in self.request(EXPORT + query)], ["EDGE"])
        self.assertEqual(self.request(REPORT + "?as_of=2024-02-29&days=2")["items"], [])

    def test_zero_days_includes_due_today_only_at_boundary(self):
        self.lend("DUE", AS_OF)
        self.lend("TOMORROW", "2024-03-02")
        self.start_http()
        self.assertEqual(self.request(f"{REPORT}?as_of={AS_OF}")["items"], [])
        report = self.request(f"{REPORT}?as_of={AS_OF}&days=0")
        self.assertEqual(report["days"], 0)
        self.assertEqual([(l["ref_no"], l["days_overdue"], l["overdue"]) for l in report["items"]],
                         [("DUE", 0, False)])

    def test_default_date_matches_existing_overdue_filter(self):
        today = date.today()
        self.lend("TODAY", today.isoformat())
        self.lend("PAST", (today - timedelta(days=1)).isoformat())
        self.start_http()
        report = self.request(REPORT)
        old = self.request("/api/loans?overdue=1")
        self.assertEqual((report["as_of"], report["days"]), (today.isoformat(), 1))
        self.assertEqual([r["ref_no"] for r in report["items"]], ["PAST"])
        self.assertEqual([r["id"] for r in report["items"]], [r["id"] for r in old["items"]])

    def test_invalid_dates_rejected_by_json_and_csv(self):
        self.start_http()
        for path in (REPORT, EXPORT):
            for day in ("", "2023-02-29", "2024-02-30", "20240301", "2024-3-1", "2024-03-01T00:00"):
                with self.subTest(path=path, day=day):
                    self.assertIn("as_of", self.request(path + "?as_of=" + day, 400)["error"])

    def test_invalid_days_rejected_and_large_threshold_safe(self):
        self.lend("OLD")
        self.start_http()
        for value in ("", "-1", "1.5", "abc", "1&days=0"):
            with self.subTest(value=value):
                self.assertIn("days", self.request(REPORT + "?days=" + value, 400)["error"])
        self.assertIn("days", self.request(EXPORT + "?days=-2", 400)["error"])
        self.assertEqual(self.request(REPORT + "?days=9999999999")["items"], [])

    def test_empty_report_and_csv_headers(self):
        report = self.store.overdue_loans(AS_OF)
        self.assertEqual((report["items"], report["by_borrower"]), ([], []))
        self.assertEqual(report["totals"], dict(loan_count=0, borrower_count=0, remaining=0, max_days_overdue=0))
        self.assertIn("预计归还日", report["formula"])
        self.assertIn("未还量", report["formula"])
        rows = list(csv.reader(io.StringIO(self.store.export_overdue_loans_csv(AS_OF))))
        self.assertEqual(len(rows), 1)
        self.assertIn("未还数量", rows[0])

    def test_csv_formula_guard_and_fixed_filename(self):
        part = self.store.create_part(dict(code="+12", name='-轴套,"小"\n型号', stock=2, unit="@件",
                                           location="=2+2", batch="末批"))["id"]
        self.lend("=1+2", qty=2, borrower="\ufeff  @甲组", part=part)
        self.start_http()
        rows = self.request(f"{EXPORT}?as_of={AS_OF}")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual([row[k] for k in ("借出单号", "借用人", "零部件编码", "零部件名称", "单位", "借出库位")],
                         ["'=1+2", "'\ufeff  @甲组", "'+12", """'-轴套,"小"\n型号""", "'@件", "'=2+2"])
        self.assertTrue(row["未还明细"].startswith("'=2+2"))
        self.assertEqual((row["未还数量"], row["逾期天数"]), ("2", "1"))
        self.assertEqual(self.request(f"{REPORT}?as_of={AS_OF}")["items"][0]["ref_no"], "=1+2")

    def test_auth_matches_loan_reads_while_writes_rejected(self):
        self.lend("PUBLIC")
        self.start_http()
        self.assertEqual(self.request("/api/auth/status"), {"required": True, "authenticated": False})
        self.assertEqual(self.request("/api/loans")["items"][0]["ref_no"], "PUBLIC")
        self.assertEqual(self.request(f"{REPORT}?as_of={AS_OF}")["items"][0]["ref_no"], "PUBLIC")
        self.assertEqual(self.request(f"{EXPORT}?as_of={AS_OF}")[0]["借出单号"], "PUBLIC")
        self.assertIn("error", self.request("/api/loans", 401, "POST"))

    def test_read_only_even_with_expiring_stock(self):
        self.lend("READ")
        self.store.create_part(dict(code="STALE", name="库存", stock=2, expiry_date="2090-01-01"))
        self.start_http()
        with self.store.connect() as conn, patch.object(self.server.warehouse_store, "_today", return_value="2090-01-02"):
            before = list(conn.iterdump())
            self.assertEqual(self.request(REPORT)["totals"]["remaining"], 1)
            self.assertEqual(len(self.request(EXPORT)), 1)
            self.assertEqual(list(conn.iterdump()), before)

    def test_missing_legacy_slices_no_fabrication(self):
        loan = self.lend("LEGACY", qty=3)
        self.store.return_loan(loan["id"], {"quantity": 1})
        with self.store.connect() as conn:
            conn.execute("DELETE FROM loan_items WHERE loan_id=?", (loan["id"],))
        row = self.store.overdue_loans(AS_OF)["items"][0]
        self.assertEqual((row["remaining"], row["items"]), (2, []))
        self.assertEqual(self.store.get_loan(loan["id"])["items"], [])

    def test_inconsistent_slices_block_inaccurate_reminders(self):
        loan = self.lend("CHECK", qty=3)
        self.start_http()
        with self.store.connect() as conn:
            conn.execute("UPDATE loan_items SET returned_quantity=1 WHERE loan_id=?", (loan["id"],))
        for path in (REPORT, EXPORT):
            self.assertIn("不一致", self.request(f"{path}?as_of={AS_OF}", 409)["error"])

    def test_board_filters_export_and_escaped_content(self):
        samples = {"empty": self.store.overdue_loans(AS_OF)}
        part = self.store.create_part(dict(code="<编号>", name="A&B", stock=2, batch="<批次>"))["id"]
        self.lend("<单号>", AS_OF, 2, "<借用人>", part)
        samples["due"] = self.store.overdue_loans(AS_OF, days=0)
        result = subprocess.run(["node", str(Path(__file__).with_name("overdue_preview.cjs"))],
                                input=json.dumps(samples), encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
