"""v5.14 只读报表及 r11 反例。固定东八区日期，每例独立临时库。"""
import csv
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from server import AppError, WarehouseStore
if __package__:
    from . import test_v513 as previous
else:
    import test_v513 as previous


RISK = "/api/analytics/stockout-risk"
RISK_CSV = "/api/export/stockout-risk.csv"
SCORE = "/api/analytics/supplier-scorecard"
SCORE_CSV = "/api/export/supplier-scorecard.csv"
QUERY = "?days=14&alpha=0.50&min_history=2"


class Fixture(unittest.TestCase):
    setUp = previous.V513Tests.setUp
    dump = previous.V513Tests.dump
    traced = previous.V513Tests.traced
    start_http = previous.V513Tests.start_http
    request = previous.V513Tests.request
    csv_response = previous.V513Tests.csv_response
    stock = previous.V513Tests.stock
    outbound = previous.V513Tests.outbound
    sheet = previous.V513Tests.sheet
    add_part = previous.V513Tests.add_part
    pair = previous.V513Tests.pair
    forecast = previous.V513Tests.forecast

    def risk(self, **kw):
        params = dict(days=14, alpha="0.50", min_history=2)
        return self.store.stockout_risk(**{**params, **kw})

    def score(self, **kw):
        return self.store.supplier_scorecard(**kw)

    def supplier(self, name, part=None):
        with self.store.connect() as c:
            c.execute("UPDATE parts SET supplier=? WHERE id=?", (name, part or self.part))

    def inbound(self, stamp, part=None):
        with self.store.connect() as c:
            return c.execute("""INSERT INTO movements(part_id,kind,quantity,operator,version,created_at)
                VALUES(?,'inbound',1,'fixture',1,?)""", (part or self.part, stamp)).lastrowid

    def huge(self):
        self.stock(1)
        self.stock(1, batch="C")
        with self.store.connect() as c:
            c.execute("UPDATE stock_items SET quantity=?", (2**62,))

    def invalid(self, route, queries, reason):
        server = self.start_http()
        export = route.replace("/analytics/", "/export/") + ".csv"
        for query in queries:
            for path in (route, export):
                with self.subTest(path=path, query=query):
                    error = self.request(server, path + "?" + query, 400)
                    self.assertIn(reason, error["error"])


