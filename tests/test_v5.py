import shutil
import sqlite3
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from server import AppError, ConflictError, WarehouseStore


PROJECT_TEMP = Path(__file__).resolve().parents[1] / ".test-tmp"
PROJECT_TEMP.mkdir(exist_ok=True)


class V5StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.store = WarehouseStore(Path(self.temp.name) / "v5.db", seed=False)

    def tearDown(self):
        self.temp.cleanup()

    def make_part(self, **extra):
        payload = {"code": "P-1", "name": "测试件", "stock": 10, "min_stock": 5, "unit_price": 2}
        payload.update(extra)
        return self.store.create_part(payload)

    def test_new_schema_has_required_tables_and_default_location(self):
        connection = sqlite3.connect(self.store.db_path)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"schema_version", "locations", "stock_items", "count_sheets", "count_lines", "watch_list"}.issubset(tables))
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone()[0], 5)
            self.assertEqual(connection.execute("SELECT code FROM locations").fetchone()[0], "DEFAULT")
        finally:
            connection.close()

    def test_v4_upgrade_preserves_stock_and_is_idempotent(self):
        source = Path(__file__).resolve().parents[1] / "warehouse.db"
        path = Path(self.temp.name) / "old-v4.db"
        shutil.copy2(source, path)
        before_connection = sqlite3.connect(path)
        before = before_connection.execute("SELECT id,stock FROM parts WHERE active=1 ORDER BY id").fetchall()
        before_connection.close()
        first = WarehouseStore(path, seed=False)
        connection = sqlite3.connect(path)
        try:
            after = connection.execute("SELECT id,stock FROM parts WHERE active=1 ORDER BY id").fetchall()
            sums = dict(connection.execute("SELECT part_id,SUM(quantity) FROM stock_items GROUP BY part_id").fetchall())
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone()[0], 5)
        finally:
            connection.close()
        self.assertEqual(before, after)
        for part_id, stock in before:
            self.assertEqual(int(sums.get(part_id, 0) or 0), stock)
        backup_count = len(list(Path(self.temp.name).glob("old-v4.db.bak-v5-*")))
        WarehouseStore(path, seed=False)
        self.assertEqual(len(list(Path(self.temp.name).glob("old-v4.db.bak-v5-*"))), backup_count)
        self.assertEqual(first.epoch(), "2")

    def test_failed_migration_rolls_back_and_old_database_remains_readable(self):
        source = Path(__file__).resolve().parents[1] / "warehouse.db"
        path = Path(self.temp.name) / "rollback-v4.db"
        shutil.copy2(source, path)
        before_connection = sqlite3.connect(path)
        before = before_connection.execute("SELECT COUNT(*) FROM parts").fetchone()[0]
        before_connection.close()
        with patch.object(WarehouseStore, "_migrate_to_v5", side_effect=RuntimeError("forced migration failure")):
            with self.assertRaises(RuntimeError):
                WarehouseStore(path, seed=False)
        connection = sqlite3.connect(path)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM parts").fetchone()[0], before)
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='schema_version'").fetchone())
        finally:
            connection.close()
        self.assertTrue(list(Path(self.temp.name).glob("rollback-v4.db.bak-v5-*")))

    def test_stock_items_sum_equals_parts_available_stock(self):
        part = self.make_part()
        self.store.create_location({"code": "R2", "name": "二号库位", "parent_id": 1})
        self.store.transfer({"part_id": part["id"], "source_location": "DEFAULT", "target_location": "R2", "quantity": 4})
        distribution = self.store.stock_distribution(part["id"])
        self.assertEqual(sum(item["quantity"] for item in distribution if item["status"] == "available"), 10)
        self.assertEqual(self.store.list_parts()[0]["stock"], 10)

    def test_transfer_success_idempotency_and_source_overdraft_rejection(self):
        part = self.make_part()
        self.store.create_location({"code": "R2", "name": "二号库位"})
        first = self.store.transfer({"part_id": part["id"], "source_location": "DEFAULT", "target_location": "R2", "quantity": 3, "request_id": "tr-1", "ref_no": "TR-1"})
        second = self.store.transfer({"part_id": part["id"], "source_location": "DEFAULT", "target_location": "R2", "quantity": 3, "request_id": "tr-1"})
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        with self.assertRaises(AppError):
            self.store.transfer({"part_id": part["id"], "source_location": "DEFAULT", "target_location": "R2", "quantity": 99})
        self.assertEqual(sum(x["quantity"] for x in self.store.stock_distribution(part["id"])), 10)

    def test_quarantine_and_expired_are_excluded_from_available_stock(self):
        part = self.make_part(stock=0)
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 4, "status": "quarantine"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 2, "expiry_date": (date.today() - timedelta(days=1)).isoformat()})
        self.assertEqual(self.store.list_parts()[0]["stock"], 0)
        rows = self.store.stock_distribution(part["id"])
        self.assertEqual({row["status"] for row in rows}, {"quarantine", "expired"})

    def test_weighted_average_cost_on_second_receipt(self):
        part = self.make_part(stock=10, unit_price=2)
        self.store.receive_batch({"lines": [{"part_id": part["id"], "quantity": 10, "unit_cost": 4}], "freight": 0})
        current = next(item for item in self.store.list_parts() if item["id"] == part["id"])
        self.assertEqual(current["stock"], 20)
        self.assertEqual(current["avg_cost"], 3.0)

    def test_freight_amount_allocation_is_conserved(self):
        p1 = self.make_part(code="P-1", stock=0)
        p2 = self.store.create_part({"code": "P-2", "name": "二号件", "stock": 0})
        result = self.store.receive_batch({"lines": [{"part_id": p1["id"], "quantity": 2, "unit_cost": 10}, {"part_id": p2["id"], "quantity": 1, "unit_cost": 20}], "freight": 3, "freight_allocation": "amount"})
        self.assertEqual(round(sum(item["amount"] for item in result["movements"]), 2), 43.0)
        # 逐行分摊精确值（按金额 20:20 权重各 1.5 元）与运费总额守恒
        self.assertEqual([item["line_freight"] for item in result["movements"]], [1.5, 1.5])
        self.assertEqual(round(sum(item["line_freight"] for item in result["movements"]), 6), 3.0)

    def test_freight_small_amount_on_large_quantity_conserved(self):
        # 1000 件分摊 0.01 元：不能因单价四舍五入把运费全部舍掉
        p1 = self.make_part(code="P-1000", stock=0)
        result = self.store.receive_batch({"lines": [{"part_id": p1["id"], "quantity": 1000, "unit_cost": 10}], "freight": 0.01, "freight_allocation": "quantity"})
        self.assertEqual(result["movements"][0]["line_freight"], 0.01)
        self.assertAlmostEqual(result["movements"][0]["amount"], 10000.01, places=6)
        self.assertAlmostEqual(result["movements"][0]["unit_cost"], 10.00001, places=6)
        two = self.store.create_part({"code": "P-2F", "name": "二号", "stock": 0})
        multi = self.store.receive_batch({"lines": [
            {"part_id": p1["id"], "quantity": 1000, "unit_cost": 10},
            {"part_id": two["id"], "quantity": 3, "unit_cost": 1},
        ], "freight": 0.01, "freight_allocation": "quantity"})
        self.assertAlmostEqual(sum(m["line_freight"] for m in multi["movements"]), 0.01, places=6)

    def test_freight_quantity_allocation_uses_last_line_remainder(self):
        p1 = self.make_part(code="P-1", stock=0)
        p2 = self.store.create_part({"code": "P-2", "name": "二号件", "stock": 0})
        result = self.store.receive_batch({"lines": [{"part_id": p1["id"], "quantity": 2, "unit_cost": 10}, {"part_id": p2["id"], "quantity": 1, "unit_cost": 20}], "freight": 1, "freight_allocation": "quantity"})
        self.assertEqual(round(sum(item["amount"] for item in result["movements"]), 2), 41.0)
        # 数量权重 2:1 → 2/3 与 1/3（6 位小数），最后一行承接尾差，逐行之和严格等于 1
        shares = [item["line_freight"] for item in result["movements"]]
        self.assertEqual(shares[0], round(2 / 3, 6))
        self.assertEqual(shares[1], round(1 - shares[0], 6))
        self.assertEqual(round(sum(shares), 6), 1.0)

    def test_outbound_uses_current_average_cost(self):
        part = self.make_part(stock=10, unit_price=2)
        result = self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 3})
        self.assertEqual(result["movement"]["unit_cost"], 2.0)
        self.assertEqual(result["movement"]["amount"], 6.0)
        self.assertEqual(result["part"]["avg_cost"], 2.0)

    def test_batch_inbound_supports_multiple_lines(self):
        p1 = self.make_part(code="P-1", stock=0)
        p2 = self.store.create_part({"code": "P-2", "name": "二号件", "stock": 0})
        result = self.store.receive_batch({"ref_no": "GR-1", "lines": [{"part_id": p1["id"], "quantity": 2}, {"part_id": p2["id"], "quantity": 3}]})
        self.assertEqual(len(result["movements"]), 2)
        self.assertEqual(next(x for x in self.store.list_parts() if x["id"] == p1["id"])["stock"], 2)
        self.assertEqual(next(x for x in self.store.list_parts() if x["id"] == p2["id"])["stock"], 3)

    def test_count_sheet_post_and_unique_reverse(self):
        part = self.make_part()
        sheet = self.store.create_count_sheet({"ref_no": "C-1", "lines": [{"part_id": part["id"], "location_code": "DEFAULT", "batch": "", "book_quantity": 10}]})
        posted = self.store.post_count_sheet(sheet["id"], {"lines": [{"line_id": sheet["lines"][0]["id"], "counted_quantity": 8}]})
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(self.store.list_parts()[0]["stock"], 8)
        reversed_sheet = self.store.reverse_count_sheet(sheet["id"])
        self.assertEqual(reversed_sheet["status"], "reversed")
        self.assertEqual(self.store.list_parts()[0]["stock"], 10)
        with self.assertRaises(AppError):
            self.store.reverse_count_sheet(sheet["id"])

    def test_alert_low_stock_expiry_and_watch_state(self):
        part = self.make_part(stock=1, min_stock=4)
        expiring = self.store.create_part({"code": "EXP", "name": "临期件", "stock": 1, "expiry_date": (date.today() + timedelta(days=30)).isoformat()})
        alerts = self.store.alerts()
        self.assertEqual(alerts["low_stock"][0]["shortage"], 3)
        self.assertTrue(any(item["code"] == "EXP" for item in alerts["expiring"]))
        self.store.update_watch(part["id"], True)
        self.assertTrue(any(item["id"] == part["id"] for item in self.store.alerts()["watch_list"]))
        self.store.update_watch(part["id"], False)
        self.assertFalse(any(item["id"] == part["id"] for item in self.store.alerts()["watch_list"]))

    def test_alert_expiry_boundary_31_days_is_not_included(self):
        self.store.create_part({"code": "BOUND", "name": "边界件", "stock": 1, "expiry_date": (date.today() + timedelta(days=31)).isoformat()})
        self.assertFalse(any(item["part_code"] == "BOUND" for item in self.store.alerts()["expiring"]))

    def test_reports_zero_division_and_daily_snapshot(self):
        part = self.make_part(stock=4)
        reports = self.store.reports(7)
        self.assertEqual(len(reports["daily"]), 7)
        self.assertEqual(reports["daily_average_outbound"], 0.0)
        self.assertTrue(any(item["code"] == part["code"] and item["idle"] for item in reports["slow_moving"]))
        self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 1})
        reports = self.store.reports(7)
        self.assertEqual(reports["outbound_top"][0]["quantity"], 1)

    def test_scan_part_and_location_distribution(self):
        part = self.make_part()
        self.assertEqual(self.store.scan(part["code"])["type"], "part")
        self.assertEqual(self.store.scan("LOC:DEFAULT")["type"], "location")
        with self.assertRaises(Exception):
            self.store.scan("UNKNOWN")

    def test_csv_new_fields_roundtrip(self):
        part = self.make_part(min_stock=8)
        text = self.store.export_parts_csv()
        self.assertIn("最低库存", text)
        result = self.store.import_parts_csv("编码,名称,最低库存,平均成本\nP-1,改名,9,3.25\n")
        self.assertEqual(result["errors"], [])
        current = next(item for item in self.store.list_parts() if item["id"] == part["id"])
        self.assertEqual(current["min_stock"], 9)
        self.assertEqual(current["avg_cost"], 3.25)

    def test_concurrent_optimistic_lock_rejects_stale_update(self):
        part = self.make_part()
        barrier = threading.Barrier(2)
        results = []

        def worker(name):
            try:
                barrier.wait()
                results.append(self.store.update_part(part["id"], {"name": name, "version": part["version"]}))
            except ConflictError:
                results.append("conflict")

        threads = [threading.Thread(target=worker, args=(f"名称-{index}",)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(result == "conflict" for result in results), 1)
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)


if __name__ == "__main__":
    unittest.main()
