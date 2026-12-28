"""r8 修复及 v5.10 回归，复用临时库夹具，禁止连接正式库。"""
from contextlib import contextmanager
from datetime import date
import csv
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from server import WarehouseStore, AppError, business_date, MAX_STOCK_QUANTITY
if __package__:
    from . import test_v59 as previous
else:
    import test_v59 as previous


class V510Tests(unittest.TestCase):
    setUp = previous.V59Tests.setUp
    move = previous.V59Tests.move
    dump = previous.V59Tests.dump
    item = previous.V59Tests.item
    start_http = previous.V59Tests.start_http
    request = previous.V59Tests.request

    def test_r8_demo_small_capacity_rejected_then_restart(self):
        loc = self.store.create_location({"code": "A-01-03", "capacity": 1})
        before = self.dump()
        with self.assertRaises(AppError) as error:
            self.store.load_demo()
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.dump(), before)
        self.store.initialize()
        row = next(r for r in self.store.location_utilization()["items"] if r["id"] == loc["id"])
        self.assertEqual((row["quantity"], row["over_capacity"]), (0, False))

    def test_r8_demo_immediate_physical_and_idempotent(self):
        report = self.store.load_demo()
        self.assertEqual(report["added"], 3)
        self.assertEqual(sum(r["quantity"] for r in self.store.location_utilization()["items"]), 186)
        before = self.dump()
        self.assertEqual(self.store.load_demo()["added"], 0)
        self.assertEqual(self.dump(), before)

    def test_r8_legacy_backfill_keeps_physical_and_marks_overflow(self):
        self.store.update_location(self.location, {"capacity": 1})
        with self.store.connect() as conn:
            conn.execute("UPDATE parts SET stock=128 WHERE id=?", (self.part,))
        self.store.initialize()
        row = next(r for r in self.store.location_utilization()["items"] if r["id"] == self.location)
        self.assertEqual((row["quantity"], row["over_capacity"], row["legacy_over_capacity"]), (128, True, True))
        self.store.initialize()
        self.assertEqual(next(r["quantity"] for r in self.store.location_utilization()["items"] if r["id"] == self.location), 128)

    def test_r8_business_date_month_year_leap_and_date_only(self):
        values = [("2032-02-29T16:30:00Z", "2032-03-01"), ("2031-12-31T16:30:00Z", "2032-01-01"),
                  ("2032-02-28T16:30:00+00:00", "2032-02-29"), ("2032-03-01T00:30:00+08:00", "2032-03-01"),
                  ("2032-02-29", "2032-02-29")]
        self.assertEqual([business_date(value).isoformat() for value, _ in values], [expected for _, expected in values])

    def test_r8_today_uses_business_timezone(self):
        with patch.object(WarehouseStore, "_today", V510Tests._real_today), patch("server.utc_now", return_value="2031-12-31T16:30:00Z"):
            self.assertEqual(WarehouseStore._today(), "2032-01-01")

    def test_r8_utc_month_start_flow_slow_and_receipt_layer(self):
        with patch("server.utc_now", return_value="2032-02-29T16:30:00Z"):
            self.store.add_movement(self.part, {"kind": "inbound", "quantity": 5, "batch": "B"})
        with patch.object(WarehouseStore, "_today", return_value="2032-03-01"):
            row = self.item(1, 1)
            self.assertEqual((row["basis_date"], row["idle_days"], row["category"]), ("2032-03-01", 0, "overstock"))
            flow = self.store.stock_flow(1)["items"][0]
            self.assertEqual((flow["month"], flow["inbound_quantity"], flow["opening_quantity"], flow["closing_quantity"]), ("2032-03", 5, 0, 5))

    def test_r8_replenishment_window_first_day_business_date(self):
        self.move("2032-01-01", 10)
        with patch("server.utc_now", return_value="2032-02-14T16:30:00Z"):
            self.store.add_movement(self.part, {"kind": "outbound", "quantity": 3, "batch": "B"})
        self.store.update_part(self.part, {"min_stock": 20})
        report = self.store.replenishment(30, 30)
        self.assertEqual((report["start_date"], report["items"][0]["outbound_qty"]), ("2032-02-15", 3))
        self.assertEqual(self.item()["outbound_qty"], 3)

    def test_r8_return_inactive_original_location_rejected_atomically(self):
        self.move("2032-03-01", 5)
        loan = self.store.create_loan({"part_id": self.part, "quantity": 1, "borrower": "甲"})["loan"]
        with self.store.connect() as conn:
            conn.execute("UPDATE locations SET active=0 WHERE id=?", (self.location,))
        before = self.dump()
        with self.assertRaises(AppError) as error:
            self.store.return_loan(loan["id"])
        self.assertEqual(error.exception.status, 400)
        self.assertIn("选择新库位", str(error.exception))
        self.assertEqual(self.dump(), before)
        target = self.store.create_location({"code": "NEW"})["id"]
        self.store.return_loan(loan["id"], {"location_id": target})
        self.assertEqual(next(r["quantity"] for r in self.store.location_utilization()["items"] if r["id"] == target), 1)

    def test_r8_unattributed_old_outbound_is_unresolved_not_dead(self):
        self.move("2032-01-01", 5)
        self.move("2032-01-02", 2, "outbound")
        with self.store.connect() as conn:
            conn.execute("DELETE FROM movement_items WHERE movement_id IN (SELECT id FROM movements WHERE kind='outbound')")
            conn.execute("UPDATE movements SET batch='' WHERE kind='outbound'")
        trace = self.store.part_trace(self.part, batch="B")
        self.assertEqual([(r["kind"], r["delta"]) for r in trace["items"]], [("inbound", 5)])
        self.assertEqual((trace["opening_quantity"], trace["unresolved_quantity"], trace["history_complete"]), (0, 2, False))
        row = self.item()
        self.assertEqual((row["category"], row["unresolved_quantity"], row["history_complete"]), ("unresolved", 2, False))
        self.assertIsNone(row["reasonable_quantity"])

    def test_r8_old_mixed_batches_never_force_allocation(self):
        self.move("2032-01-01", 3, batch="A")
        self.move("2032-01-02", 4, batch="B")
        with patch("server.utc_now", return_value="2032-01-03T12:00:00Z"):
            self.store.add_movement(self.part, {"kind": "outbound", "quantity": 5})
        with self.store.connect() as conn:
            conn.execute("DELETE FROM movement_items WHERE movement_id IN (SELECT id FROM movements WHERE kind='outbound')")
            conn.execute("UPDATE movements SET batch='' WHERE kind='outbound'")
        row = self.item()
        self.assertEqual((row["batch"], row["quantity"], row["category"], row["unresolved_quantity"]), ("B", 2, "unresolved", 5))
        trace = self.store.part_trace(self.part, batch="B")
        self.assertEqual([e["delta"] for e in trace["items"]], [4])
        self.assertEqual((trace["unresolved_quantity"], trace["balance_discrepancy"]), (5, -2))

    def test_r8_quantity_limit_and_legacy_aggregate_over_int64(self):
        with self.assertRaises(AppError) as error:
            self.store.create_part({"code": "LARGE", "name": "超量", "stock": MAX_STOCK_QUANTITY + 1})
        self.assertEqual(error.exception.status, 400)
        self.move("2032-03-01", 1)
        second = self.store.create_part({"code": "SECOND", "name": "旧大数", "stock": 1})["id"]
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET quantity=?,receipt_layers='[]'", (2**62,))
        self.assertEqual(self.store.stock_flow(1)["current_quantity"], 2**63)
        self.assertEqual(self.store.location_utilization()["totals"]["quantity"], 2**63)
        self.assertEqual(int(self.store.summary()["total_stock"]), 2**63)

    def test_r8_large_legacy_http_total_is_exact_decimal_string(self):
        self.move("2032-03-01", 1)
        server = self.start_http()
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET quantity=?,receipt_layers='[]'", (2**62,))
        report = self.request(server, "/api/analytics/stock-flow?months=1")
        self.assertEqual(report["current_quantity"], "4611686018427387904")

    def test_r8_utc_year_start_and_initial_audit_in_correct_month(self):
        with patch("server.utc_now", return_value="2031-12-31T16:30:00Z"):
            self.store.create_part({"code": "YEAR", "name": "期初跨年", "stock": 5})
        with patch.object(WarehouseStore, "_today", return_value="2032-01-01"):
            report = self.store.stock_flow(1)
            self.assertEqual((report["items"][0]["month"], report["items"][0]["other_net_quantity"]), ("2032-01", 5))
            self.assertEqual(self.store.slow_moving(1)["items"][0]["basis_date"], "2032-01-01")

    def test_r8_trace_batches_details_with_one_join_and_index(self):
        for _ in range(12):
            self.move("2032-03-01", 1)
        queries = []
        original = self.store.connect
        @contextmanager
        def traced():
            with original() as conn:
                conn.set_trace_callback(queries.append)
                yield conn
        with patch.object(self.store, "connect", traced):
            report = self.store.part_trace(self.part, batch="B")
        self.assertEqual(report["current_quantity"], 12)
        self.assertEqual(sum("movement_items" in sql for sql in queries), 1)
        with self.store.connect() as conn:
            plan = conn.execute("EXPLAIN QUERY PLAN SELECT * FROM movements WHERE part_id=? ORDER BY created_at,id", (self.part,)).fetchall()
        self.assertIn("idx_movements_part_date", str([tuple(r) for r in plan]))

    def test_r8_http_demo_capacity_conflict(self):
        self.store.create_location({"code": "A-01-03", "capacity": 1})
        server = self.start_http()
        before = self.dump()
        self.assertIn("容量", self.request(server, "/api/demo", 409, "POST", {})["error"])
        self.assertEqual(self.dump(), before)

    def test_r8_frontend_version_restore_and_csv_races(self):
        self.move("2032-03-01", 10)
        self.loan(35, 2)
        data = {"slow": self.store.slow_moving(30, 30), "flow": self.store.stock_flow(3),
            "aging": self.store.aging(), "outstanding": self.store.loans_outstanding()}
        run = subprocess.run(["node", str(Path(__file__).with_name("v510_preview.cjs"))],
            input=json.dumps(data), capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("r8 frontend OK", run.stdout)
        self.assertIn("v5.10 frontend OK", run.stdout)

    def age_stock(self, age, quantity=1, batch="B", cost=2):
        from datetime import timedelta
        stamp = (date(2032, 3, 15) - timedelta(days=age)).isoformat()
        with patch("server.utc_now", return_value=stamp + "T12:00:00Z"):
            return self.store.add_movement(self.part, {"kind": "inbound", "quantity": quantity, "batch": batch, "unit_cost": cost})

    def loan(self, days, quantity=1, borrower="甲"):
        from datetime import timedelta
        stamp = (date(2032, 3, 15) - timedelta(days=days)).isoformat()
        return self.store.create_loan({"part_id": self.part, "quantity": quantity, "borrower": borrower, "loan_date": stamp})["loan"]

    def test_aging_exact_bucket_boundaries_and_weighted_average(self):
        for age, qty in [(30, 1), (31, 2), (60, 3), (91, 4)]:
            self.age_stock(age, qty)
        report = self.store.aging()
        self.assertEqual(report["buckets"], ["0-30", "31-60", "61-90", "90+"])
        row = report["items"][0]
        self.assertEqual([b["quantity"] for b in row["buckets"]], [1, 5, 0, 4])
        self.assertEqual([b["amount"] for b in row["buckets"]], [2, 10, 0, 8])
        self.assertEqual((row["quantity"], row["amount"], row["average_age_days"]), (10, 20, 63.6))

    def test_aging_sixty_sixty_one_ninety_ninety_one(self):
        for age in (60, 61, 90, 91):
            self.age_stock(age, batch=str(age))
        self.assertEqual([b["quantity"] for b in self.store.aging()["items"][0]["buckets"]], [0, 1, 2, 1])

    def test_aging_missing_cost_null_and_excluded_from_total(self):
        self.age_stock(10, 3)
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET unit_cost=NULL")
        report = self.store.aging()
        self.assertIsNone(report["details"][0]["amount"])
        self.assertIsNone(report["items"][0]["amount"])
        self.assertIsNone(report["items"][0]["buckets"][0]["amount"])
        self.assertEqual((report["totals"]["amount"], report["totals"]["missing_cost_quantity"]), (0, 3))

    def test_aging_partial_missing_cost_known_amount_preserved(self):
        self.age_stock(10, 3, "A")
        self.age_stock(10, 2, "B")
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET unit_cost=NULL WHERE batch='B'")
        report = self.store.aging()
        self.assertEqual((report["items"][0]["amount"], report["totals"]["amount"], report["totals"]["missing_cost_quantity"]), (6, 6, 2))

    def test_aging_empty_zero_totals_null_denominator(self):
        report = self.store.aging()
        self.assertEqual((report["items"], report["details"]), ([], []))
        self.assertEqual((report["totals"]["quantity"], report["totals"]["amount"]), (0, 0))
        self.assertIsNone(report["totals"]["average_age_days"])

    def test_aging_invalid_buckets_and_range(self):
        for buckets in ("60,30", "0,30", "1,2,3,4,5,6", "x", "", "30,30", "-1", "1.5", True):
            with self.subTest(buckets=buckets), self.assertRaises(AppError) as error:
                self.store.aging(buckets)
            self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.store.aging("1,2,3,4,5")["buckets"], ["0-1", "2-2", "3-3", "4-4", "5-5", "5+"])

    def test_aging_unknown_date_null_average(self):
        self.age_stock(10, 2)
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET received_at='',receipt_layers='[]'")
            conn.execute("UPDATE movements SET created_at='invalid'")
        report = self.store.aging()
        self.assertEqual((report["details"][0]["basis"], report["totals"]["unknown_age_quantity"]), ("unknown", 2))
        self.assertIsNone(report["items"][0]["average_age_days"])

    def test_aging_inferred_earliest_inbound_source(self):
        self.age_stock(31, 2)
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET received_at='',receipt_layers='[]'")
        row = self.store.aging()["details"][0]
        self.assertEqual((row["basis"], row["age_days"], row["bucket"]), ("earliest_inbound_inferred", 31, "31-60"))

    def test_aging_sort_amount_descending_then_id(self):
        self.age_stock(1, 2)
        second = self.store.create_part({"code": "P2", "name": "第二", "stock": 2, "unit_price": 2})["id"]
        third = self.store.create_part({"code": "P3", "name": "第三", "stock": 3, "unit_price": 2})["id"]
        self.assertEqual([r["part_id"] for r in self.store.aging()["items"]], [third, self.part, second])

    def test_aging_location_part_filter_grouping_and_all_states(self):
        self.age_stock(31, 5)
        target = self.store.create_location({"code": "T"})["id"]
        self.store.transfer({"part_id": self.part, "source_location_id": self.location, "target_location_id": target, "quantity": 2, "batch": "B"})
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET status='expired' WHERE location_id=?", (target,))
        report = self.store.aging(group_by="location")
        self.assertEqual([(r["location_id"], r["quantity"]) for r in report["items"]], [(self.location, 3), (target, 2)])
        self.assertEqual(self.store.aging(location_id=target, part_id=self.part)["totals"]["quantity"], 2)

    def test_aging_filter_400_404(self):
        for payload in ({"location_id": "bad"}, {"part_id": 0}, {"group_by": "bad"}):
            with self.assertRaises(AppError) as error:
                self.store.aging(**payload)
            self.assertEqual(error.exception.status, 400)
        for payload in ({"location_id": 999}, {"part_id": 999}):
            with self.assertRaises(AppError) as error:
                self.store.aging(**payload)
            self.assertEqual(error.exception.status, 404)

    def test_outstanding_partial_and_returned_separated(self):
        self.move("2032-01-01", 10)
        partial = self.loan(31, 4)
        self.store.return_loan(partial["id"], {"quantity": 1})
        returned = self.loan(40, 2)
        self.store.return_loan(returned["id"])
        report = self.store.loans_outstanding()
        self.assertEqual(report["totals"], {"count": 1, "quantity": 3, "overdue_count": 1})
        row = report["items"][0]
        self.assertEqual((row["loan_id"], row["days_outstanding"], row["overdue_days"], row["status"]), (partial["id"], 31, 1, "partial"))

    def test_outstanding_threshold_and_buckets_exact_boundaries(self):
        self.move("2032-01-01", 10)
        for days in (30, 31, 60, 61, 90, 91):
            self.loan(days)
        report = self.store.loans_outstanding()
        rows = sorted(report["items"], key=lambda i: i["days_outstanding"])
        self.assertEqual([i["bucket"] for i in rows], ["not_overdue", "1-30", "1-30", "31-60", "31-60", "60+"])
        self.assertEqual([i["overdue_days"] for i in rows], [0, 1, 30, 31, 60, 61])
        self.assertEqual(report["totals"]["overdue_count"], 5)

    def test_outstanding_invalid_threshold_and_maximum(self):
        for value in (0, -1, 3651, "bad", "", True, 1.5):
            with self.subTest(value=value), self.assertRaises(AppError) as error:
                self.store.loans_outstanding(value)
            self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.store.loans_outstanding(3650)["overdue_days"], 3650)

    def test_outstanding_empty_has_zero_totals_and_top(self):
        report = self.store.loans_outstanding()
        self.assertEqual(report["items"], [])
        self.assertEqual(report["top_parts"], [])
        self.assertEqual(report["totals"], {"count": 0, "quantity": 0, "overdue_count": 0})

    def test_outstanding_top_parts_stable_and_threshold_independent_of_due_date(self):
        self.move("2032-01-01", 10)
        first = self.loan(31, 2)
        self.loan(10, 3)
        with self.store.connect() as conn:
            conn.execute("UPDATE loans SET due_date='2035-01-01' WHERE id=?", (first["id"],))
        report = self.store.loans_outstanding()
        self.assertEqual(report["top_parts"], [{"part_id": self.part, "code": "P", "name": "轴承", "quantity": 5, "loan_count": 2, "overdue_count": 1}])

    def test_v510_readonly_queries_and_csv_preserve_database(self):
        self.age_stock(31, 5)
        self.loan(35, 2)
        before = self.dump()
        self.store.aging()
        self.store.loans_outstanding()
        self.store.export_aging_csv()
        self.store.export_loans_outstanding_csv()
        self.assertEqual(self.dump(), before)

    def test_aging_csv_column_order_rows_and_formula_guard(self):
        for i, prefix in enumerate((" =", "\t+", "-", "@")):
            self.store.create_part({"code": "CSV" + str(i), "name": prefix + 'N,"', "stock": 1, "batch": prefix + 'B,"'})
        rows = list(csv.reader(io.StringIO(self.store.export_aging_csv())))
        self.assertEqual(rows[0], ["编码", "名称", "批次", "库位", "状态", "数量", "入库日期", "来源", "库龄天数", "分档", "单位成本", "金额", "成本缺失"])
        self.assertEqual(len(rows), 5)
        # 资料输入沿用既有去除首尾空白，导出仍必须对实际公式前缀加引号。
        self.assertEqual([r[1] for r in rows[1:]], ["'=N,\"", "'+N,\"", "'-N,\"", "'@N,\""])

    def test_outstanding_csv_borrower_formula_guard_and_partial_quantity(self):
        self.age_stock(20, 5)
        loan = self.loan(40, 3)
        self.store.return_loan(loan["id"], {"quantity": 1})
        with self.store.connect() as conn:
            conn.execute("UPDATE loans SET borrower=?", (" \t=1+2",))
        rows = list(csv.DictReader(io.StringIO(self.store.export_loans_outstanding_csv())))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["数量"], rows[0]["借用人"]), ("2", "' \t=1+2"))

    def test_v510_http_parameters_public_reads_and_auth(self):
        server = self.start_http(locked=True)
        for path in ("/api/analytics/aging?buckets=30,60,90&location_id=&part_id=", "/api/analytics/loans-outstanding?overdue_days=30"):
            self.assertEqual(self.request(server, path)["items"], [])
        for path in ("/api/analytics/aging?buckets=30,0", "/api/analytics/aging?buckets=1&buckets=2", "/api/analytics/aging?bad=", "/api/analytics/loans-outstanding?overdue_days=", "/api/export/aging.csv?buckets=x", "/api/export/loans-outstanding.csv?overdue_days=0"):
            self.assertIn("error", self.request(server, path, 400))
        self.request(server, "/api/analytics/aging?part_id=999", 404)
        self.request(server, "/api/locations", 401, "POST", {"code": "DENIED"})

    def test_v510_http_csv_bom_filename_and_rows(self):
        self.age_stock(31, 5)
        self.loan(35, 2)
        server = self.start_http()
        self.assertEqual(len(self.request(server, "/api/export/aging.csv")), 1)
        self.assertEqual(self.request(server, "/api/export/loans-outstanding.csv")[0]["数量"], "2")

    def test_v510_index_migration_idempotent_restore(self):
        import sqlite3
        from contextlib import closing
        with self.store.connect() as conn:
            schema = [tuple(r) for r in conn.execute("SELECT name,sql FROM sqlite_master ORDER BY name")]
        self.store.initialize()
        with self.store.connect() as conn:
            self.assertEqual([tuple(r) for r in conn.execute("SELECT name,sql FROM sqlite_master ORDER BY name")], schema)
        old = self.db.with_name("old-index.db")
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(old)) as target:
            source.backup(target)
            target.execute("DROP INDEX idx_movements_part_date")
            target.commit()
        self.store.restore_from_bytes(old.read_bytes())
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='idx_movements_part_date'").fetchone()[0], 1)


V510Tests._real_today = staticmethod(WarehouseStore._today)