class RiskTests(Fixture):
    def row(self, stock=0, **kw):
        self.pair()
        if stock:
            self.stock(stock)
        return self.risk(**kw)["rows"][0]

    def test_default_parameters(self):
        summary = self.store.stockout_risk()["summary"]
        self.assertEqual(summary["params"], dict(days=90, alpha=.30, min_history=7, lead_days=7,
                                                  review_days=14, safety_days=3, location_id=None))
        self.assertEqual((summary["window_start"], summary["window_end"]), ("2031-12-17", "2032-03-15"))

    def test_hand_calculated_ses_and_targets(self):
        row = self.row(48)
        self.assertEqual(row, dict(product_id=self.part, code="P", name="轴承", unit="个", stock=48,
                                   level=6., forecast_daily=6., safety_stock_units=18, reorder_point_units=60,
                                   target_units=144, suggested_order_units=96, days_covered=8,
                                   status="warning", reason=None))
        self.assertEqual(self.forecast()["rows"][0]["forecast_total"], 18.)

    def test_zero_stock_precedes_critical(self):
        row = self.row()
        self.assertEqual((row["status"], row["days_covered"], row["suggested_order_units"]),
                         ("out_of_stock", 0, 144))

    def test_lead_boundary_floors_partial_day(self):
        row = self.row(47)
        self.assertEqual((row["days_covered"], row["status"]), (7, "critical"))

    def test_lead_plus_one_warning(self):
        row = self.row(12, lead_days=1)
        self.assertEqual((row["days_covered"], row["reorder_point_units"], row["status"]), (2, 24, "warning"))

    def test_reorder_equality_ok(self):
        row = self.row(60)
        self.assertEqual((row["status"], row["suggested_order_units"]), ("ok", 84))

    def test_target_exact_zero(self):
        self.assertEqual(self.row(144)["suggested_order_units"], 0)

    def test_excess_never_negative(self):
        self.assertEqual(self.row(500)["suggested_order_units"], 0)

    def test_zero_safety_critical_before_reorder_equality(self):
        row = self.row(42, safety_days=0)
        self.assertEqual((row["safety_stock_units"], row["reorder_point_units"], row["status"]), (0, 42, "critical"))

    def test_round_daily_before_ceiling(self):
        # 末三日为 1、0、1，水平 0.625。24 天按 0.63 计算得到 16。
        self.outbound(1, "2032-03-13", self.location)
        self.outbound(1, location=self.location)
        self.stock(5)
        row = self.risk()["rows"][0]
        self.assertEqual([row[k] for k in ("level", "safety_stock_units", "reorder_point_units",
                                          "target_units", "suggested_order_units", "days_covered")],
                         [.63, 2, 7, 16, 11, 7])

    def test_rounded_zero_daily_has_no_coverage(self):
        self.stock(1)
        for day in ("2032-03-02", "2032-03-03"):
            self.outbound(1, day, self.location)
        row = self.risk()["rows"][0]
        self.assertEqual((row["forecast_daily"], row["days_covered"], row["target_units"], row["status"]),
                         (0, None, 0, "ok"))

    def test_day_one_initial_level_and_padding(self):
        self.outbound(8192, "2032-03-02", self.location)
        self.outbound(10, location=self.location)
        self.assertEqual(self.risk()["rows"][0]["forecast_daily"], 6)

    def test_same_day_history_insufficient_even_with_no_stock(self):
        self.outbound(3, location=self.location)
        self.outbound(5, location=self.location)
        row = self.risk()["rows"][0]
        self.assertEqual((row["status"], row["reason"], row["suggested_order_units"]),
                         ("insufficient_history", "INSUFFICIENT_HISTORY", 0))

    def test_insufficient_nulls_keep_stock(self):
        row = self.row(4, min_history=3)
        self.assertEqual([row[k] for k in ("stock", "level", "forecast_daily", "days_covered",
                                          "safety_stock_units", "reorder_point_units", "target_units")],
                         [4, None, None, None, None, None, None])

    def test_no_outbound_excluded(self):
        self.stock(20)
        self.outbound(3, "2032-03-01T15:59:59Z", self.location)
        result = self.risk()
        self.assertEqual(result["excluded"], [dict(product_id=self.part, code="P", reason="NO_OUTBOUND")])
        self.assertEqual((result["rows"], result["summary"]["product_count"]), ([], 0))

    def test_future_and_unparseable_warn_once(self):
        a = self.outbound(10, "2032-03-15T16:00:00Z", self.location)
        b = self.outbound(11, "unknown", self.location)
        result = self.risk()
        self.assertEqual(result["summary"]["warnings"], [dict(kind="future_date", movement_id=a),
                                                          dict(kind="unknown_date", movement_id=b)])
        self.assertEqual(result["rows"], [])

    def test_invalidated_count_movements_excluded(self):
        self.pair()
        self.sheet("2032-03-13", status="draft", movement=self.outbound(6))
        self.sheet("2032-03-14", reversed_at="2032-03-15", movement=self.outbound(7))
        self.assertEqual(self.risk()["rows"][0]["forecast_daily"], 6)

    def test_location_uses_slices_and_scoped_stock(self):
        loc = self.store.create_location({"code": "TEST"})["id"]
        self.stock(30, loc)
        self.stock(12)
        self.outbound(8, "2032-03-14", loc, slices=[(loc, 4), (self.location, 4)])
        self.outbound(20, location=loc, slices=[(loc, 10), (self.location, 10)])
        row = self.risk(location_id=str(loc))["rows"][0]
        self.assertEqual((row["stock"], row["forecast_daily"], row["days_covered"]), (30, 6, 5))
        self.assertEqual(self.risk()["rows"][0]["forecast_daily"], 12)

    def test_other_bin_demand_excluded(self):
        self.pair()
        loc = self.store.create_location({"code": "EMPTY"})["id"]
        self.assertEqual(self.risk(location_id=loc)["excluded"][0]["reason"], "NO_OUTBOUND")

    def test_expiry_today_included_quarantine_ignored(self):
        self.pair()
        for batch, qty in [("A", 12), ("B", 4), ("C", 3)]:
            self.stock(qty, batch=batch)
        with self.store.connect() as c:
            c.execute("UPDATE stock_items SET expiry_date='2032-03-15' WHERE batch='A'")
            c.execute("UPDATE stock_items SET expiry_date='2032-03-14' WHERE batch='B'")
            c.execute("UPDATE stock_items SET status='quarantine' WHERE batch='C'")
        self.assertEqual(self.risk()["rows"][0]["stock"], 12)

    def test_status_order_and_summary(self):
        self.outbound(2, location=self.location)
        for code, qty in [("A", 60), ("B", 48), ("C", 42), ("D", 0)]:
            pid = self.add_part(code)
            self.pair(pid)
            if qty:
                self.stock(qty, part=pid)
        result = self.risk()
        self.assertEqual([i["code"] for i in result["rows"]], ["D", "C", "B", "A", "P"])
        s = result["summary"]
        self.assertEqual(s["status_counts"], dict(out_of_stock=1, critical=1, warning=1, ok=1, insufficient_history=1))
        self.assertEqual((s["product_count"], s["total_suggested_units"], s["total_safety_units"],
                          s["total_reorder_point_units"]), (5, 426, 72, 240))

    def test_ties_use_quantity_then_code(self):
        self.pair()
        self.pair(self.add_part("A"))
        self.pair(self.add_part("Z"), second=12)
        self.assertEqual([i["code"] for i in self.risk()["rows"]], ["Z", "A", "P"])

    def test_inactive_parts_absent_even_from_exclusions(self):
        self.pair()
        with self.store.connect() as c:
            c.execute("UPDATE parts SET active=0")
        result = self.risk()
        self.assertEqual((result["rows"], result["excluded"]), ([], []))

    def test_limits_inclusive(self):
        self.pair()
        row = self.risk(alpha=".05", days=365, lead_days=180, review_days=90, safety_days=60)["rows"][0]
        self.assertEqual((row["level"], row["target_units"]), (.69, 228))
        self.assertEqual(self.risk(alpha=".95", min_history=60, review_days=1)["rows"][0]["status"],
                         "insufficient_history")

    def test_invalid_days(self):
        self.invalid(RISK, ["days=13", "days=366", "days=14.0"], "days")

    def test_invalid_alpha(self):
        self.invalid(RISK, ["alpha=0.04", "alpha=0.96", "alpha=.500", "alpha=1e-1", "alpha=0_._2"], "alpha")

    def test_invalid_history(self):
        self.invalid(RISK, ["min_history=1", "min_history=61", "min_history="], "min_history")

    def test_invalid_lead(self):
        self.invalid(RISK, ["lead_days=0", "lead_days=181", "lead_days=3.5"], "lead_days")

    def test_invalid_review(self):
        self.invalid(RISK, ["review_days=0", "review_days=91", "review_days=x"], "review_days")

    def test_invalid_safety(self):
        self.invalid(RISK, ["safety_days=-1", "safety_days=61", "safety_days=1.1"], "safety_days")

    def test_invalid_location(self):
        self.invalid(RISK, ["location_id=0", "location_id=99999", "location_id=x", "location_id="], "location_id")

    def test_unknown_risk_field(self):
        self.invalid(RISK, ["horizon=5", "as_of=2032-03-15"], "未知参数")

    def test_duplicate_risk_field(self):
        self.invalid(RISK, ["days=14&days=15"], "重复")


