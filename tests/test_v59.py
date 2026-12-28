"""v5.9 真实分析回归，只使用独立临时目录数据库。"""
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
import uuid

from server import AppError, WarehouseStore, build_server
if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection


class V59Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "analysis.db"
        clock = patch.object(WarehouseStore, "_today", return_value="2032-03-15")
        clock.start()
        self.addCleanup(clock.stop)
        with patch("server.utc_now", return_value="2031-11-01T12:00:00Z"):
            self.store = WarehouseStore(self.db, seed=False)
            self.part = self.store.create_part({"code": "P", "name": "轴承", "unit": "个"})["id"]
        self.location = next(r["id"] for r in self.store.list_locations() if r["code"] == "DEFAULT")

    def move(self, stamp, quantity, kind="inbound", batch="B"):
        with patch("server.utc_now", return_value=stamp + "T12:00:00Z"):
            return self.store.add_movement(self.part, {"kind": kind, "quantity": quantity,
                "batch": batch, "location_id": self.location})

    def dump(self):
        with self.store.connect() as conn:
            return list(conn.iterdump())

    def item(self, days=30, cover=30):
        return self.store.slow_moving(days, cover)["items"][0]

    def flow_fixture(self):
        self.move("2032-01-01", 10)
        self.move("2032-01-31", 2, "outbound")
        self.move("2032-03-01", 4)
        self.move("2032-03-15", 3, "outbound")

    def raw_event(self, kind, quantity, direction=None):
        # 覆盖旧库或未来扩展中的未知类型，报告必须明确展示，不能静默丢弃。
        with self.store.connect() as conn:
            conn.execute("PRAGMA ignore_check_constraints=ON")
            cursor = conn.execute("""INSERT INTO movements(part_id,kind,quantity,operator,version,created_at,batch)
                VALUES(?,?,?,?,?,?,?)""", (self.part, kind, quantity, "fixture", 100, "2032-03-10T12:00:00Z", "B"))
            if direction:
                conn.execute("""INSERT INTO movement_items(movement_id,direction,location_id,batch,quantity)
                    VALUES(?,?,?,?,?)""", (cursor.lastrowid, direction, self.location, "B", quantity))
            delta = quantity if direction == "in" else -quantity if direction == "out" else quantity
            conn.execute("UPDATE stock_items SET quantity=quantity+? WHERE part_id=? AND batch='B'", (delta, self.part))

    def start_http(self, locked=False):
        server = build_server("127.0.0.1", 0, db_path=self.db, password=uuid.uuid4().hex if locked else "")
        self.store = server.warehouse_store
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, path, status=200, method="GET", payload=None):
        with closing(http_connection(server)) as client:
            client.request(method, path, body=json.dumps(payload) if payload is not None else None,
                           headers={"Content-Type": "application/json"})
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, (path, body))
            if status == 200 and path.split("?")[0].endswith(".csv"):
                filename = path.split("?")[0].rsplit("/", 1)[1]
                self.assertEqual(response.getheader("Content-Disposition"), 'attachment; filename="' + filename + '"')
                self.assertEqual(body[:3], bytes([239, 187, 191]))
                return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))
            return json.loads(body)

    def test_slow_no_outbound_uses_earliest_inbound(self):
        self.move("2032-01-01", 4)
        self.move("2032-02-01", 2)
        row = self.item()
        self.assertEqual((row["basis"], row["basis_date"], row["idle_days"], row["quantity"]), ("earliest_inbound", "2032-01-01", 74, 6))
        self.assertIsNone(row["last_outbound_date"])

    def test_slow_initial_audit_basis(self):
        with patch("server.utc_now", return_value="2032-01-02T12:00:00Z"):
            self.store.create_part({"code": "INIT", "name": "期初", "stock": 3, "batch": "A"})
        report = self.store.slow_moving()
        self.assertEqual([(r["basis"], r["quantity"]) for r in report["items"]], [("initial_stock", 3)])

    def test_slow_zero_consumption_recent_is_overstock(self):
        self.move("2032-03-14", 5)
        row = self.item()
        self.assertEqual((row["category"], row["reasonable_quantity"], row["excess_quantity"]), ("overstock", 0, 5))

    def test_slow_dead_boundary_inclusive(self):
        self.move("2032-02-14", 5)
        self.assertEqual((self.item()["idle_days"], self.item()["category"]), (30, "dead"))

    def test_slow_historical_outbound_is_slow_at_boundary(self):
        self.move("2032-01-01", 8)
        self.move("2032-02-14", 2, "outbound")
        row = self.item()
        self.assertEqual((row["category"], row["idle_days"], row["outbound_qty"], row["history_outbound_qty"]), ("slow", 30, 0, 2))
        self.assertEqual(row["basis"], "last_outbound")

    def test_slow_normal_exact_holding_boundary(self):
        self.move("2032-03-01", 6)
        self.move("2032-03-10", 3, "outbound")
        row = self.item()
        self.assertEqual((row["category"], row["quantity"], row["reasonable_quantity"], row["excess_quantity"]), ("normal", 3, 3, 0))

    def test_slow_recent_outbound_overstock(self):
        self.move("2032-03-01", 6)
        self.move("2032-03-10", 2, "outbound")
        row = self.item()
        self.assertEqual((row["category"], row["idle_days"], row["excess_quantity"]), ("overstock", 5, 2))

    def test_slow_cover_rounds_up_with_replenishment_formula(self):
        self.move("2032-03-14", 6)
        self.move("2032-03-15", 3, "outbound")
        row = self.item(days=2, cover=1)
        self.assertEqual((row["reasonable_quantity"], row["excess_quantity"]), (2, 1))

    def test_slow_window_matches_inclusive_n_days(self):
        self.move("2032-01-01", 10)
        self.move("2032-02-14", 2, "outbound")
        self.move("2032-02-15", 3, "outbound")
        self.assertEqual(self.item()["outbound_qty"], 3)
        self.assertEqual(self.store.slow_moving(30)["start_date"], "2032-02-15")

    def test_slow_loss_and_loan_do_not_inflate_demand(self):
        self.move("2032-03-01", 10)
        self.move("2032-03-10", 2, "loss")
        self.raw_event("loan", 1, "out")
        self.assertEqual((self.item()["outbound_qty"], self.item()["reasonable_quantity"]), (0, 0))

    def test_slow_groups_batches_locations_statuses_and_inactive_parts(self):
        self.move("2032-03-01", 4)
        self.move("2032-03-01", 2, batch="C")
        target = self.store.create_location({"code": "T"})["id"]
        self.store.transfer({"part_id": self.part, "source_location_id": self.location, "target_location_id": target, "quantity": 1, "batch": "B"})
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET status='quarantine' WHERE location_id=?", (target,))
            conn.execute("UPDATE parts SET active=0 WHERE id=?", (self.part,))
        self.assertEqual([(r["batch"], r["quantity"]) for r in self.store.slow_moving()["items"]], [("B", 4), ("C", 2)])

    def test_slow_empty_has_zero_totals(self):
        report = self.store.slow_moving()
        self.assertEqual(report["items"], [])
        self.assertEqual(report["totals"], {"dead": 0, "slow": 0, "overstock": 0, "normal": 0, "count": 0, "quantity": 0, "excess_quantity": 0})

    def test_slow_parameter_validation(self):
        for value in (0, -1, 3651, "", "1.5", "bad", True, 1.5):
            for key in ("days", "cover_days"):
                with self.subTest(value=value, key=key), self.assertRaises(AppError) as error:
                    self.store.slow_moving(**{key: value})
                self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.store.slow_moving(3650, 3650)["days"], 3650)

    def test_reports_and_exports_preserve_entire_database(self):
        self.move("2032-01-01", 4)
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET expiry_date='2032-01-02'")
        before = self.dump()
        self.store.slow_moving()
        self.store.stock_flow()
        self.store.export_slow_moving_csv()
        self.store.export_stock_flow_csv()
        self.assertEqual(self.dump(), before)

    def test_flow_fixed_quantities_and_conservation(self):
        self.flow_fixture()
        report = self.store.stock_flow(3)
        self.assertEqual([(r["inbound_quantity"], r["outbound_quantity"], r["net_change"], r["opening_quantity"], r["closing_quantity"]) for r in report["items"]], [(10, 2, 8, 0, 8), (0, 0, 0, 8, 8), (4, 3, 1, 8, 9)])
        self.assertEqual(report["current_quantity"], 9)
        self.assertEqual(report["history_complete"], True)

    def test_flow_missing_month_has_no_activity(self):
        self.flow_fixture()
        self.assertEqual([r["has_data"] for r in self.store.stock_flow(3)["items"]], [True, False, True])

    def test_flow_cross_year_order(self):
        self.move("2031-12-05", 6)
        rows = self.store.stock_flow(4)["items"]
        self.assertEqual([r["month"] for r in rows], ["2031-12", "2032-01", "2032-02", "2032-03"])
        self.assertEqual([r["closing_quantity"] for r in rows], [6, 6, 6, 6])

    def test_flow_average_and_turnover_fixed_values(self):
        self.flow_fixture()
        rows = self.store.stock_flow(3)["items"]
        self.assertEqual([r["average_inventory"] for r in rows], [4, 8, 8.5])
        self.assertEqual([r["turnover_days"] for r in rows], [62, None, 42.5])
        self.assertEqual([r["period_days"] for r in rows], [31, 29, 15])

    def test_flow_zero_denominator_returns_null(self):
        self.move("2032-03-01", 5)
        self.assertIsNone(self.store.stock_flow(1)["items"][0]["turnover_days"])

    def test_flow_empty_six_months_zero_activity(self):
        rows = self.store.stock_flow()["items"]
        self.assertEqual(len(rows), 6)
        self.assertEqual([r["net_change"] for r in rows], [0, 0, 0, 0, 0, 0])
        self.assertEqual([r["has_data"] for r in rows], [False, False, False, False, False, False])
        self.assertEqual([r["turnover_days"] for r in rows], [None, None, None, None, None, None])

    def test_flow_direction_mapping_and_transfer_zero_net(self):
        self.move("2032-03-01", 10)
        self.move("2032-03-02", 2, "loss")
        self.raw_event("loan", 1, "out")
        self.raw_event("return", 1, "in")
        self.raw_event("adjustment", 2, "in")
        self.raw_event("reversal", 1, "out")
        target = self.store.create_location({"code": "T"})["id"]
        with patch("server.utc_now", return_value="2032-03-11T12:00:00Z"):
            self.store.transfer({"part_id": self.part, "source_location_id": self.location, "target_location_id": target, "quantity": 2, "batch": "B"})
        row = self.store.stock_flow(1)["items"][0]
        self.assertEqual((row["inbound_quantity"], row["outbound_quantity"], row["other_quantity"], row["other_net_quantity"], row["net_change"]), (11, 3, 7, 1, 9))
        self.assertEqual(row["closing_quantity"], 9)

    def test_flow_unknown_kind_with_direction_is_other(self):
        self.move("2032-03-01", 5)
        self.raw_event("future_kind", 3, "in")
        report = self.store.stock_flow(1)
        row = report["items"][0]
        self.assertEqual((row["unknown_kinds"], row["other_quantity"], row["other_net_quantity"], row["closing_quantity"]), (["future_kind"], 3, 3, 8))
        self.assertEqual(report["history_complete"], True)

    def test_flow_unknown_without_direction_marks_insufficient(self):
        self.move("2032-03-01", 5)
        self.raw_event("future_kind", 3)
        report = self.store.stock_flow(1)
        row = report["items"][0]
        self.assertEqual((row["other_quantity"], row["unresolved_quantity"], report["opening_residual"]), (3, 3, 3))
        self.assertEqual(report["history_complete"], False)
        self.assertIsNone(row["average_inventory"])
        self.assertIsNone(row["turnover_days"])

    def test_flow_legacy_missing_opening_returns_null_metrics(self):
        with patch("server.utc_now", return_value="2032-01-01T12:00:00Z"):
            self.store.create_part({"code": "OLD", "name": "旧期初", "stock": 3})
        with self.store.connect() as conn:
            conn.execute("UPDATE audit_logs SET payload='{}' WHERE entity_type='part' AND action='create'")
        report = self.store.stock_flow(3)
        self.assertEqual((report["current_quantity"], report["opening_residual"]), (3, 3))
        self.assertEqual([r["average_inventory"] for r in report["items"]], [None, None, None])

    def test_flow_initial_stock_is_other_and_conserves(self):
        with patch("server.utc_now", return_value="2032-03-01T12:00:00Z"):
            self.store.create_part({"code": "INIT", "name": "期初", "stock": 3})
        row = self.store.stock_flow(1)["items"][0]
        self.assertEqual((row["other_net_quantity"], row["opening_quantity"], row["closing_quantity"]), (3, 0, 3))

    def test_flow_parameters_and_twenty_four_month_boundary(self):
        for value in (0, -1, 25, "", "1.5", "bad", True, 1.5):
            with self.subTest(value=value), self.assertRaises(AppError) as error:
                self.store.stock_flow(value)
            self.assertEqual(error.exception.status, 400)
        self.assertEqual(len(self.store.stock_flow(24)["items"]), 24)

    def test_slow_csv_formulas_and_quoted_fields(self):
        for index, prefix in enumerate(("=", "+", "-", "@")):
            name, batch = prefix + '名,"称', prefix + '批,"次'
            with patch("server.utc_now", return_value="2032-03-01T12:00:00Z"):
                part = self.store.create_part({"code": "CSV" + str(index), "name": name, "batch": batch, "stock": 2})
        rows = list(csv.DictReader(io.StringIO(self.store.export_slow_moving_csv())))
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["名称"] for r in rows], ["'" + p + '名,"称' for p in ("=", "+", "-", "@")])
        self.assertEqual([r["批次"] for r in rows], ["'" + p + '批,"次' for p in ("=", "+", "-", "@")])

    def test_flow_csv_rows_match_json_and_null_is_empty(self):
        self.flow_fixture()
        rows = list(csv.DictReader(io.StringIO(self.store.export_stock_flow_csv(3))))
        self.assertEqual([r["月份"] for r in rows], ["2032-01", "2032-02", "2032-03"])
        self.assertEqual([r["期末结余"] for r in rows], ["8", "8", "9"])
        self.assertEqual([r["周转天数"] for r in rows], ["62.0", "", "42.5"])

    def test_http_parameters_defaults_and_errors(self):
        server = self.start_http()
        self.assertEqual(self.request(server, "/api/analytics/slow-moving")["days"], 90)
        self.assertEqual(self.request(server, "/api/analytics/stock-flow")["months"], 6)
        for suffix in ("days=0", "days=3651", "cover_days=0", "days=", "days=2&days=3", "bogus=1", "bogus="):
            self.assertIn("error", self.request(server, "/api/analytics/slow-moving?" + suffix, 400))
        for suffix in ("months=25", "months=0", "months=", "months=2&months=3", "bogus=1"):
            self.assertIn("error", self.request(server, "/api/analytics/stock-flow?" + suffix, 400))

    def test_http_csv_bom_filename_and_same_rows(self):
        self.flow_fixture()
        server = self.start_http()
        self.assertEqual(len(self.request(server, "/api/export/slow-moving.csv?days=30&cover_days=30")), 1)
        rows = self.request(server, "/api/export/stock-flow.csv?months=3")
        self.assertEqual([r["期末结余"] for r in rows], ["8", "8", "9"])

    def test_http_public_reads_preserve_write_auth(self):
        self.move("2032-03-01", 4)
        server = self.start_http(locked=True)
        before = self.dump()
        for path in ("/api/analytics/slow-moving", "/api/analytics/stock-flow", "/api/export/slow-moving.csv", "/api/export/stock-flow.csv"):
            self.request(server, path)
        self.request(server, "/api/locations", 401, method="POST", payload={"code": "DENIED"})
        self.assertEqual(self.dump(), before)

    def test_no_schema_change_idempotent_reopen_and_old_restore(self):
        with self.store.connect() as conn:
            schema = [tuple(r) for r in conn.execute("SELECT name,sql FROM sqlite_master ORDER BY name")]
        WarehouseStore(self.db, seed=False)
        with self.store.connect() as conn:
            self.assertEqual([tuple(r) for r in conn.execute("SELECT name,sql FROM sqlite_master ORDER BY name")], schema)
        old = self.db.with_name("old-copy.db")
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(old)) as target:
            source.backup(target)
            target.execute("ALTER TABLE locations DROP COLUMN capacity")
            target.commit()
        self.store.restore_from_bytes(old.read_bytes())
        self.assertEqual(self.store.slow_moving()["items"], [])
        self.assertEqual(self.store.stock_flow(1)["current_quantity"], 0)

    def test_frontend_real_events_rendering_csv_and_races(self):
        self.flow_fixture()
        samples = {"slow": self.store.slow_moving(30, 30), "flow": self.store.stock_flow(3)}
        result = subprocess.run(["node", str(Path(__file__).with_name("v59_preview.cjs"))],
            input=json.dumps(samples), capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v5.9 frontend OK", result.stdout)

    def test_slow_missing_dates_explicitly_marks_unknown_basis(self):
        self.move("2032-03-01", 5)
        with self.store.connect() as conn:
            conn.execute("UPDATE movements SET created_at='invalid'")
            conn.execute("UPDATE stock_items SET received_at='',receipt_layers='[]'")
            conn.execute("UPDATE parts SET created_at=''")
        row = self.item()
        self.assertEqual((row["basis"], row["basis_date"], row["idle_days"]), ("unknown", None, None))

    def test_flow_undated_event_does_not_fabricate_metrics(self):
        self.move("2032-03-01", 5)
        with self.store.connect() as conn:
            conn.execute("UPDATE movements SET created_at='invalid'")
        report = self.store.stock_flow(1)
        self.assertEqual((report["unresolved_quantity"], report["history_complete"]), (5, False))
        self.assertIsNone(report["items"][0]["average_inventory"])

    def test_flow_csv_unknown_kind_formula_guard_and_quotes(self):
        self.move("2032-03-01", 5)
        self.raw_event("=SUM(1,2)", 3, "in")
        rows = list(csv.DictReader(io.StringIO(self.store.export_stock_flow_csv(1))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["未知类型"], "'=SUM(1,2)")
        self.assertEqual(rows[0]["其他净变化"], "3")

    def test_http_csv_rejects_invalid_and_duplicate_parameters(self):
        server = self.start_http()
        for path in ("/api/export/slow-moving.csv?cover_days=", "/api/export/slow-moving.csv?days=1&days=2",
                     "/api/export/stock-flow.csv?months=0", "/api/export/stock-flow.csv?months=1&months=2"):
            self.assertIn("error", self.request(server, path, 400))

    def test_flow_real_inventory_gain_and_loss_use_detail_direction(self):
        self.move("2032-03-01", 10)
        with patch("server.utc_now", return_value="2032-03-02T12:00:00Z"):
            gain = self.store.adjust_stock(self.part, {"stock": 12})
        with patch("server.utc_now", return_value="2032-03-03T12:00:00Z"):
            loss = self.store.adjust_stock(self.part, {"stock": 9})
        self.assertEqual((gain["delta"], loss["delta"]), (2, -3))
        row = self.store.stock_flow(1)["items"][0]
        self.assertEqual((row["inbound_quantity"], row["outbound_quantity"], row["other_quantity"], row["other_net_quantity"], row["net_change"]), (10, 0, 5, -1, 9))

    def test_slow_receipt_layer_and_part_creation_fallbacks(self):
        self.move("2032-03-01", 5)
        with self.store.connect() as conn:
            conn.execute("DELETE FROM movement_items")
            conn.execute("DELETE FROM movements")
        self.assertEqual((self.item()["basis"], self.item()["basis_date"]), ("receipt_layer", "2032-03-01"))
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET received_at='',receipt_layers='[]'")
        self.assertEqual((self.item()["basis"], self.item()["basis_date"]), ("part_created", "2031-11-01"))
