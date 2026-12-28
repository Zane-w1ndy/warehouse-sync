"""v5.8 容量和追溯回归，所有数据库与恢复副本均在独立临时目录。"""
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import uuid

from server import AppError, WarehouseStore, build_server
if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection


class V58Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "v58.db"
        clock = patch.object(WarehouseStore, "_today", return_value="2032-02-28")
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.store = WarehouseStore(self.db, seed=False)
        self.part = self.store.create_part(dict(code="P", name="轴承", unit="个", unit_price=2))["id"]
        self.loc = self.store.create_location(dict(code="L", name="货架", capacity=10))
        self.server = None

    def dump(self):
        with self.store.connect() as conn:
            return list(conn.iterdump())

    def inbound(self, quantity, **extra):
        return self.store.add_movement(self.part, dict(kind="inbound", quantity=quantity,
            location_id=self.loc["id"], batch="B", **extra))

    def reject(self, action, status=409):
        before = self.dump()
        with self.assertRaises(AppError) as caught:
            action()
        self.assertEqual(caught.exception.status, status)
        self.assertIn("容量", str(caught.exception))
        self.assertEqual(self.dump(), before)

    def start_http(self, locked=False):
        self.server = build_server("127.0.0.1", 0, db_path=self.db, password=uuid.uuid4().hex if locked else "")
        self.store = self.server.warehouse_store
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, path, status=200, method="GET", payload=None):
        with closing(http_connection(self.server)) as client:
            client.request(method, path, body=json.dumps(payload) if payload is not None else None,
                           headers={"Content-Type": "application/json"})
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, (path, body))
            if path.split("?")[0].endswith(".csv") and status == 200:
                self.assertEqual(response.getheader("Content-Disposition"), 'attachment; filename="location-utilization.csv"')
                self.assertEqual(body[:3], b"\xef\xbb\xbf")
                return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))
            return json.loads(body)

    def trace(self, batch="B", **extra):
        return self.store.part_trace(self.part, batch=batch, **extra)

    def assert_balance(self, report, expected):
        balance = 0
        for event in report["items"]:
            balance += event["delta"]
            self.assertEqual(event["balance"], balance)
        self.assertEqual((balance, report["current_quantity"]), (expected, expected))

    def test_capacity_migration_old_schema_and_idempotent_startup(self):
        with self.store.connect() as conn:
            conn.execute("ALTER TABLE locations DROP COLUMN capacity")
        self.store = WarehouseStore(self.db, seed=False)
        with self.store.connect() as conn:
            self.assertEqual([r[1] for r in conn.execute("PRAGMA table_info(locations)")].count("capacity"), 1)
            schema = list(conn.execute("SELECT sql FROM sqlite_master ORDER BY name"))
        self.store.update_location(self.loc["id"], {"capacity": 7})
        version = self.store.current_version()
        reopened = WarehouseStore(self.db, seed=False)
        self.assertEqual(next(r for r in reopened.list_locations() if r["code"] == "L")["capacity"], 7)
        self.assertEqual(reopened.current_version(), version)
        with reopened.connect() as conn:
            self.assertEqual([tuple(r) for r in conn.execute("SELECT sql FROM sqlite_master ORDER BY name")], [tuple(r) for r in schema])

    def test_capacity_old_backup_restore_migrates(self):
        old = Path(self.db).with_name("old.db")
        with closing(sqlite3.connect(old)) as target, closing(sqlite3.connect(self.db)) as source:
            with target:
                source.backup(target)
                target.execute("ALTER TABLE locations DROP COLUMN capacity")
        self.store.restore_from_bytes(old.read_bytes())
        self.assertEqual([r["capacity"] for r in self.store.list_locations()], [None, None])

    def test_capacity_create_update_preserve_clear_and_tree(self):
        updated = self.store.update_location(self.loc["id"], {"name": "新货架"})
        self.assertEqual((updated["name"], updated["capacity"]), ("新货架", 10))
        self.assertEqual(self.store.location_tree()["tree"][0]["children"][0]["capacity"], 10)
        self.assertIsNone(self.store.update_location(self.loc["id"], {"capacity": None})["capacity"])
        self.assertEqual(self.store.update_location(self.loc["id"], {"capacity": 1000000000})["capacity"], 1000000000)

    def test_capacity_invalid_values_create_and_update_atomic(self):
        for value in (-1, 0, 1.5, "1", "bad", "", True, False, [], {}, 1000000001):
            with self.subTest(value=value):
                self.reject(lambda: self.store.create_location(dict(code="BAD", capacity=value)), 400)
                self.reject(lambda: self.store.update_location(self.loc["id"], {"capacity": value}), 400)

    def test_capacity_exact_boundary_then_inbound_rejected_atomically(self):
        self.inbound(10)
        self.reject(lambda: self.inbound(1))
        self.assertEqual(self.trace()["current_quantity"], 10)

    def test_capacity_counts_all_parts_and_all_statuses(self):
        self.inbound(3, status="quarantine")
        self.inbound(4, status="expired")
        other = self.store.create_part(dict(code="Q", name="另一零件"))["id"]
        self.store.add_movement(other, dict(kind="inbound", quantity=3, location_id=self.loc["id"]))
        self.reject(lambda: self.inbound(1))

    def test_capacity_null_unlimited_and_excludes_child_locations(self):
        self.store.update_location(self.loc["id"], {"capacity": None})
        self.inbound(100)
        self.store.create_location(dict(code="CHILD", parent_id=self.loc["id"], capacity=2))
        self.store.add_movement(self.part, dict(kind="inbound", quantity=2, location_code="CHILD"))
        self.store.update_location(self.loc["id"], {"capacity": 101})
        self.inbound(1)
        report = {r["code"]: r for r in self.store.location_utilization()["items"]}
        self.assertEqual((report["L"]["quantity"], report["CHILD"]["quantity"]), (101, 2))

    def test_capacity_transfer_rejected_rolls_back_source_and_expiry(self):
        self.store.add_movement(self.part, dict(kind="inbound", quantity=8, batch="B"))
        self.inbound(5)
        self.reject(lambda: self.store.transfer(dict(part_id=self.part, quantity=6,
            source_location="DEFAULT", target_location="L", batch="B")))

    def test_capacity_batch_receipt_entire_document_atomic(self):
        self.reject(lambda: self.store.receive_batch(dict(lines=[
            dict(part_id=self.part, quantity=3, location_code="DEFAULT"),
            dict(part_id=self.part, quantity=11, location_code="L")], freight=0)))

    def test_capacity_initial_stock_creation_atomic(self):
        self.reject(lambda: self.store.create_part(dict(code="TOO", name="过量", stock=11, location="L")))

    def test_capacity_rejection_rolls_back_expiry_refresh_and_audit(self):
        self.inbound(10)
        other = self.store.create_part(dict(code="EX", name="到期品"))["id"]
        self.store.add_movement(other, dict(kind="inbound", quantity=2, expiry_date="2032-02-28"))
        self.clock.return_value = "2032-02-29"
        self.reject(lambda: self.inbound(1))

    def test_capacity_inventory_gain_atomic(self):
        self.inbound(8)
        self.reject(lambda: self.store.adjust_stock(self.part, dict(stock=11, location_id=self.loc["id"])))

    def test_capacity_count_post_entire_document_atomic(self):
        self.inbound(8)
        sheet = self.store.create_count_sheet({"location_id": self.loc["id"]})
        self.reject(lambda: self.store.post_count_sheet(sheet["id"], {"lines": [
            {"line_id": sheet["lines"][0]["id"], "counted_quantity": 11}]}))

    def test_capacity_csv_conflict_rolls_back_earlier_rows(self):
        self.inbound(8)
        self.reject(lambda: self.store.import_parts_csv("code,name,stock,location\nNEW,新建,1,DEFAULT\nP,被回滚,11,L\n", apply_stock=True))

    def test_capacity_loan_return_rejected_without_return_progress(self):
        self.inbound(10)
        loan = self.store.create_loan(dict(part_id=self.part, quantity=3, batch="B", borrower="甲", location_id=self.loc["id"]))["loan"]
        self.inbound(3)
        self.reject(lambda: self.store.return_loan(loan["id"], {"quantity": 1}))

    def test_capacity_overfull_outbound_transfer_out_and_status_allowed(self):
        self.inbound(10)
        self.store.update_location(self.loc["id"], {"capacity": 1})
        self.store.release_quarantine(dict(part_id=self.part, location_id=self.loc["id"], quantity=2,
                                          from_status="available", to_status="quarantine"))
        self.store.add_movement(self.part, dict(kind="outbound", quantity=2, location_id=self.loc["id"], batch="B"))
        self.store.transfer(dict(part_id=self.part, quantity=1, source_location="L", target_location="DEFAULT", batch="B"))
        report = {r["code"]: r for r in self.store.location_utilization()["items"]}
        self.assertEqual((report["L"]["quantity"], report["DEFAULT"]["quantity"]), (7, 1))

    def test_utilization_threshold_null_and_overfull(self):
        self.inbound(9)
        report = self.store.location_utilization()
        row = next(r for r in report["items"] if r["code"] == "L")
        self.assertEqual((row["quantity"], row["utilization"], row["utilization_pct"], row["near_capacity"], row["over_capacity"]), (9, .9, 90, True, False))
        self.assertEqual(report["unlimited_locations"], ["DEFAULT"])
        self.assertIsNone(report["items"][0]["utilization"])
        self.store.update_location(self.loc["id"], {"capacity": 8})
        self.assertEqual(self.store.location_utilization()["totals"]["over_capacity_count"], 1)

    def test_utilization_readonly_preserves_expired_unconverted_rows(self):
        self.inbound(2, expiry_date="2032-02-28")
        self.clock.return_value = "2032-02-29"
        before = self.dump()
        self.assertEqual(self.store.location_utilization()["totals"]["quantity"], 2)
        self.store.export_location_utilization_csv()
        self.assert_balance(self.trace(), 2)
        self.assertEqual(self.dump(), before)

    def test_utilization_csv_formula_guard_and_same_values(self):
        self.store.create_location(dict(code="=L", name="@货架", capacity=1))
        rows = list(csv.DictReader(io.StringIO(self.store.export_location_utilization_csv())))
        self.assertEqual((rows[0]["库位编码"], rows[0]["库位名称"], rows[0]["容量"], rows[0]["当前在库量"]), ("'=L", "'@货架", "1", "0"))
        unlimited = next(r for r in rows if r["库位编码"] == "DEFAULT")
        self.assertEqual((unlimited["容量"], unlimited["利用率(%)"]), ("", ""))

    def test_trace_transfer_multiple_batches_serials_and_outbound_conserve(self):
        self.inbound(6, serial_no="S1", unit_cost=3)
        self.store.add_movement(self.part, dict(kind="inbound", quantity=2, batch="OTHER", location_id=self.loc["id"], serial_no="S2"))
        self.store.transfer(dict(part_id=self.part, quantity=4, source_location="L", target_location="DEFAULT", batch="B"))
        self.store.add_movement(self.part, dict(kind="outbound", quantity=1, batch="B", location_code="DEFAULT"))
        report = self.trace()
        self.assert_balance(report, 5)
        self.assertEqual([e["delta"] for e in report["items"]], [6, -4, 4, -1])
        self.assertEqual([e["balance"] for e in report["items"]], [6, 2, 6, 5])
        self.assertEqual(report["items"][1]["source_location"]["code"], "L")
        self.assertEqual(report["items"][2]["target_location"]["code"], "DEFAULT")
        self.assertEqual(report["items"][2]["unit_cost"], 3)
        self.assert_balance(self.store.part_trace(self.part, serial="S1"), 5)
        self.assert_balance(self.trace("OTHER"), 2)

    def test_trace_count_gain_loss_and_reversal_conserve(self):
        self.inbound(5)
        sheet = self.store.create_count_sheet({"location_id": self.loc["id"]})
        self.store.post_count_sheet(sheet["id"], {"lines": [{"line_id": sheet["lines"][0]["id"], "counted_quantity": 7}]})
        self.store.reverse_count_sheet(sheet["id"])
        sheet2 = self.store.create_count_sheet({"location_id": self.loc["id"]})
        self.store.post_count_sheet(sheet2["id"], {"lines": [{"line_id": sheet2["lines"][0]["id"], "counted_quantity": 3}]})
        report = self.trace()
        self.assert_balance(report, 3)
        self.assertEqual([e["delta"] for e in report["items"]], [5, 2, -2, -2])

    def test_trace_quarantine_release_expiry_and_merge_conserve(self):
        self.inbound(2, expiry_date="2032-02-28")
        self.inbound(3, expiry_date="2032-02-28", status="quarantine")
        self.store.release_quarantine(dict(part_id=self.part, batch="B", location_id=self.loc["id"], quantity=1))
        self.clock.return_value = "2032-02-29"
        self.store.update_location(self.loc["id"], {"capacity": 1})
        with self.store.connect() as conn:
            self.store._refresh_expired_conn(conn)
        report = self.trace()
        self.assert_balance(report, 5)
        self.assertEqual([e["kind"] for e in report["items"]], ["inbound", "inbound", "release", "expire"])
        self.assertEqual([(e["from_status"], e["status"], e["delta"]) for e in report["items"] if e["direction"] == "status"],
                         [("quarantine", "available", 0), ("available", "expired", 0)])

    def test_trace_loan_and_partial_return_conserve(self):
        self.inbound(6, serial_no="S")
        loan = self.store.create_loan(dict(part_id=self.part, quantity=4, borrower="甲", batch="B", location_id=self.loc["id"]))["loan"]
        self.store.return_loan(loan["id"], {"quantity": 2})
        report = self.store.part_trace(self.part, serial="S")
        self.assert_balance(report, 4)
        self.assertEqual([e["delta"] for e in report["items"]], [6, -4, 2])

    def test_trace_opening_stock_and_empty_results(self):
        part = self.store.create_part(dict(code="OLD", name="期初", stock=4, batch="OLD"))
        report = self.store.part_trace(part["id"], batch="OLD")
        self.assert_balance(report, 4)
        self.assertEqual((report["items"][0]["kind"], report["history_complete"], report["opening_quantity"]), ("initial_stock", True, 0))
        self.assertEqual(self.trace("NONE")["items"], [])

    def test_trace_legacy_opening_explicitly_marks_inferred_balance(self):
        part = self.store.create_part(dict(code="OLD", name="旧期初", stock=4, batch="OLD"))
        with self.store.connect() as conn:
            row = conn.execute("SELECT id,payload FROM audit_logs WHERE action='create' AND entity_id=?", (part["id"],)).fetchone()
            payload = json.loads(row["payload"])
            del payload["items"]
            conn.execute("UPDATE audit_logs SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        report = self.store.part_trace(part["id"], batch="OLD")
        self.assert_balance(report, 4)
        self.assertEqual((report["items"][0]["kind"], report["items"][0]["inferred"], report["history_complete"]),
                         ("opening_balance", True, False))

    def test_trace_legacy_movement_without_items(self):
        self.inbound(4)
        self.store.add_movement(self.part, dict(kind="loss", quantity=1, batch="B", location_id=self.loc["id"]))
        with self.store.connect() as conn:
            conn.execute("DELETE FROM movement_items")
        report = self.trace()
        self.assert_balance(report, 3)
        self.assertEqual([e["delta"] for e in report["items"]], [4, -1])

    def test_http_capacity_success_and_invalid_values(self):
        self.start_http()
        row = self.request("/api/locations", 201, "POST", {"code": "HTTP", "capacity": 1})
        self.assertEqual(row["capacity"], 1)
        self.assertIsNone(self.request(f"/api/locations/{row['id']}", 200, "PUT", {"capacity": None})["capacity"])
        self.assertIn("容量", self.request("/api/locations", 400, "POST", {"code": "BAD", "capacity": True})["error"])
        self.inbound(10)
        before = self.dump()
        self.request(f"/api/parts/{self.part}/movements", 409, "POST", {"kind": "inbound", "quantity": 1, "location_code": "L"})
        self.assertEqual(self.dump(), before)

    def test_http_trace_validation_404_empty_and_readonly(self):
        self.start_http()
        self.inbound(3, serial_no="S")
        before = self.dump()
        for query in ("", "?batch=", "?serial=", "?batch=B&serial=S", "?batch=B&batch=B", "?batch=B&other=", "?unknown=B"):
            with self.subTest(query=query):
                self.assertIn("error", self.request(f"/api/parts/{self.part}/trace" + query, 400))
        self.request("/api/parts/999999/trace?batch=B", 404)
        self.assertEqual(self.request(f"/api/parts/{self.part}/trace?batch=NONE")["items"], [])
        self.assert_balance(self.request(f"/api/parts/{self.part}/trace?serial=S"), 3)
        self.assertEqual(self.dump(), before)

    def test_http_utilization_csv_and_query_validation(self):
        self.start_http()
        self.inbound(9)
        before = self.dump()
        self.assertEqual(self.request("/api/analytics/location-utilization")["totals"]["quantity"], 9)
        rows = self.request("/api/export/location-utilization.csv")
        self.assertEqual(next(r for r in rows if r["库位编码"] == "L")["利用率(%)"], "90.0")
        for path in ("/api/analytics/location-utilization?unknown=", "/api/export/location-utilization.csv?days=1"):
            self.assertIn("error", self.request(path, 400))
        self.assertEqual(self.dump(), before)

    def test_public_gets_preserve_write_permissions(self):
        self.start_http(locked=True)
        before = self.dump()
        self.assertEqual(self.request("/api/analytics/location-utilization")["totals"]["location_count"], 2)
        self.request("/api/export/location-utilization.csv")
        self.assertEqual(self.request(f"/api/parts/{self.part}/trace?batch=NONE")["items"], [])
        self.request("/api/locations", 401, "POST", {"code": "DENIED", "capacity": 3})
        self.request(f"/api/locations/{self.loc['id']}", 401, "PUT", {"capacity": 3})
        self.assertEqual(self.dump(), before)

    def test_frontend_utilization_trace_events_escaping_and_races(self):
        self.inbound(9, serial_no="<序列>")
        self.store.update_location(self.loc["id"], {"name": "<货架>"})
        samples = {"utilization": self.store.location_utilization(), "trace": self.trace(),
                   "empty": self.trace("NONE"), "part": {"id": self.part, "code": "<编码>", "name": "A&B"}}
        result = subprocess.run(["node", str(Path(__file__).with_name("v58_preview.cjs"))], input=json.dumps(samples),
                                capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v5.8 frontend OK", result.stdout)

    def test_trace_same_timestamp_uses_movement_id_before_version(self):
        with patch("server.utc_now", return_value="2032-02-28T10:00:00Z"):
            self.inbound(4)
            self.inbound(2)
        with self.store.connect() as conn:
            conn.execute("UPDATE movements SET version=CASE id WHEN 1 THEN 90 ELSE 80 END")
        before = self.dump()
        report = self.trace()
        self.assertEqual([e["movement_id"] for e in report["items"]], [1, 2])
        self.assertEqual([e["delta"] for e in report["items"]], [4, 2])
        self.assertEqual([e["balance"] for e in report["items"]], [4, 6])
        self.assert_balance(report, 6)
        self.assertEqual(self.dump(), before)

    def test_trace_legacy_expiry_audit_marks_history_incomplete(self):
        self.inbound(2, expiry_date="2032-02-28")
        self.clock.return_value = "2032-02-29"
        with self.store.connect() as conn:
            self.store._refresh_expired_conn(conn)
            row = conn.execute("SELECT id,payload FROM audit_logs WHERE action='expire'").fetchone()
            payload = json.loads(row["payload"])
            del payload["items"]
            conn.execute("UPDATE audit_logs SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        before = self.dump()
        report = self.trace()
        self.assertEqual(report["history_complete"], False)
        self.assertEqual([e["kind"] for e in report["items"]], ["inbound"])
        self.assert_balance(report, 2)
        self.assertEqual(self.dump(), before)
