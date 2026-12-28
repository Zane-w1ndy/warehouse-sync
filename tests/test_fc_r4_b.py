"""v5.5 的 ABC、集中度、库存健康和报表接口回归。"""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from server import WarehouseStore, build_server

if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection


class InventoryAnalyticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "analytics.db"
        self.store = WarehouseStore(self.db, seed=False)

    def part(self, code, cost, stock=1, **fields):
        return self.store.create_part(dict(code=code, name="零件" + code, stock=stock, avg_cost=cost, **fields))["id"]

    def test_abc_exact_thresholds_include_crossing_sku(self):
        first = self.part("A", 30, 2)
        for code, value in zip("BCDEF", [20, 10, 5, 3, 2]):
            self.part(code, value)
        abc = self.store.analytics()["abc"]
        self.assertEqual(abc["totals"], dict(sku_count=6, quantity=7, amount=100, amount_cents=10000, share=1))
        self.assertEqual((abc["items"][0]["id"], abc["items"][0]["name"]), (first, "零件A"))
        self.assertEqual([(i["code"], i["cumulative_share"], i["category"]) for i in abc["items"]], [
            ("A", 0.6, "A"), ("B", 0.8, "A"), ("C", 0.9, "A"),
            ("D", 0.95, "B"), ("E", 0.98, "B"), ("F", 1, "C"),
        ])
        self.assertEqual(abc["classes"], {
            "A": dict(sku_count=3, quantity=4, amount=90, amount_cents=9000, share=0.9),
            "B": dict(sku_count=2, quantity=2, amount=8, amount_cents=800, share=0.08),
            "C": dict(sku_count=1, quantity=1, amount=2, amount_cents=200, share=0.02),
        })
        self.assertIn("95%", abc["formula"])

    def test_abc_thresholds_ignore_display_rounding(self):
        for code, value in zip("XYZ", ["800.01", "150.00", "49.99"]):
            self.part(code, value)
        items = self.store.analytics()["abc"]["items"]
        self.assertEqual([(i["cumulative_share"], i["category"]) for i in items],
                         [(0.8, "A"), (0.95, "B"), (1, "C")])

    def test_abc_equal_amounts_order_by_code(self):
        for code in "JIHGFEDCBA":
            self.part(code, 2)
        items = self.store.analytics()["abc"]["items"]
        self.assertEqual([i["code"] for i in items], list("ABCDEFGHIJ"))
        self.assertEqual([i["category"] for i in items], ["A"] * 9 + ["B"])

    def test_abc_zero_cost_or_no_available_stock(self):
        self.part("FREE", 0, 3, unit_price=999)
        self.part("EMPTY", 40, 0)
        self.part("HOLD", 200, 5, status="quarantine")
        self.part("OLD", 80, 4, expiry_date="2000-01-01")
        self.part("MAIN", 97)
        self.part("TAIL", 3)
        abc = self.store.analytics()["abc"]
        self.assertEqual([(i["code"], i["quantity"], i["category"], i["amount_cents"]) for i in abc["items"]], [
            ("MAIN", 1, "A", 9700), ("TAIL", 1, "C", 300), ("EMPTY", 0, "C", 0),
            ("FREE", 3, "C", 0), ("HOLD", 0, "C", 0), ("OLD", 0, "C", 0),
        ])
        self.assertEqual(abc["classes"]["B"]["sku_count"], 0)
        self.assertEqual(abc["totals"]["quantity"], 5)

    def test_abc_round_once_per_sku_conserves_cents(self):
        self.part("HALF", "0.335", 3, unit_price=55)
        self.part("SMALL", "0.004", 2)
        self.part("OTHER", "0.255", 1)
        abc = self.store.analytics()["abc"]
        self.assertEqual([i["amount_cents"] for i in abc["items"]], [101, 26, 1])
        self.assertEqual(abc["totals"]["amount_cents"], 128)
        self.assertEqual(sum(group["amount_cents"] for group in abc["classes"].values()), 128)

    def test_abc_moving_average_across_locations_and_statuses(self):
        part = self.part("MIX", 10, location="A", unit_price=99)
        self.store.create_location(dict(code="B", name="库位 B"))
        self.store.add_movement(part, dict(kind="inbound", quantity=2, unit_cost=20, location_code="B"))
        self.store.add_movement(part, dict(kind="inbound", quantity=1, unit_cost=30, status="quarantine"))
        data = self.store.analytics()
        # 四件实物的移动均价为 20，只有三件可用，各库位也按同一均价计。
        self.assertEqual((data["aging"]["total_value"], data["abc"]["totals"]["amount_cents"]), (60, 6000))
        self.assertEqual([(r["location"], r["amount_cents"]) for r in data["inventory_concentration"]["by_location"]],
                         [("B", 4000), ("A", 2000)])
        blocked = next(f for f in data["health_score"]["factors"] if f["key"] == "blocked")
        self.assertEqual((blocked["numerator"], blocked["denominator"], blocked["share"]), (2000, 8000, 0.25))

    def test_abc_empty_warehouse(self):
        data = self.store.analytics()
        abc = data["abc"]
        self.assertEqual(abc["items"], [])
        for item in [abc["totals"], *[abc["classes"][key] for key in "ABC"]]:
            self.assertEqual(item, dict(sku_count=0, quantity=0, amount_cents=0, amount=0, share=0))
        self.assertTrue(data["inventory_concentration"]["empty"])
        self.assertEqual(data["inventory_concentration"]["by_location"], [])

    def test_concentration_top_five_and_ten(self):
        for value in range(1, 13):
            self.part(str(value), value)
        result = self.store.analytics()["inventory_concentration"]
        self.assertFalse(result["empty"])
        # 12 + … + 8 = 50，12 + … + 3 = 75，总额 78。
        self.assertEqual((result["top5_share"], result["top10_share"]), (0.641, 0.9615))
        self.assertEqual(result["location_hhi"], 1)

    def test_concentration_sku_and_location_hhi(self):
        self.part("X", 20, 3, location="L")
        self.part("Y", 30, location="L")
        self.part("Z", 10)
        self.part("Q", 500, status="quarantine", location="M")
        result = self.store.analytics()["inventory_concentration"]
        # 0.6² + 0.3² + 0.1² = 0.46，库位汇总后 0.9² + 0.1² = 0.82。
        self.assertEqual((result["hhi"], result["location_hhi"]), (0.46, 0.82))
        self.assertEqual((result["top5_share"], result["top10_share"]), (1, 1))
        self.assertEqual(result["by_location"], [
            dict(location="L", amount_cents=9000, amount=90, share=0.9),
            dict(location="未分配", amount_cents=1000, amount=10, share=0.1),
        ])

    def test_concentration_transfer_keeps_fractional_cents(self):
        part = self.part("SPLIT", "0.005", 3)
        for location in ("B", "A"):
            self.store.create_location(dict(code=location, name=location))
            self.store.transfer(dict(part_id=part, source_location="DEFAULT", target_location=location, quantity=1))
        data = self.store.analytics()
        result = data["inventory_concentration"]
        self.assertEqual(data["abc"]["totals"]["amount_cents"], 2)
        self.assertEqual([(row["location"], row["amount_cents"]) for row in result["by_location"]],
                         [("A", 1), ("B", 1), ("未分配", 0)])
        self.assertEqual((result["hhi"], result["location_hhi"]), (1, 0.5))

    def test_concentration_zero_amount(self):
        self.part("GIFT", 0, 8, unit_price=10)
        result = self.store.analytics()["inventory_concentration"]
        self.assertTrue(result["empty"])
        self.assertEqual([result[key] for key in ("top5_share", "top10_share", "hhi", "location_hhi")], [0] * 4)
        self.assertEqual(result["by_location"][0]["share"], 0)

    def test_health_weighted_score_and_ranked_risks(self):
        idle = self.part("P", 10, 4)
        moving = self.part("Q", 10, 7, min_stock=7)
        self.store.add_movement(moving, dict(kind="outbound", quantity=1))
        self.part("D", 10, expiry_date="2000-01-01")
        self.part("E", 15, status="quarantine")
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET received_at=? WHERE part_id=?",
                         ((date.today() - timedelta(days=91)).isoformat(), idle))
        health = self.store.analytics(30)["health_score"]
        # 可用 100 元，实物 125 元，低库存 1/4。100 - 12 - 10 - 5 - 5 = 68。
        self.assertEqual(health["score"], 68)
        self.assertEqual([(f["key"], f["weight"], f["share"], f["deduction"]) for f in health["factors"]], [
            ("idle", 30, 0.4, 12), ("aged", 25, 0.4, 10), ("blocked", 25, 0.2, 5), ("low_stock", 20, 0.25, 5),
        ])
        self.assertEqual([(r["code"], r["factor"], r["amount_cents"], r["deduction"]) for r in health["risks"]], [
            ("P", "idle", 4000, 12), ("P", "aged", 4000, 10), ("Q", "low_stock", 1000, 5),
            ("E", "blocked", 1500, 3), ("D", "blocked", 1000, 2),
        ])
        self.assertEqual(health["risks"][2]["reason"], "低于最低库存")
        self.assertIn("四舍五入", health["formula"])

    def test_health_aging_layers_and_final_rounding(self):
        part = self.part("LAYERS", 8, 2)
        layers = [[(date.today() - timedelta(days=age)).isoformat(), 1] for age in (91, 90)]
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET received_at=?, receipt_layers=? WHERE part_id=?",
                         (layers[0][0], json.dumps(layers), part))
        data = self.store.analytics()
        self.assertEqual([b["quantity"] for b in data["aging"]["buckets"]], [0, 1, 1, 0])
        health = data["health_score"]
        self.assertEqual(health["score"], 58)  # 100 - 30 - 12.5 = 57.5
        self.assertEqual([(r["factor"], r["amount"]) for r in health["risks"]], [("idle", 16), ("aged", 8)])

    def test_health_window_and_replenishment_below_min(self):
        part = self.part("MOVE", 10, 5, min_stock=2)
        self.store.add_movement(part, dict(kind="outbound", quantity=3))
        with self.store.connect() as conn:
            conn.execute("UPDATE movements SET created_at=? WHERE part_id=? AND kind='outbound'",
                         ((date.today() - timedelta(days=10)).isoformat(), part))
        suggestion = self.store.replenishment(30, 30)["items"][0]
        self.assertEqual((suggestion["suggested_qty"], suggestion["below_min"]), (3, False))
        self.assertEqual(self.store.analytics(7)["health_score"]["score"], 70)
        monthly = self.store.analytics(30)["health_score"]
        self.assertEqual((monthly["score"], monthly["risks"]), (100, []))

    def test_report_tabs_keep_latest_response(self):
        def snapshot(days):
            return {"analytics": self.store.analytics(days), "reports": self.store.reports(days)}

        samples = {"empty": snapshot(7)}
        for age in (10, 50):
            part = self.part(f"WINDOW-{age}", 10, 2)
            self.store.add_movement(part, dict(kind="outbound", quantity=1))
            with self.store.connect() as conn:
                conn.execute("UPDATE movements SET created_at=? WHERE part_id=? AND kind='outbound'",
                             ((date.today() - timedelta(days=age)).isoformat(), part))
        samples.update({days: snapshot(days) for days in (7, 30, 90)})
        result = subprocess.run(["node", str(Path(__file__).with_name("reports_preview.cjs"))],
                                input=json.dumps(samples), encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_health_insufficient_without_physical_stock(self):
        self.assertIsNone(self.store.analytics()["health_score"]["score"])
        self.part("EMPTY", 42, 0, min_stock=5)
        health = self.store.analytics()["health_score"]
        self.assertEqual((health["score"], health["status"], health["risks"]), (None, "数据不足", []))

    def test_health_zero_cost_quantity_and_tie_break(self):
        for code in "FEDCBA":
            self.part(code, 0)
        health = self.store.analytics()["health_score"]
        self.assertEqual(health["score"], 70)
        self.assertEqual(health["factors"][0]["unit"], "数量")
        self.assertEqual([(r["code"], r["deduction"], r["amount"]) for r in health["risks"]],
                         [(code, 5, 0) for code in "ABCDE"])

    def test_health_expiry_refresh_with_only_blocked_stock(self):
        self.part("EXP", 9, 2, expiry_date="2090-01-01")
        with patch.object(self.store, "_today", return_value="2090-01-02"):
            data = self.store.analytics()
        self.assertEqual((data["abc"]["totals"]["amount_cents"], data["aging"]["total_quantity"]), (0, 0))
        self.assertTrue(data["inventory_concentration"]["empty"])
        health = data["health_score"]
        self.assertEqual(health["score"], 75)
        self.assertEqual([(r["factor"], r["amount"]) for r in health["risks"]], [("blocked", 18)])

    def test_abc_standalone_matches_five_sku_snapshot(self):
        self.assertEqual(self.store.analytics_abc()["items"], [])
        for code, amount in zip("ABCDE", [80, 15, 4, 1, 0]):
            self.part(code, amount)
        abc = self.store.analytics_abc()
        self.assertEqual(abc, self.store.analytics()["abc"])
        self.assertEqual([(i["code"], i["cumulative_share"], i["category"]) for i in abc["items"]], [
            ("A", 0.80, "A"), ("B", 0.95, "A"), ("C", 0.99, "B"), ("D", 1, "C"), ("E", 1, "C"),
        ])
        self.assertEqual([abc["classes"][k]["amount_cents"] for k in "ABC"], [9500, 400, 100])
        self.assertEqual(abc["totals"]["amount_cents"], 10000)

    def test_http_analytics_contract_and_invalid_days(self):
        self.part("HTTP", 12, 3)
        with build_server(host="127.0.0.1", port=0, db_path=self.db) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            worker.start()
            try:
                with closing(http_connection(server)) as client:
                    client.request("GET", "/api/analytics/abc")
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn("application/json", response.getheader("Content-Type"))
                    abc = json.loads(response.read())
                    self.assertEqual(abc["totals"]["amount_cents"], 3600)
                    self.assertEqual(abc["items"][0]["code"], "HTTP")
                for days, status in [(7, 200), (0, 400), (366, 400)]:
                    with closing(http_connection(server)) as client:
                        client.request("GET", f"/api/analytics?days={days}")
                        response = client.getresponse()
                        self.assertEqual(response.status, status)
                        self.assertIn("application/json", response.getheader("Content-Type"))
                        body = json.loads(response.read())
                        if days == 7:
                            self.assertEqual(abc, body["abc"])
                            self.assertEqual((body["days"], body["turnover"]["closing_value"], body["aging"]["total_quantity"]),
                                             (7, 36, 3))
                            self.assertEqual(body["abc"]["classes"]["A"]["amount_cents"], 3600)
                            self.assertEqual(body["inventory_concentration"]["hhi"], 1)
                            self.assertEqual(body["health_score"]["score"], 70)
                            self.assertEqual(body["health_score"]["risks"][0]["reason"], "近 7 天无出库")
            finally:
                server.shutdown()
                worker.join()