class ScoreTests(Fixture):
    def sample(self):
        self.supplier("甲")
        q, r = self.add_part("Q"), self.add_part("R")
        self.supplier("甲", q)
        self.supplier("乙", r)
        self.stock(3, cost=2)
        self.stock(4, part=q, cost=0)
        self.stock(1, part=r, cost=3)
        self.pair()
        self.inbound("2031-12-01")
        self.inbound("2032-03-10T16:00:00Z", q)

    def test_defaults_and_dates(self):
        s = self.score()["summary"]
        self.assertEqual(s["params"], dict(days=90, top_n=None, min_sku=1))
        self.assertEqual((s["window_start"], s["window_end"], s["as_of"], s["warnings"]),
                         ("2031-12-17", "2032-03-15", "2032-03-15", []))

    def test_empty_and_unicode_whitespace_group(self):
        self.supplier(" \t　", self.add_part("W"))
        rows = self.score()["rows"]
        self.assertEqual([(r["supplier"], r["sku_count"]) for r in rows], [("未设置", 2)])

    def test_trim_names_without_case_folding(self):
        self.supplier(" ab ")
        self.supplier("ab", self.add_part("Q"))
        self.supplier("AB", self.add_part("R"))
        self.assertEqual([r["supplier"] for r in self.score()["rows"]], ["ab", "AB"])

    def test_multi_sku_totals_and_shares(self):
        self.sample()
        report = self.score()
        self.assertEqual(report["rows"][0], dict(supplier="甲", sku_count=2, stock_sku_count=2, stock_qty=7,
            stock_value_cents=600, missing_cost_sku_count=1, outbound_qty=14, outbound_sku_count=1,
            no_outbound_sku_count=1, stockout_sku_count=0, last_inbound_date="2032-03-11",
            sku_share_pct=66.67, value_share_pct=66.67))
        s = report["summary"]
        self.assertEqual((s["supplier_count"], s["total_sku_count"], s["total_stock_qty"],
                          s["total_stock_value_cents"], s["total_outbound_qty"], s["truncated"]),
                         (2, 3, 8, 900, 14, False))

    def test_missing_cost_not_replaced_with_sale_price(self):
        self.stock(9, cost=0)
        with self.store.connect() as c:
            c.execute("UPDATE parts SET unit_price=99")
        row = self.score()["rows"][0]
        self.assertEqual((row["missing_cost_sku_count"], row["stock_value_cents"], row["value_share_pct"]),
                         (1, 0, 0.))

    def test_per_sku_round_half_cent(self):
        self.stock(3, cost=1.005)
        self.stock(1, part=self.add_part("Q"), cost=.005)
        self.assertEqual(self.score()["summary"]["total_stock_value_cents"], 303)

    def test_share_half_up_boundary(self):
        self.stock(1, cost=1)
        other = self.add_part("Q")
        self.supplier("Q", other)
        self.stock(1, part=other, cost=31)
        self.assertEqual([r["value_share_pct"] for r in self.score()["rows"]], [96.88, 3.13])

    def test_demand_without_stock_and_idle_stock(self):
        self.pair()
        self.stock(8, part=self.add_part("IDLE"))
        self.add_part("EMPTY")
        row = self.score()["rows"][0]
        self.assertEqual([row[k] for k in ("stock_sku_count", "stockout_sku_count", "outbound_sku_count",
                                          "no_outbound_sku_count")], [1, 2, 1, 1])

    def test_last_inbound_outside_window_and_future(self):
        self.inbound("2027-06-02")
        self.inbound("2029-12-31T17:00:00Z")
        self.inbound("2032-03-16")
        self.inbound("bad-date")
        self.assertEqual(self.score(days=14)["rows"][0]["last_inbound_date"], "2030-01-01")

    def test_void_inbound_and_reversed_outbound_ignored(self):
        self.sheet("2032-03-10", status="void", movement=self.inbound("2032-03-10"))
        self.sheet("2032-03-10", reversed_at="2032-03-11", movement=self.outbound(12))
        row = self.score()["rows"][0]
        self.assertEqual((row["last_inbound_date"], row["outbound_qty"], row["outbound_sku_count"]), (None, 0, 0))

    def test_cutoff_and_future_warning(self):
        self.outbound(9, "2032-03-01T15:59:59Z", self.location)
        self.outbound(3, "2032-03-01T16:00:00Z", self.location)
        mid = self.outbound(4, "2032-03-16", self.location)
        summary = self.score(days=14)["summary"]
        self.assertEqual(summary["total_outbound_qty"], 3)
        self.assertEqual(summary["warnings"], [dict(kind="future_date", movement_id=mid)])

    def test_split_outbound_counted_once(self):
        self.outbound(8, slices=[(self.location, 5), (self.location, 3)])
        self.assertEqual(self.score()["rows"][0]["outbound_qty"], 8)

    def test_inactive_excluded_from_all_denominators(self):
        self.sample()
        with self.store.connect() as c:
            c.execute("UPDATE parts SET active=0 WHERE code='P'")
        result = self.score()
        self.assertEqual(result["summary"]["total_outbound_qty"], 0)
        self.assertEqual([(r["supplier"], r["sku_share_pct"], r["value_share_pct"]) for r in result["rows"]],
                         [("乙", 50., 100.), ("甲", 50., 0.)])

    def test_all_inactive_empty_summary(self):
        with self.store.connect() as c:
            c.execute("UPDATE parts SET active=0")
        result = self.score(top_n=1)
        self.assertEqual((result["rows"], result["summary"]["total_sku_count"],
                          result["summary"]["supplier_count"], result["summary"]["truncated"]), ([], 0, 0, False))

    def test_only_available_unexpired_valued(self):
        self.stock(5)
        self.stock(6, batch="C")
        with self.store.connect() as c:
            c.execute("UPDATE stock_items SET status='quarantine' WHERE batch='B'")
            c.execute("UPDATE stock_items SET expiry_date='2032-03-14' WHERE batch='C'")
        row = self.score()["rows"][0]
        self.assertEqual((row["stock_qty"], row["stock_value_cents"], row["stockout_sku_count"]), (0, 0, 1))

    def test_filter_before_top_keeps_global_shares(self):
        self.sample()
        self.stock(100, part=self.add_part("BIG"), cost=9)
        result = self.score(min_sku=2, top_n=1)
        self.assertEqual([(r["supplier"], r["sku_share_pct"], r["value_share_pct"]) for r in result["rows"]],
                         [("甲", 50., .66)])
        s = result["summary"]
        self.assertEqual((s["supplier_count"], s["total_stock_value_cents"], s["truncated"]), (1, 90900, False))

    def test_top_n_truncation_and_count(self):
        self.sample()
        result = self.score(top_n=1)
        self.assertEqual([r["supplier"] for r in result["rows"]], ["甲"])
        self.assertEqual((result["summary"]["supplier_count"], result["summary"]["truncated"]), (2, True))
        self.assertFalse(self.score(top_n=2)["summary"]["truncated"])

    def test_equal_value_order_by_count_then_codepoint(self):
        self.supplier("乙")
        for code, name in [("Q", "a"), ("R", "Z"), ("S", "甲"), ("T", "中"), ("U", "甲")]:
            self.supplier(name, self.add_part(code))
        self.assertEqual([r["supplier"] for r in self.score()["rows"]], ["甲", "Z", "a", "中", "乙"])

    def test_big_outbound_sum_is_exact(self):
        self.pair(first=2**62, second=2**62)
        self.assertEqual(self.score()["summary"]["total_outbound_qty"], 9223372036854775808)

    def test_inclusive_upper_limits(self):
        result = self.score(days=365, top_n=200, min_sku=1000)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["summary"]["params"], dict(days=365, top_n=200, min_sku=1000))

    def test_bad_days(self):
        self.invalid(SCORE, ["days=13", "days=366", "days=bad"], "days")

    def test_bad_top(self):
        self.invalid(SCORE, ["top_n=0", "top_n=201", "top_n=", "top_n=2.0"], "top_n")

    def test_bad_minimum(self):
        self.invalid(SCORE, ["min_sku=0", "min_sku=1001", "min_sku=NaN"], "min_sku")

    def test_unknown_score_field(self):
        self.invalid(SCORE, ["location_id=1", "sort=value"], "未知参数")

    def test_duplicate_top(self):
        self.invalid(SCORE, ["top_n=2&top_n=1"], "重复")


