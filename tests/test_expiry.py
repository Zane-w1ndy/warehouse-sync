"""v5.7 批次效期与 FEFO，只在每个用例独立的临时库中构造库存。"""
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
from unittest.mock import patch
import uuid

from server import WarehouseStore, build_server

if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection


ALERTS = "/api/expiry/alerts"
EXPORT = "/api/export/expiry-alerts.csv"
TODAY = date(2032, 2, 28)


def on_day(days):
    return (TODAY + timedelta(days=days)).isoformat()


class ExpiryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "expiry.db"
        clock = patch.object(WarehouseStore, "_today", return_value=on_day(0))
        self.today = clock.start()
        self.addCleanup(clock.stop)
        store = WarehouseStore(db, seed=False)
        self.part = store.create_part(dict(code="P1", name="轴承", spec="M8", unit="个"))["id"]
        self.fefo = f"/api/parts/{self.part}/fefo"
        self.server = build_server("127.0.0.1", 0, db_path=db, password=uuid.uuid4().hex)
        self.store = self.server.warehouse_store
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def inbound(self, batch, days, qty=1, part=None, **fields):
        self.store.add_movement(part or self.part, dict(
            kind="inbound", batch=batch, expiry_date=on_day(days) if days is not None else "",
            quantity=qty, **fields))

    def request(self, path, status=200, method="GET"):
        with closing(http_connection(self.server)) as client:
            client.request(method, path)
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, path)
            if status == 200 and path.startswith(EXPORT):
                self.assertEqual(response.getheader("Content-Disposition"), 'attachment; filename="expiry-alerts.csv"')
                self.assertIn("text/csv", response.getheader("Content-Type"))
                self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
                return csv.DictReader(io.StringIO(body.decode("utf-8-sig"), newline=""))
            self.assertIn("application/json", response.getheader("Content-Type"))
            return json.loads(body)

    def test_bucket_boundaries_and_quantities(self):
        for qty, offset in enumerate([-1, 0, 30, 31, 60, 61, 90, 91], 1):
            self.inbound(f"B{qty}", offset + 1, qty, serial_no=f"S{qty}")
        data = self.request(ALERTS + "?as_of=2032-02-29")
        self.assertEqual([(r["days_remaining"], r["bucket"]) for r in data["items"]], [
            (-1, "expired"), (0, "d0_30"), (30, "d0_30"), (31, "d31_60"),
            (60, "d31_60"), (61, "d61_90"), (90, "d61_90"), (91, "ok")])
        self.assertEqual(data["buckets"], {
            "expired": dict(count=1, quantity=1), "d0_30": dict(count=2, quantity=5),
            "d31_60": dict(count=2, quantity=9), "d61_90": dict(count=2, quantity=13),
            "ok": dict(count=1, quantity=8)})
        self.assertEqual(data["totals"], dict(count=8, quantity=36, alert_count=7, alert_quantity=28))
        row = data["items"][1]
        self.assertEqual([row[k] for k in ("code", "name", "spec", "location_code", "batch", "serial_no", "expiry_date")],
                         ["P1", "轴承", "M8", "DEFAULT", "B2", "S2", "2032-02-29"])

    def test_default_date_and_leap_year(self):
        self.inbound("三月", 2)
        data = self.request(ALERTS)
        self.assertEqual((data["as_of"], data["days"]), ("2032-02-28", 90))
        self.assertEqual((data["items"][0]["expiry_date"], data["items"][0]["days_remaining"]), ("2032-03-01", 2))

    def test_short_and_extended_windows(self):
        for d in (1, 2, 91, 3650, 3651):
            self.inbound(str(d), d, 2)
        short = self.request(ALERTS + "?days=1")
        self.assertEqual([i["bucket"] for i in short["items"]], ["d0_30", "ok", "ok", "ok", "ok"])
        self.assertEqual(short["totals"]["alert_quantity"], 2)
        long = self.request(ALERTS + "?days=3650")
        self.assertEqual([i["alert"] for i in long["items"]], [True, True, True, True, False])
        self.assertEqual(long["buckets"]["ok"], dict(count=3, quantity=6))
        self.assertEqual(long["totals"]["alert_quantity"], 8)

    def test_part_and_location_totals(self):
        p2 = self.store.create_part(dict(code="P2", name="轴承", spec="M10"))["id"]
        self.store.create_location(dict(code="L2", name="二层"))
        self.inbound("后", 100, 7, location_code="L2")
        self.inbound("早", 2, 3)
        self.inbound("中", 10, 4, part=p2, location_code="L2")
        data = self.request(ALERTS)
        self.assertEqual([(i["code"], i["count"], i["quantity"], i["alert_quantity"], i["earliest_expiry"])
                          for i in data["by_part"]], [("P1", 2, 10, 3, on_day(2)), ("P2", 1, 4, 4, on_day(10))])
        self.assertEqual([(i["location_code"], i["count"], i["quantity"], i["alert_count"], i["alert_quantity"])
                          for i in data["by_location"]], [("DEFAULT", 1, 3, 1, 3), ("L2", 2, 11, 1, 4)])
        self.assertEqual([i["batch"] for i in data["items"]], ["早", "中", "后"])

    def test_excludes_quarantine_expired_and_zero(self):
        self.inbound("隔离", 1, 5, status="quarantine")
        self.inbound("过期状态", 2, 7, status="expired")
        self.inbound("耗尽", 3)
        self.store.add_movement(self.part, dict(kind="outbound", quantity=1, batch="耗尽"))
        self.inbound("可用", 4, 3)
        for path in (ALERTS, self.fefo + "?quantity=20"):
            self.assertEqual([i["batch"] for i in self.request(path)["items"]], ["可用"])

    def test_loan_and_partial_return_count_on_hand_once(self):
        self.inbound("实物", 5, 8)
        loan = self.store.create_loan(dict(part_id=self.part, quantity=8, borrower="装配组"))["loan"]
        self.assertEqual(self.request(ALERTS)["items"], [])
        self.assertEqual(self.request(self.fefo + "?quantity=1")["available_quantity"], 0)
        self.store.return_loan(loan["id"], dict(quantity=3))
        self.assertEqual(self.request(ALERTS)["totals"]["quantity"], 3)
        self.assertEqual(self.request(self.fefo + "?quantity=5")["shortfall"], 2)

    def test_repeated_partial_returns_conserve_quantity_and_expire_late_returns(self):
        self.inbound("早", 3, 4)
        self.inbound("久", 40, 4)
        self.assertEqual((self.request(ALERTS)["totals"]["quantity"], self.request(self.fefo + "?quantity=1")["available_quantity"]), (8, 8))
        loan = self.store.create_loan(dict(part_id=self.part, quantity=6, borrower="装配组"))["loan"]
        self.assertEqual([(i["batch"], i["quantity"]) for i in self.request(ALERTS)["items"]], [("久", 2)])
        plan = self.request(self.fefo + "?quantity=3")
        self.assertEqual((plan["ok"], plan["available_quantity"], plan["shortfall"]), (False, 2, 1))
        self.store.return_loan(loan["id"], dict(quantity=3))
        self.assertEqual([(i["batch"], i["quantity"]) for i in self.request(ALERTS)["items"]], [("早", 3), ("久", 2)])
        plan = self.request(self.fefo + "?quantity=6")
        self.assertEqual((plan["ok"], plan["available_quantity"], plan["shortfall"]), (False, 5, 1))
        # 早批次在借出期间过期：归还写操作会先把库存中已过期的可用明细刷新为 expired，归还的过期实物也直接进入 expired 状态，
        # 两者都不再计入预警和 FEFO；只有未过期的「久」批次参与计算。
        self.today.return_value = on_day(4)
        self.store.return_loan(loan["id"], dict(quantity=2))
        data = self.request(ALERTS)
        self.assertEqual([(i["batch"], i["quantity"], i["days_remaining"], i["bucket"]) for i in data["items"]],
                         [("久", 3, 36, "d31_60")])
        self.assertEqual(data["buckets"]["expired"], dict(count=0, quantity=0))
        self.assertEqual(data["totals"]["quantity"], 3)
        plan = self.request(self.fefo + "?quantity=5")
        self.assertEqual((plan["ok"], plan["available_quantity"], plan["shortfall"],
                          [(i["batch"], i["suggested_quantity"]) for i in plan["items"]]),
                         (False, 3, 2, [("久", 3)]))
        self.store.return_loan(loan["id"], dict(quantity=1))
        self.assertEqual(self.store.get_loan(loan["id"])["status"], "returned")
        data = self.request(ALERTS)
        self.assertEqual([(i["batch"], i["quantity"], i["bucket"]) for i in data["items"]],
                         [("久", 4, "d31_60")])
        self.assertEqual(data["totals"]["quantity"], 4)
        with self.store.connect() as conn:
            rows = {(r["batch"], r["status"], r["quantity"]) for r in conn.execute(
                "SELECT batch, status, quantity FROM stock_items WHERE part_id=? AND quantity>0", (self.part,))}
        self.assertEqual(rows, {("早", "expired", 4), ("久", "available", 4)})
        plan = self.request(self.fefo + "?quantity=5")
        self.assertEqual((plan["ok"], plan["available_quantity"], plan["shortfall"],
                          [(i["batch"], i["suggested_quantity"]) for i in plan["items"]]),
                         (False, 4, 1, [("久", 4)]))

    def test_inactive_location_stock_excluded_from_alerts_and_fefo(self):
        self.store.create_location(dict(code="L2", name="二层"))
        self.inbound("默认", 2, 5)
        self.inbound("二层", 1, 3, location_code="L2")
        self.assertEqual((self.request(ALERTS)["totals"]["quantity"], self.request(self.fefo + "?quantity=1")["available_quantity"]), (8, 8))
        with self.store.connect() as conn:
            conn.execute("UPDATE locations SET active=0 WHERE code='L2'")
        data = self.request(ALERTS)
        self.assertEqual([(i["location_code"], i["batch"], i["quantity"]) for i in data["items"]], [("DEFAULT", "默认", 5)])
        self.assertEqual((data["totals"]["count"], data["totals"]["quantity"]), (1, 5))
        plan = self.request(self.fefo + "?quantity=6")
        self.assertEqual((plan["ok"], plan["available_quantity"], plan["shortfall"], [i["batch"] for i in plan["items"]]),
                         (False, 5, 1, ["默认"]))
        with self.store.connect() as conn:
            conn.execute("UPDATE locations SET active=0 WHERE code='DEFAULT'")
        data = self.request(ALERTS)
        self.assertEqual((data["items"], data["totals"]), ([], dict(count=0, quantity=0, alert_count=0, alert_quantity=0)))
        plan = self.request(self.fefo + "?quantity=1")
        self.assertEqual((plan["ok"], plan["available_quantity"], plan["shortfall"], plan["items"]), (False, 0, 1, []))

    def test_empty_alerts_and_header_only_csv(self):
        data = self.request(ALERTS)
        self.assertEqual((data["items"], data["by_part"], data["by_location"]), ([], [], []))
        self.assertEqual(data["totals"], dict(count=0, quantity=0, alert_count=0, alert_quantity=0))
        self.assertEqual(data["buckets"], {k: dict(count=0, quantity=0)
                                          for k in ("expired", "d0_30", "d31_60", "d61_90", "ok")})
        rows = self.request(EXPORT)
        self.assertIn("剩余天数", rows.fieldnames)
        self.assertEqual(list(rows), [])

    def test_invalid_as_of_rejected_on_both_routes(self):
        for path in (ALERTS, EXPORT):
            for value in ("", "2031-02-29", "20320228", "2032-2-8", "2032-02-28T00:00", "2032-02-28&as_of="):
                with self.subTest(path=path, value=value):
                    self.assertIn("as_of", self.request(path + "?as_of=" + value, 400)["error"])

    def test_invalid_days_rejected_on_both_routes(self):
        for path in (ALERTS, EXPORT):
            for value in ("", "0", "-1", "3.5", "1e2", "3651", "ten", "1&days=2"):
                with self.subTest(path=path, value=value):
                    self.assertIn("days", self.request(path + "?days=" + value, 400)["error"])

    def test_invalid_and_blank_expiries_follow_dated_stock(self):
        self.inbound("空日期", None, 2)
        self.inbound("坏日期", 4, 3)
        self.inbound("有效", 120, 1)
        # 模拟尚未经启动校验的异常数据，日期即使按字符串排在最前也不能抢先推荐。
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET expiry_date='2000-02-30' WHERE batch='坏日期'")
            conn.execute("UPDATE stock_items SET received_at='2030-01-01' WHERE batch='空日期'")
            conn.execute("UPDATE stock_items SET received_at='2031-01-01' WHERE batch='坏日期'")
        self.assertEqual([i["batch"] for i in self.request(ALERTS)["items"]], ["有效"])
        plan = self.request(self.fefo + "?quantity=5")
        self.assertEqual([(i["batch"], i["invalid_expiry"], i["suggested_quantity"]) for i in plan["items"]],
                         [("有效", False, 1), ("空日期", False, 2), ("坏日期", True, 2)])

    def test_fefo_earliest_first_and_partial_last_batch(self):
        self.inbound("晚", 20, 5)
        self.inbound("早", 0, 3, serial_no="S-1")
        self.inbound("中", 3, 4)
        other = self.store.create_part(dict(code="P2", name="其他", stock=8, expiry_date=on_day(1)))["id"]
        plan = self.request(self.fefo + "?quantity=6")
        self.assertTrue(plan["ok"])
        self.assertEqual((plan["requested_quantity"], plan["available_quantity"], plan["suggested_quantity"],
                          plan["shortfall"]), (6, 12, 6, 0))
        self.assertEqual([(i["batch"], i["serial_no"], i["available_quantity"], i["suggested_quantity"])
                          for i in plan["items"]], [("早", "S-1", 3, 3), ("中", "", 4, 3)])
        self.assertEqual(self.store.fefo(other, 8)["available_quantity"], 8)

    def test_fefo_ties_by_receipt_location_then_id(self):
        for location in ("Z", "A"):
            self.store.create_location(dict(code=location, name=location))
        for batch, loc in [("乙", "Z"), ("丙", "A"), ("甲", "A"), ("先入", "Z")]:
            self.inbound(batch, 3, location_code=loc)
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET received_at='2031-01-02'")
            conn.execute("UPDATE stock_items SET received_at='2031-01-01' WHERE batch='先入'")
        plan = self.request(self.fefo + "?quantity=4")
        self.assertEqual([(i["location_code"], i["batch"]) for i in plan["items"]],
                         [("Z", "先入"), ("A", "丙"), ("A", "甲"), ("Z", "乙")])

    def test_fefo_interleaved_receipt_layers(self):
        for d, batch, qty in [(1, "A", 2), (2, "B", 3), (3, "A", 6)]:
            with patch("server.utc_now", return_value=f"2031-01-0{d}T09:00:00Z"):
                self.inbound(batch, 30, qty)
        plan = self.request(self.fefo + "?quantity=4")
        self.assertEqual([(i["batch"], i["available_quantity"], i["suggested_quantity"]) for i in plan["items"]],
                         [("A", 8, 2), ("B", 3, 2)])
        self.assertEqual([i["suggested_quantity"] for i in self.store.fefo(self.part, 7)["items"]], [4, 3])

    def test_fefo_shortfall_and_no_writes(self):
        self.inbound("A", 2, 4)
        self.inbound("B", None, 1)
        with self.store.connect() as conn:
            before = list(conn.iterdump())
            plan = self.request(self.fefo + "?quantity=9")
            self.assertFalse(plan["ok"])
            self.assertEqual((plan["available_quantity"], plan["suggested_quantity"], plan["shortfall"]), (5, 5, 4))
            self.assertEqual([i["suggested_quantity"] for i in plan["items"]], [4, 1])
            self.assertEqual(list(conn.iterdump()), before)

    def test_read_only_across_expiry_rollover(self):
        self.inbound("昨日", 0, 7)
        self.inbound("今日", 1, 3)
        self.today.return_value = on_day(1)
        with self.store.connect() as conn:
            before = list(conn.iterdump())
            self.assertEqual(self.request(ALERTS)["buckets"]["expired"], dict(count=1, quantity=7))
            self.assertEqual([r["剩余天数"] for r in self.request(EXPORT)], ["-1", "0"])
            plan = self.request(self.fefo + "?quantity=3")
            self.assertEqual((plan["ok"], plan["available_quantity"], plan["items"][0]["batch"]), (True, 3, "今日"))
            self.assertEqual(list(conn.iterdump()), before)

    def test_fefo_missing_nonpositive_or_repeated_quantity(self):
        for query in ("", "?quantity=", "?quantity=0", "?quantity=-3", "?quantity=2.0", "?quantity=abc",
                      "?quantity=1&quantity=", "?quantity=9223372036854775808"):
            with self.subTest(query=query):
                self.assertIn("quantity", self.request(self.fefo + query, 400)["error"])

    def test_fefo_unknown_invalid_and_inactive_parts(self):
        for key, status in [("bad", 400), ("0", 400), ("-1", 400), ("9999", 404)]:
            self.assertIn("error", self.request(f"/api/parts/{key}/fefo?quantity=1", status))
        self.inbound("旧库存", 2)
        with self.store.connect() as conn:
            conn.execute("UPDATE parts SET active=0 WHERE id=?", (self.part,))
        self.assertIn("不存在", self.request(self.fefo + "?quantity=1", 404)["error"])
        self.assertEqual(self.request(ALERTS)["items"], [])

    def test_public_reports_preserve_write_auth(self):
        self.inbound("普通", 20)
        self.assertEqual(self.request("/api/auth/status"), {"required": True, "authenticated": False})
        self.assertEqual(self.request(ALERTS)["totals"]["quantity"], 1)
        self.assertEqual(list(self.request(EXPORT))[0]["批次"], "普通")
        self.assertTrue(self.request(self.fefo + "?quantity=1")["ok"])
        self.assertIn("error", self.request(f"/api/parts/{self.part}/movements", 401, "POST"))

    def test_csv_formula_guard_and_window_match(self):
        self.store.create_part(dict(code="+P", name='-轴套,"小"\n型号', spec="\ufeff  @规格", unit="@件",
                                    location="=2+2", batch="＝1+1", serial_no="-3", stock=3, expiry_date=on_day(3)))
        query = "?as_of=2032-02-29&days=1"
        row, = self.request(EXPORT + query)
        self.assertEqual([row[k] for k in ("零部件编码", "零部件名称", "规格", "单位", "库位编码", "库位名称", "批次", "序列号")],
                         ["'+P", "'-轴套,\"小\"\n型号", "'\ufeff  @规格", "'@件", "'=2+2", "'=2+2", "'＝1+1", "'-3"])
        self.assertEqual([row[k] for k in ("基准日", "预警天数", "剩余天数", "数量", "分级", "是否预警")],
                         ["2032-02-29", "1", "2", "3", "ok", "否"])
        self.assertEqual(self.request(ALERTS + query)["items"][0]["batch"], "＝1+1")

    def test_board_queries_export_escaping_and_late_responses(self):
        samples = {"empty": self.request(ALERTS), "noStock": self.request(self.fefo + "?quantity=4")}
        part = self.store.create_part(dict(code="<编码>", name="A&B", spec="<规格>", stock=3, unit="<件>",
                                          location="<库位>", batch="<批次>", serial_no="<序号>", expiry_date=on_day(2)))
        samples.update(part=part, report=self.request(ALERTS + "?days=1&as_of=2032-02-29"),
                       plan=self.request(f"/api/parts/{part['id']}/fefo?quantity=4"))
        result = subprocess.run(["node", str(Path(__file__).with_name("expiry_preview.cjs"))],
                                input=json.dumps(samples), encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expiry board OK", result.stdout)

    def run_frontend_race(self, scenario):
        """在临时库生成前后快照，由 Node 控制真实 app.js 的响应顺序。"""
        self.inbound("旧批次", 2, 2)
        samples = dict(dashboardBefore=self.request("/api/dashboard?audit_limit=6"),
                       reportOld=self.request(ALERTS + "?days=90"))
        part = self.store.create_part(dict(code="R6-NEW", name="新零件", unit="个", stock=3,
                                          batch="新批次", expiry_date=on_day(4)))
        self.assertEqual(part["id"], 2)
        samples.update(dashboardAfter=self.request("/api/dashboard?audit_limit=6"),
                       reportNew=self.request(ALERTS + "?days=1&as_of=2032-02-28"),
                       planNew=self.request("/api/parts/2/fefo?quantity=2"),
                       planMaximum=self.request("/api/parts/2/fefo?quantity=9007199254740991"))
        paths = ["/api/locations", "/api/stock", "/api/alerts", "/api/analytics", "/api/reports",
                 "/api/loans/overdue", ALERTS]
        samples["responses"] = {path: self.request(path) for path in paths}
        self.inbound("追加批次", 6, 4, part=part["id"])
        samples.update(dashboardChanged=self.request("/api/dashboard?audit_limit=6"),
                       planChanged=self.request("/api/parts/2/fefo?quantity=2"))
        self.store.add_movement(2, dict(kind="outbound", quantity=7))
        self.store.delete_part(2)
        samples["dashboardRemoved"] = self.request("/api/dashboard?audit_limit=6")
        self.assertEqual([samples[key]["version"] for key in
                          ("dashboardBefore", "dashboardAfter", "dashboardChanged", "dashboardRemoved")],
                         [2, 3, 4, 6])
        result = subprocess.run(["node", str(Path(__file__).with_name("expiry_preview.cjs")), scenario],
                                input=json.dumps(samples), encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expiry race OK " + scenario, result.stdout)

    def test_dashboard_reverse_responses_preserve_latest_state_and_fefo(self):
        self.run_frontend_race("dashboard-reverse")

    def test_dashboard_late_response_after_fefo_preserves_plan(self):
        self.run_frontend_race("dashboard-late-after-fefo")

    def test_expiry_old_success_after_new_success_keeps_latest_board(self):
        self.run_frontend_race("expiry-success-reverse")

    def test_fefo_old_error_after_new_success_keeps_plan(self):
        self.run_frontend_race("fefo-error-after-success")

    def test_fefo_inactive_part_invalidates_selection_and_pending_plan(self):
        self.run_frontend_race("part-inactive")

    def test_fefo_removed_part_invalidates_selection_and_pending_plan(self):
        self.run_frontend_race("part-removed")

    def test_dashboard_same_version_preserves_fefo_and_pending_request(self):
        self.run_frontend_race("dashboard-same-version")

    def test_dashboard_data_change_and_restore_invalidate_fefo(self):
        self.run_frontend_race("dashboard-data-change")

    def test_fefo_quantity_form_maximum_and_exact_rendering(self):
        self.run_frontend_race("quantity-maximum")

    def test_fefo_quantity_safe_integer_maximum_accepted(self):
        self.inbound("边界库存", 2, 3)
        with self.store.connect() as conn:
            before = list(conn.iterdump())
            plan = self.request(self.fefo + "?quantity=9007199254740991")
            self.assertEqual((plan["ok"], plan["requested_quantity"], plan["available_quantity"],
                              plan["suggested_quantity"], plan["shortfall"]),
                             (False, 9007199254740991, 3, 3, 9007199254740988))
            self.assertEqual(list(conn.iterdump()), before)

    def test_fefo_quantity_above_safe_integer_rejected(self):
        with self.store.connect() as conn:
            before = list(conn.iterdump())
            for value in ("9007199254740992", "9007199254740993", "9223372036854775807",
                          "9223372036854775808"):
                with self.subTest(quantity=value):
                    error = self.request(self.fefo + "?quantity=" + value, 400)
                    self.assertEqual(error, {"error": "quantity 超出整数范围"})
            self.assertEqual(list(conn.iterdump()), before)