class ReviewTests(Fixture):
    def reject_advice(self, field, value):
        self.pair()
        self.stock(1, cost=1)
        params = dict(days=2, lead_time_days=1, **{field: value})
        for action in (self.store.replenishment_advice,
                       lambda **kw: self.store.export_suggestions_csv("replenishment", **kw)):
            with self.assertRaisesRegex(AppError, field):
                action(**params)
        self.invalid("/api/analytics/replenishment", [f"days=2&lead_time_days=1&{field}={value}"], field)

    def test_service_z_excess_precision(self):
        self.reject_advice("service_z", "1.00000000000000000000000000001")

    def test_service_z_dirty_underscores(self):
        self.reject_advice("service_z", "1_._2")

    def test_holding_rate_underflow(self):
        self.reject_advice("holding_rate", "1e-400")

    def test_order_cost_underflow(self):
        self.reject_advice("order_cost", "1e-400")

    def test_service_z_roundtrip_and_eoq(self):
        self.pair()
        self.stock(1, cost=1)
        result = self.store.replenishment_advice(days=2, lead_time_days=1, service_z="1.00",
                                                 order_cost="1.00", holding_rate="0.50")
        self.assertEqual(result["summary"]["parameters"], dict(days=2, lead_time_days=1, coverage_days=14,
                                                               service_z=1., order_cost=1., holding_rate=.5))
        row = result["rows"][0]
        self.assertEqual((row["sigma"], row["safety_stock"], row["rop"], row["eoq"]), (3., 3, 10, 102))

    def test_transfer_z_reject_exponent_and_whitespace(self):
        self.invalid("/api/analytics/transfer-suggestions",
                     ["service_z=1e0", "service_z=1.000", "service_z=%201.20", "service_z=1_._2"], "service_z")

    def test_forecast_alpha_strict(self):
        self.invalid(previous.FORECAST, ["alpha=.50000000000000000000000000001", "alpha=0_._4"], "alpha")

    def test_reject_float_roundtrip_loss(self):
        for value in ("9007199254740993", "1e-324", "1e309", "0.12345678901234567", "1_0"):
            with self.subTest(value=value), self.assertRaisesRegex(AppError, "order_cost"):
                self.store.replenishment_advice(order_cost=value)

    def test_cost_and_rate_preserve_extra_precision(self):
        summary = self.store.replenishment_advice(order_cost="0.125", holding_rate="1e-3")["summary"]
        self.assertEqual((summary["parameters"]["order_cost"], summary["parameters"]["holding_rate"]),
                         (.125, .001))

    def mixed(self):
        self.stock(10, batch="A", received="2026-12-27")
        self.stock(2, batch="B", received="2025-01-01")
        with self.store.connect() as c:
            c.execute("UPDATE stock_items SET expiry_date='2026-12-25' WHERE batch='B'")

    def slow(self):
        return [(p["stock"], p["earliest_inbound_at"]) for p in self.store.reports(7)["slow_moving"]]

    def test_expired_unrefreshed_read_only(self):
        self.mixed()
        before = self.dump()
        with patch.object(WarehouseStore, "_today", return_value="2026-12-29"):
            self.assertEqual(self.slow(), [(10, "2026-12-27")])
        self.assertEqual(self.dump(), before)

    def test_expired_after_refresh(self):
        self.mixed()
        with patch.object(WarehouseStore, "_today", return_value="2026-12-29"):
            with self.store.connect() as c:
                self.assertEqual(self.store._refresh_expired_conn(c), 1)
            self.assertEqual(self.slow(), [(10, "2026-12-27")])

    def test_expiry_equal_today_earliest_and_single_clock(self):
        self.mixed()
        with patch.object(WarehouseStore, "_today", side_effect=["2026-12-25"]) as clock:
            report = self.store.reports(7)
            clock.assert_called_once()
        row = report["slow_moving"][0]
        self.assertEqual((row["stock"], row["earliest_inbound_at"], report["daily"][-1]["date"]),
                         (12, "2025-01-01", "2026-12-25"))

    def target(self, capacity, occupied=0, status="quarantine"):
        a = self.store.create_location({"code": "A"})["id"]
        b = self.store.create_location({"code": "B"})["id"]
        self.stock(10, a)
        self.outbound(10, location=b)
        if occupied:
            self.stock(occupied, b, batch="HELD")
        with self.store.connect() as c:
            c.execute("UPDATE locations SET capacity=? WHERE id=?", (capacity, b))
            c.execute("UPDATE stock_items SET status=? WHERE location_id=?", (status, b))
        return a, b

    def transfer(self):
        return self.store.transfer_suggestions(days=1, lead_time_days=1)

    def test_full_bin_quarantine(self):
        _, b = self.target(5, 5)
        before = self.dump()
        result = self.transfer()
        self.assertEqual((result["total"], result["rows"]), (0, []))
        self.assertEqual(result["warnings"], [dict(kind="insufficient_capacity", part_id=self.part,
                                                   location_id=b, location="B", unmet_qty=10)])
        self.assertEqual(self.dump(), before)

    def test_shared_capacity_across_parts(self):
        a, b = self.target(14, 2)
        q = self.add_part("Q")
        self.stock(7, a, part=q)
        self.outbound(7, location=b, part=q)
        result = self.transfer()
        self.assertEqual([(r["code"], r["qty"]) for r in result["rows"]], [("P", 10), ("Q", 2)])
        warning = result["warnings"][0]
        self.assertEqual((warning["part_id"], warning["unmet_qty"]), (q, 5))

    def test_expired_occupies_space(self):
        self.target(10, 6, "expired")
        result = self.transfer()
        self.assertEqual((result["rows"][0]["qty"], result["warnings"][0]["unmet_qty"]), (4, 6))

    def test_full_target_does_not_consume_source(self):
        self.target(0)
        self.outbound(7, location=self.location)
        rows = self.transfer()["rows"]
        self.assertEqual([(r["to_location"], r["qty"]) for r in rows], [("DEFAULT", 7)])

    def test_unlimited_target_keeps_surplus_and_demand_bounds(self):
        self.target(None, 99)
        result = self.transfer()
        self.assertEqual((result["rows"][0]["qty"], result["warnings"]), (10, []))

    def test_large_negative_bias_http_csv(self):
        self.outbound(4611686018427387904, "2032-03-02", self.location)
        self.outbound(10, location=self.location)
        server = self.start_http()
        data = self.request(server, previous.FORECAST + QUERY)["rows"][0]
        row = self.csv_response(server, previous.FORECAST_CSV + QUERY)[1][0]
        self.assertEqual(data["bias"], "-709403548995994859.54")
        self.assertEqual(row["bias"], "-709403548995994859.54")

    def test_csv_numeric_exception_is_field_and_format_limited(self):
        values = ["-1", "-1.25", "-2+3", "-3 ", "-4\n", "\t-5", "-3e2", "=1"]
        with patch.object(self.store, "demand_forecast", return_value={
                "rows": [{"bias": v, "code": v} for v in values]}):
            rows = list(csv.DictReader(io.StringIO(self.store.export_planning_csv("demand-forecast"))))
        self.assertEqual([r["bias"] for r in rows],
                         ["-1", "-1.25", "'-2+3", "'-3 ", "'-4\n", "'\t-5", "'-3e2", "'=1"])
        self.assertEqual([r["code"] for r in rows[:2]], ["'-1", "'-1.25"])

    def test_production_query_range_and_null_branch(self):
        with self.store.connect() as c:
            c.executemany("""INSERT INTO movements(part_id,kind,quantity,operator,version,created_at,location_id)
                VALUES(?,'outbound',99,'fixture',1,'2000-01-01',?)""", [(self.part, self.location)] * 4096)
        self.pair()
        mid = self.outbound(8, "bad-date", self.location)
        result, trace = self.traced(lambda: self.store.replenishment_advice(days=2))
        self.assertEqual(result["rows"][0]["outbound_qty"], 14)
        self.assertEqual(result["warnings"], [dict(kind="unknown_date", movement_id=mid)])
        sql, = [q for q in trace if "JOIN movement_items" in q]
        self.assertIn("2032-03-14", sql)
        self.assertIn("count_lines", sql)
        with self.store.connect() as c:
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            self.assertEqual(c.execute("SELECT count(*) FROM movements WHERE kind='outbound'").fetchone()[0], 4099)
        searches = [s for s in plan if "idx_outbound_analysis" in s]
        self.assertEqual(len(searches), 2, plan)
        self.assertTrue(any("kind=? AND <expr>>?" in s for s in searches), plan)
        self.assertTrue(any("kind=? AND <expr>=?" in s for s in searches), plan)

    def test_nrv_interleaved_atomic_price_and_stock_update(self):
        self.stock(10, cost=10)
        with self.store.connect() as c:
            self.assertEqual(c.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            c.execute("UPDATE parts SET unit_price=8")
        aging = self.store._aging_conn

        def interleave(reader, *args, **kwargs):
            self.assertTrue(reader.in_transaction)
            self.assertEqual(reader.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.store.connect() as writer:
                writer.execute("UPDATE parts SET unit_price=12")
                writer.execute("UPDATE stock_items SET quantity=20,receipt_layers='[]'")
            return aging(reader, *args, **kwargs)

        with patch.object(self.store, "_aging_conn", side_effect=interleave) as hook:
            old = self.store.inventory_provision(model="nrv")["details"][0]
            hook.assert_called_once()
        new = self.store.inventory_provision(model="nrv")["details"][0]
        self.assertEqual((old["reference_price"], old["quantity"], old["provision_amount"]), (8, 10, 20))
        self.assertEqual((new["reference_price"], new["quantity"], new["provision_amount"]), (12, 20, 0))

    def test_provision_single_transaction_covers_price_and_layers(self):
        self.stock(4)
        report, trace = self.traced(lambda: self.store.inventory_provision(part_id=self.part, as_of="2030-01-01"))
        self.assertEqual(trace[:2], ["PRAGMA query_only=ON", "BEGIN"])
        self.assertEqual((trace.count("BEGIN"), trace.count("COMMIT"), trace[-1]), (1, 1, "COMMIT"))
        self.assertEqual((report["as_of"], report["details"][0]["reference_price_as_of"]),
                         ("2030-01-01", "2032-03-15"))


class RouteTests(Fixture):
    def test_risk_csv_matches_json(self):
        self.pair()
        self.stock(48)
        server = self.start_http()
        fields, rows = self.csv_response(server, RISK_CSV + QUERY)
        self.assertEqual(fields, ["product_id", "code", "name", "unit", "stock", "level", "forecast_daily",
                                  "safety_stock_units", "reorder_point_units", "target_units", "suggested_order_units",
                                  "days_covered", "status", "reason"])
        data = self.request(server, RISK + QUERY)["rows"][0]
        self.assertEqual(rows, [{key: "" if v is None else str(v) for key, v in data.items()}])

    def test_score_csv_columns_and_filtered_rows(self):
        self.stock(5)
        self.supplier("华东,一厂")
        self.supplier("华南", self.add_part("Q"))
        server = self.start_http()
        fields, rows = self.csv_response(server, SCORE_CSV + "?top_n=1")
        self.assertEqual(fields, ["supplier", "sku_count", "stock_sku_count", "stock_qty", "stock_value_cents",
                                  "missing_cost_sku_count", "outbound_qty", "outbound_sku_count",
                                  "no_outbound_sku_count", "stockout_sku_count", "last_inbound_date",
                                  "sku_share_pct", "value_share_pct"])
        data = self.request(server, SCORE + "?top_n=1")["rows"][0]
        self.assertEqual(rows, [{key: "" if v is None else str(v) for key, v in data.items()}])

    def test_csv_user_text_injection_and_nulls(self):
        self.outbound(1, location=self.location)
        with self.store.connect() as c:
            c.execute("UPDATE parts SET code='-123',unit='  +件',name='@轴承',supplier='=1+1'")
        server = self.start_http()
        row = self.csv_response(server, RISK_CSV)[1][0]
        self.assertEqual((row["code"], row["unit"], row["name"], row["forecast_daily"], row["status"]),
                         ("'-123", "'  +件", "'@轴承", "", "insufficient_history"))
        self.assertEqual(self.csv_response(server, SCORE_CSV)[1][0]["supplier"], "'=1+1")

    def test_empty_csv_header_only(self):
        server = self.start_http()
        for path, count in ((RISK_CSV, 14), (SCORE_CSV + "?min_sku=2", 13)):
            fields, rows = self.csv_response(server, path)
            self.assertEqual((len(fields), rows), (count, []))

    def test_huge_stock_and_coverage_http(self):
        self.huge()
        self.pair()
        server = self.start_http()
        report = self.request(server, RISK + QUERY)
        row = report["rows"][0]
        self.assertEqual((row["stock"], row["days_covered"]), ("9223372036854775808", "1537228672809129301"))
        self.assertEqual(report["summary"]["warnings"][0]["kind"], "aggregate_out_of_int64")
        self.assertEqual(self.csv_response(server, RISK_CSV + QUERY)[1][0]["stock"], "9223372036854775808")

    def test_huge_value_and_quantity_http(self):
        self.huge()
        server = self.start_http()
        data = self.request(server, SCORE)
        row = self.csv_response(server, SCORE_CSV)[1][0]
        self.assertEqual(data["summary"]["total_stock_value_cents"], "1844674407370955161600")
        self.assertEqual((row["stock_qty"], row["stock_value_cents"]), ("9223372036854775808", "1844674407370955161600"))

    def test_public_get_and_locked_write(self):
        self.pair()
        server = self.start_http(locked=True)
        for path in (RISK, SCORE):
            self.assertEqual(len(self.request(server, path)["rows"]), 1)
        for path in (RISK_CSV, SCORE_CSV):
            self.assertEqual(len(self.csv_response(server, path)[1]), 1)
        self.assertIn("管理员", self.request(server, "/api/parts", 401, "POST", {})["error"])

    def test_mutation_routes_absent(self):
        server = self.start_http(locked=True)
        for route in (RISK, RISK_CSV, SCORE, SCORE_CSV):
            for method in ("POST", "PUT", "DELETE"):
                self.assertIn("不存在", self.request(server, route, 404, method, {})["error"])

    def test_http_no_stock_audit_or_movement_changes(self):
        self.pair()
        self.stock(5)
        with self.store.connect() as c:
            c.execute("UPDATE stock_items SET expiry_date='2020-01-01'")
        server = self.start_http()

        def snapshot():
            with self.store.connect() as c:
                return tuple(c.execute("SELECT (SELECT count(*) FROM stock_items),"
                                       "(SELECT count(*) FROM movements),(SELECT count(*) FROM audit_logs)").fetchone())

        before = snapshot(), self.dump()
        self.request(server, RISK + QUERY)
        self.csv_response(server, RISK_CSV + QUERY)
        self.request(server, SCORE)
        self.csv_response(server, SCORE_CSV)
        self.assertEqual((snapshot(), self.dump()), before)

    def test_query_only_single_clock_each(self):
        self.pair()
        for action in (self.risk, self.score):
            with patch.object(WarehouseStore, "_today", side_effect=["2032-03-15"]) as clock:
                result, sql = self.traced(action)
                clock.assert_called_once()
            self.assertEqual(result["summary"]["as_of"], "2032-03-15")
            self.assertEqual(sql[:2], ["PRAGMA query_only=ON", "BEGIN"])
            self.assertEqual((sql.count("BEGIN"), sql[-1]), (1, "COMMIT"))

    def test_real_panel_events(self):
        self.pair()
        self.stock(48)
        self.outbound(8, location=self.location, part=self.add_part("Q"))
        samples = {"stockout": self.risk(), "scorecard": self.score(days=14)}
        run = subprocess.run(["node", str(Path(__file__).with_name("v514_preview.cjs"))],
                             input=json.dumps(samples), capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["v5.14 stockout OK", "v5.14 scorecard OK",
                                                    "v5.14 reload and downloads OK"])
