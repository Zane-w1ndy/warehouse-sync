"""v5.13 两个只读报表。复用临时库、固定业务日与真实 HTTP 处理器。"""
from contextlib import closing
from decimal import Decimal
import csv
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from server import WarehouseStore
if __package__:
    from . import test_v511, test_v512 as previous
    from .http_fixture import http_connection
else:
    import test_v511, test_v512 as previous
    from http_fixture import http_connection


FORECAST = "/api/analytics/demand-forecast"
CYCLE = "/api/analytics/cycle-count-plan"
FORECAST_CSV = "/api/export/demand-forecast.csv"
CYCLE_CSV = "/api/export/cycle-count-plan.csv"


class V513Tests(unittest.TestCase):
    setUp = previous.V512Tests.setUp
    stock = previous.V512Tests.stock
    outbound = previous.V512Tests.outbound
    dump = previous.V512Tests.dump
    traced = previous.V512Tests.traced
    start_http = previous.V512Tests.start_http
    request = previous.V512Tests.request
    count = test_v511.V511Tests.count

    def add_part(self, code):
        return self.store.create_part({"code": code, "name": "零件" + code})["id"]

    def pair(self, part=None, first=4, second=10):
        self.outbound(first, "2032-03-14", self.location, part)
        self.outbound(second, "2032-03-15", self.location, part)

    def forecast(self, **options):
        params = dict(days=14, alpha="0.50", horizon=3, min_history=2)
        return self.store.demand_forecast(**{**params, **options})

    def plan(self, **options):
        return self.store.cycle_count_plan(**options)

    def sheet(self, stamp, part=None, location=None, status="posted", reversed_at="", movement=None):
        with self.store.connect() as conn:
            serial = conn.execute("SELECT COUNT(*) FROM count_sheets").fetchone()[0]
            cursor = conn.execute("""INSERT INTO count_sheets
                (ref_no,status,snapshot_version,snapshot_at,posted_at,reversed_at,operator)
                VALUES(?,?,1,'2031-12-01',?,?,'fixture')""", (f"COUNT-{serial}", status, stamp, reversed_at))
            conn.execute("""INSERT INTO count_lines(sheet_id,part_id,location_id,counted_quantity,movement_id)
                VALUES(?,?,?,0,?)""", (cursor.lastrowid, part or self.part, location or self.location, movement))

    def abc_parts(self):
        ids = [self.part] + [self.add_part(code) for code in ("Q", "R", "S", "T")]
        for pid, cost in zip(ids, (80, 15, 4, 1, 0)):
            self.stock(1, part=pid, cost=cost)
        return ids

    def csv_response(self, server, path):
        with closing(http_connection(server)) as client:
            client.request("GET", path)
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, 200, body)
            self.assertEqual(response.getheader("Content-Type"), "text/csv; charset=utf-8")
            name = path.split("?")[0].rsplit("/", 1)[1]
            self.assertEqual(response.getheader("Content-Disposition"), f'attachment; filename="{name}"')
            self.assertFalse(body.startswith(bytes([239, 187, 191])))
            reader = csv.DictReader(io.StringIO(body.decode("utf-8")))
            return reader.fieldnames, list(reader)

    def reject(self, path, queries, reason):
        server = self.start_http()
        for query in queries:
            with self.subTest(query=query):
                error = self.request(server, path + "?" + query, 400)
                self.assertIn(reason, error["error"])

    def test_forecast_default_window_and_params(self):
        result = self.store.demand_forecast()["summary"]
        self.assertEqual((result["as_of"], result["window_start"], result["window_end"]),
                         ("2032-03-15", "2031-12-17", "2032-03-15"))
        self.assertEqual(result["params"], {"days": 90, "horizon": 14, "alpha": .3, "min_history": 7, "location_id": None})

    def test_forecast_no_outbound_exclusion(self):
        self.stock(3)
        result = self.forecast()
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["excluded"], [{"product_id": self.part, "code": "P", "reason": "NO_OUTBOUND"}])
        self.assertEqual(result["summary"]["excluded_count"], 1)

    def test_forecast_inactive_parts_absent(self):
        self.pair()
        with self.store.connect() as conn:
            conn.execute("UPDATE parts SET active=0 WHERE id=?", (self.part,))
        result = self.forecast()
        self.assertEqual((result["rows"], result["excluded"], result["summary"]["product_count"]), ([], [], 0))

    def test_forecast_outbound_kind_only(self):
        with self.store.connect() as conn:
            for kind in ("inbound", "transfer", "loss", "adjustment", "reversal", "loan", "return"):
                conn.execute("""INSERT INTO movements(part_id,kind,quantity,operator,version,created_at)
                    VALUES(?,?,99,'fixture',1,'2032-03-14')""", (self.part, kind))
        self.outbound(7)
        row = self.forecast()["rows"][0]
        self.assertEqual((row["total_outbound"], row["nonzero_days"]), (7, 1))

    def test_forecast_invalidated_sheet_movement_excluded(self):
        self.sheet("2032-03-15", status="void", movement=self.outbound(90))
        self.sheet("2032-03-15", reversed_at="2032-03-15", movement=self.outbound(80))
        self.outbound(2)
        self.assertEqual(self.forecast()["rows"][0]["total_outbound"], 2)

    def test_forecast_utc_window_edges(self):
        self.outbound(100, "2032-03-01T15:59:59Z", self.location)
        self.outbound(6, "2032-03-01T16:00:00Z", self.location)
        self.outbound(3, "2032-03-15T15:59:59Z", self.location)
        row = self.forecast()["rows"][0]
        self.assertEqual((row["total_outbound"], row["last_outbound_date"], row["nonzero_days"]), (9, "2032-03-15", 2))

    def test_forecast_future_is_not_clamped(self):
        mid = self.outbound(70, "2032-03-15T16:00:00Z", self.location)
        result = self.forecast()
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["summary"]["warnings"], [{"kind": "future_date", "movement_id": mid}])

    def test_forecast_unknown_timestamp_warns(self):
        mid = self.outbound(11, "bad-date", self.location)
        self.assertEqual(self.forecast()["summary"]["warnings"], [{"kind": "unknown_date", "movement_id": mid}])

    def test_forecast_same_day_is_one_observation(self):
        self.outbound(4)
        self.outbound(8)
        row = self.forecast()["rows"][0]
        self.assertEqual((row["history_days"], row["total_outbound"], row["avg_daily"], row["nonzero_days"]),
                         (14, 12, .86, 1))
        self.assertEqual((row["status"], row["reason"]), ("insufficient_history", "INSUFFICIENT_HISTORY"))

    def test_forecast_insufficient_null_metrics(self):
        self.pair()
        row = self.forecast(min_history=3)["rows"][0]
        self.assertEqual([row[k] for k in ("level", "forecast_daily", "forecast_total", "mae", "rmse", "mape_pct", "bias")],
                         [None, None, None, None, None, None, None])

    def test_ses_daily_and_horizon(self):
        self.pair()
        row = self.forecast()["rows"][0]
        self.assertEqual((row["level"], row["forecast_daily"], row["forecast_total"], row["status"], row["reason"]),
                         (6, 6, 18, "ok", None))

    def test_ses_one_step_mae_rmse_bias(self):
        # 12 个零后接 4、10。13 个一步误差中只有 4、8 非零。
        self.pair()
        row = self.forecast()["rows"][0]
        self.assertEqual((row["mae"], row["rmse"], row["bias"]), (.92, 2.48, .92))

    def test_ses_mape_skips_zero_days(self):
        self.pair()
        self.assertEqual(self.forecast()["rows"][0]["mape_pct"], 90)

    def test_ses_initial_level_and_negative_bias(self):
        self.outbound(8, "2032-03-02")
        self.outbound(4, "2032-03-03")
        row = self.forecast()["rows"][0]
        self.assertEqual((row["bias"], row["mae"], row["mape_pct"], row["last_outbound_date"]),
                         (-1.23, 1.23, 100, "2032-03-03"))

    def test_ses_no_positive_backtest_denominator(self):
        result = self.store._ses_backtest([8, 0, 0], Decimal("0.5"), 3)
        self.assertIsNone(result["mape_pct"])
        self.assertEqual(result["bias"], -6)

    def test_ses_rounds_total_from_raw_level_half_up(self):
        self.outbound(1, "2032-03-13")
        self.pair(first=1, second=1)
        row = self.forecast()["rows"][0]
        self.assertEqual((row["forecast_daily"], row["forecast_total"]), (.88, 2.63))

    def test_ses_constant_demand_zero_error(self):
        for day in range(2, 16):
            self.outbound(8, f"2032-03-{day:02}")
        row = self.forecast(alpha=".95", horizon=90)["rows"][0]
        self.assertEqual((row["forecast_total"], row["mae"], row["rmse"], row["bias"], row["mape_pct"]), (720, 0, 0, 0, 0))

    def test_forecast_global_slices_do_not_duplicate(self):
        other = self.store.create_location({"code": "B"})["id"]
        self.outbound(11, slices=[(other, 3), (self.location, 8)])
        self.assertEqual(self.forecast()["rows"][0]["total_outbound"], 11)

    def test_forecast_location_slices_override_parent(self):
        other = self.store.create_location({"code": "B"})["id"]
        self.outbound(11, location=other, slices=[(other, 3), (self.location, 8)])
        self.outbound(2, "2032-03-14", self.location)
        row = self.forecast(location_id=str(self.location))["rows"][0]
        self.assertEqual((row["total_outbound"], row["forecast_daily"]), (10, 4.5))

    def test_forecast_missing_location_not_assigned(self):
        mid = self.outbound(5)
        result = self.forecast(location_id=self.location)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["summary"]["warnings"], [{"kind": "missing_location", "movement_id": mid}])

    def test_forecast_rank_total_then_code_null_last(self):
        self.pair()
        self.pair(self.add_part("Z"), 8, 20)
        self.pair(self.add_part("A"))
        self.outbound(200, part=self.add_part("0"))
        self.assertEqual([row["code"] for row in self.forecast()["rows"]], ["Z", "A", "P", "0"])

    def test_forecast_summary_adds_rounded_rows(self):
        self.pair(first=1, second=1)
        self.pair(self.add_part("A"), 1, 1)
        self.outbound(3, part=self.add_part("B"))
        self.add_part("C")
        summary = self.forecast(alpha=".05", horizon=14)["summary"]
        self.assertEqual([summary[k] for k in ("product_count", "ok_count", "insufficient_count", "excluded_count",
                                               "total_forecast_units")], [3, 2, 1, 1, 2.74])

    def test_forecast_single_business_day(self):
        self.pair()
        with patch.object(WarehouseStore, "_today", side_effect=["2032-03-15"]) as clock:
            self.assertEqual(self.forecast()["summary"]["total_forecast_units"], 18)
            clock.assert_called_once_with()

    def test_forecast_int64_json_csv_precision(self):
        server = self.start_http()
        for day in ("2032-03-14", "2032-03-15"):
            self.outbound(2**62, day, self.location)
            self.outbound(2**62, day, self.location)
        query = "?days=14&alpha=0.50&min_history=2&horizon=3"
        row = self.request(server, FORECAST + query)["rows"][0]
        self.assertEqual((row["total_outbound"], row["forecast_daily"], row["forecast_total"]),
                         ("18446744073709551616", "6917529027641081856.00", "20752587082923245568.00"))
        cells = self.csv_response(server, FORECAST_CSV + query)[1][0]
        self.assertEqual((cells["total_outbound"], cells["forecast_total"]), ("18446744073709551616", "20752587082923245568.00"))

    def test_forecast_reject_days(self):
        self.reject(FORECAST, ["days=13", "days=366", "days=14.0", "days="], "days")

    def test_forecast_reject_horizon(self):
        self.reject(FORECAST, ["horizon=0", "horizon=91", "horizon=nan"], "horizon")

    def test_forecast_reject_alpha(self):
        self.reject(FORECAST_CSV, ["alpha=0.04", "alpha=0.96", "alpha=0.123", "alpha=NaN", "alpha=1e-1"], "alpha")

    def test_forecast_reject_min_history(self):
        self.reject(FORECAST, ["min_history=1", "min_history=61", "min_history=-2"], "min_history")

    def test_forecast_reject_unknown_and_repeated(self):
        self.reject(FORECAST, ["as_of=2032-03-15", "other=", "days=20&days=20"], "参数")

    def test_forecast_reject_location(self):
        self.reject(FORECAST_CSV, ["location_id=", "location_id=0", "location_id=no", "location_id=999999"], "location_id")

    def test_forecast_max_history_and_min_horizon(self):
        self.pair()
        row = self.forecast(days=365, min_history=60, horizon=1)["rows"][0]
        self.assertEqual((row["history_days"], row["status"]), (365, "insufficient_history"))

    def test_cycle_default_params_and_business_day(self):
        with patch.object(WarehouseStore, "_today", side_effect=["2032-03-15"]) as clock:
            summary = self.plan()["summary"]
            clock.assert_called_once_with()
        self.assertEqual(summary["params"], {"as_of": "2032-03-15", "a_days": 7, "b_days": 14, "c_days": 30,
            "lookback_days": 180, "horizon_days": 30, "include_never_counted": True, "location_id": None})

    def test_cycle_explicit_date_controls_expiry(self):
        self.stock(8)
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET expiry_date='2032-02-29'")
        with patch.object(WarehouseStore, "_today", side_effect=AssertionError("不得再次取业务日")):
            self.assertEqual(self.plan(as_of="2032-02-29")["rows"][0]["stock"], 8)
            self.assertEqual(self.plan(as_of="2032-03-01")["rows"][0]["stock"], 0)

    def test_cycle_exact_80_and_95_follow_existing_abc(self):
        self.abc_parts()
        self.assertEqual([(r["code"], r["abc_class"]) for r in self.plan()["rows"]],
                         [("P", "A"), ("Q", "A"), ("R", "B"), ("S", "C"), ("T", "C")])

    def test_cycle_zero_amount_is_c_even_with_stock(self):
        self.stock(100, cost=0)
        row = self.plan()["rows"][0]
        self.assertEqual((row["stock"], row["amount_cents"], row["abc_class"], row["priority_score"]), (100, 0, "C", 1))

    def test_cycle_class_counts_and_integer_cents(self):
        self.abc_parts()
        self.assertEqual(self.plan()["summary"]["class_counts"], {
            "A": {"count": 2, "amount_cents": 9500}, "B": {"count": 1, "amount_cents": 400},
            "C": {"count": 2, "amount_cents": 100}})

    def test_cycle_line_amount_rounds_half_up(self):
        self.stock(3, cost=1.005)
        self.assertEqual(self.plan()["rows"][0]["amount_cents"], 302)

    def test_cycle_never_counted_due_now(self):
        plan = self.plan()
        row = plan["rows"][0]
        self.assertEqual((row["last_count_date"], row["next_due_date"], row["status"], row["overdue_days"], row["in_window"]),
                         (None, "2032-03-15", "never_counted", 0, True))
        self.assertEqual((plan["summary"]["overdue_count"], plan["summary"]["never_counted_count"]), (0, 1))

    def test_cycle_hide_never_preserves_full_classification(self):
        ids = self.abc_parts()
        self.sheet("2032-03-14", ids[2])
        plan = self.plan(include_never_counted=False)
        self.assertEqual([(r["code"], r["abc_class"], r["interval_days"]) for r in plan["rows"]], [("R", "B", 14)])
        self.assertEqual((plan["summary"]["total_products"], plan["summary"]["never_counted_count"]), (1, 0))

    def test_cycle_active_only(self):
        self.add_part("Q")
        with self.store.connect() as conn:
            conn.execute("UPDATE parts SET active=0 WHERE id=?", (self.part,))
        self.assertEqual([r["code"] for r in self.plan()["rows"]], ["Q"])

    def test_cycle_empty_no_summary_residue(self):
        plan = self.plan(include_never_counted="0")
        self.assertEqual((plan["rows"], plan["schedule"]), ([], []))
        summary = plan["summary"]
        self.assertEqual([summary[k] for k in ("total_products", "overdue_count", "in_window_count", "never_counted_count")],
                         [0, 0, 0, 0])
        self.assertEqual(summary["status_counts"], {"overdue": 0, "due_today": 0, "due_soon": 0, "scheduled": 0, "never_counted": 0})

    def test_cycle_latest_business_day_ignores_future(self):
        self.sheet("2032-03-12T16:00:00Z")
        self.sheet("2032-03-01")
        self.sheet("2032-03-15T16:00:00Z")
        self.assertEqual(self.plan()["rows"][0]["last_count_date"], "2032-03-13")

    def test_cycle_real_post_and_reversal(self):
        posted = self.count(4, 5)
        self.assertEqual(self.plan()["rows"][0]["last_count_date"], "2032-03-15")
        self.store.reverse_count_sheet(posted["id"])
        self.assertEqual(self.plan()["rows"][0]["status"], "never_counted")

    def test_cycle_posted_with_reversed_at_ignored(self):
        self.sheet("2032-03-08")
        self.sheet("2032-03-14", reversed_at="2032-03-15")
        self.assertEqual(self.plan()["rows"][0]["last_count_date"], "2032-03-08")

    def test_cycle_draft_void_and_invalidated_ignored(self):
        for status in ("draft", "void", "needs_recount", "reversed"):
            self.sheet("2032-03-12", status=status)
        self.assertIsNone(self.plan()["rows"][0]["last_count_date"])

    def test_cycle_missing_or_invalid_posted_at_ignored(self):
        self.sheet("")
        self.sheet("2032-02-30")
        self.assertEqual(self.plan()["rows"][0]["status"], "never_counted")

    def test_cycle_lookback_first_day_included(self):
        self.sheet("2032-02-15")
        self.assertEqual(self.plan(lookback_days=30)["rows"][0]["last_count_date"], "2032-02-15")

    def test_cycle_lookback_day_before_excluded(self):
        self.sheet("2032-02-14")
        self.assertEqual(self.plan(lookback_days=30)["rows"][0]["status"], "never_counted")

    def test_cycle_abc_intervals_and_due_dates(self):
        ids = self.abc_parts()
        for pid in (ids[0], ids[2], ids[3]):
            self.sheet("2032-03-15", pid)
        items = self.plan(include_never_counted="false")["rows"]
        self.assertEqual([(r["interval_days"], r["next_due_date"]) for r in items],
                         [(7, "2032-03-22"), (14, "2032-03-29"), (30, "2032-04-14")])

    def test_cycle_leap_day_due_today(self):
        self.stock(1)
        self.sheet("2032-02-22")
        row = self.plan(as_of="2032-02-29")["rows"][0]
        self.assertEqual((row["next_due_date"], row["status"], row["overdue_days"]), ("2032-02-29", "due_today", 0))

    def test_cycle_cross_year_custom_intervals(self):
        self.sheet("2031-12-30")
        row = self.plan(as_of="2031-12-31", a_days=1, b_days=2, c_days=3)["rows"][0]
        self.assertEqual((row["next_due_date"], row["status"]), ("2032-01-02", "due_soon"))

    def test_cycle_due_soon_seven_days(self):
        self.stock(1)
        self.sheet("2032-03-15")
        self.assertEqual(self.plan()["rows"][0]["status"], "due_soon")

    def test_cycle_scheduled_eight_days(self):
        self.stock(1)
        self.sheet("2032-03-15")
        self.assertEqual(self.plan(a_days=8)["rows"][0]["status"], "scheduled")

    def test_cycle_window_last_and_first_outside(self):
        self.sheet("2032-03-14")
        self.sheet("2032-03-15", self.add_part("Q"))
        plan = self.plan(horizon_days=7, a_days=7, b_days=7, c_days=7)
        self.assertEqual([(r["next_due_date"], r["in_window"]) for r in plan["rows"]],
                         [("2032-03-21", True), ("2032-03-22", False)])
        self.assertEqual(plan["summary"]["in_window_count"], 1)
        self.assertEqual([day["date"] for day in plan["schedule"]], ["2032-03-21"])

    def test_cycle_priority_and_class_overdue(self):
        ids = self.abc_parts()
        self.sheet("2032-03-06", ids[0])
        self.sheet("2032-02-25", ids[2])
        self.sheet("2032-02-01", ids[3])
        plan = self.plan()
        self.assertEqual([(r["code"], r["priority_score"], r["overdue_days"]) for r in plan["rows"]],
                         [("S", 14, 13), ("R", 12, 5), ("P", 9, 2), ("Q", 3, 0), ("T", 1, 0)])
        self.assertEqual(plan["summary"]["by_class_overdue"], {"A": 1, "B": 1, "C": 1})
        self.assertEqual(plan["summary"]["overdue_count"], 3)

    def test_cycle_priority_cap_and_ties(self):
        self.sheet("2031-01-01")
        self.sheet("2031-01-01", self.add_part("A"))
        self.sheet("2030-12-31", self.add_part("Z"))
        rows = self.plan(lookback_days=730)["rows"]
        self.assertEqual([(r["code"], r["priority_score"]) for r in rows], [("Z", 366), ("A", 366), ("P", 366)])

    def test_cycle_schedule_aggregates_classes_and_overdue(self):
        ids = self.abc_parts()
        self.sheet("2032-03-01", ids[0])
        self.sheet("2032-03-15", ids[1])
        self.sheet("2032-03-08", ids[2])
        self.assertEqual(self.plan()["schedule"], [
            {"date": "2032-03-08", "count": 1, "class_counts": {"A": 1, "B": 0, "C": 0}},
            {"date": "2032-03-15", "count": 2, "class_counts": {"A": 0, "B": 0, "C": 2}},
            {"date": "2032-03-22", "count": 2, "class_counts": {"A": 1, "B": 1, "C": 0}}])

    def test_cycle_location_scopes_stock_and_count_lines(self):
        other = self.store.create_location({"code": "B"})["id"]
        self.stock(8)
        self.stock(4, other)
        self.stock(5, other, self.add_part("Q"))
        self.sheet("2032-03-15", location=other)
        self.sheet("2032-03-02")
        rows = self.plan(location_id=self.location)["rows"]
        self.assertEqual([(r["code"], r["stock"], r["amount_cents"], r["last_count_date"]) for r in rows],
                         [("P", 8, 1600, "2032-03-02")])

    def test_cycle_location_zero_stock_counted_retained(self):
        self.sheet("2032-03-11")
        self.assertEqual(self.plan(location_id=self.location)["rows"][0]["last_count_date"], "2032-03-11")

    def test_cycle_empty_location(self):
        other = self.store.create_location({"code": "EMPTY"})["id"]
        self.stock(1)
        self.assertEqual(self.plan(location_id=other)["rows"], [])

    def test_cycle_reject_calendar_and_noncanonical_dates(self):
        self.reject(CYCLE, ["as_of=2026-02-30", "as_of=20260201", "as_of=2026-2-1", "as_of=", "as_of=2026-03-01T00:00"], "as_of")

    def test_cycle_reject_interval_order(self):
        self.reject(CYCLE_CSV, ["b_days=6", "b_days=31&c_days=30"], "a_days")

    def test_cycle_reject_out_of_range_intervals(self):
        self.reject(CYCLE, ["a_days=91", "b_days=181", "c_days=366", "a_days=0", "c_days=3.5"], "days")

    def test_cycle_reject_lookback(self):
        self.reject(CYCLE_CSV, ["lookback_days=29", "lookback_days=731"], "lookback_days")

    def test_cycle_reject_horizon(self):
        self.reject(CYCLE, ["horizon_days=6", "horizon_days=181"], "horizon_days")

    def test_cycle_reject_bool(self):
        self.reject(CYCLE, ["include_never_counted=2", "include_never_counted=yes", "include_never_counted="],
                    "include_never_counted")

    def test_cycle_reject_unknown_or_duplicate(self):
        self.reject(CYCLE_CSV, ["horizon=3", "a_days=8&a_days=9"], "参数")

    def test_cycle_reject_invalid_location(self):
        self.reject(CYCLE, ["location_id=0", "location_id=x", "location_id=987654"], "location_id")

    def test_cycle_upper_limits(self):
        self.sheet("2032-03-15")
        row = self.plan(a_days=90, b_days=180, c_days=365, lookback_days=730, horizon_days=180)["rows"][0]
        self.assertEqual((row["next_due_date"], row["in_window"]), ("2033-03-15", False))

    def test_forecast_csv_matches_json_columns_and_unicode(self):
        self.pair()
        server = self.start_http()
        query = "?days=14&alpha=0.50&min_history=2&horizon=3"
        row = self.request(server, FORECAST + query)["rows"][0]
        columns, data = self.csv_response(server, FORECAST_CSV + query)
        self.assertEqual(columns, ["product_id", "code", "name", "unit", "history_days", "nonzero_days", "total_outbound",
            "avg_daily", "last_outbound_date", "level", "forecast_daily", "forecast_total", "mae", "rmse", "mape_pct",
            "bias", "status", "reason"])
        self.assertEqual(data[0], {k: str(v) if v is not None else "" for k, v in row.items()})
        self.assertEqual((data[0]["name"], data[0]["unit"], data[0]["mae"]), ("轴承", "个", "0.92"))

    def test_cycle_csv_matches_json_with_null_and_boolean(self):
        server = self.start_http()
        row = self.request(server, CYCLE)["rows"][0]
        columns, data = self.csv_response(server, CYCLE_CSV)
        self.assertEqual(columns, ["product_id", "code", "name", "abc_class", "stock", "amount_cents", "interval_days",
            "last_count_date", "next_due_date", "overdue_days", "status", "in_window", "priority_score"])
        self.assertEqual(data[0], {k: str(v) if v is not None else "" for k, v in row.items()})
        self.assertEqual((data[0]["last_count_date"], data[0]["in_window"]), ("", "True"))

    def test_forecast_csv_formula_and_incomplete_row(self):
        server = self.start_http()
        self.outbound(6)
        with self.store.connect() as conn:
            conn.execute("UPDATE parts SET code='=1+2',name='  @名称',unit='＋件'")
        row = self.csv_response(server, FORECAST_CSV)[1][0]
        self.assertEqual((row["code"], row["name"], row["unit"], row["forecast_daily"]), ("'=1+2", "'  @名称", "'＋件", ""))

    def test_cycle_csv_formula_and_quoted_newline(self):
        server = self.start_http()
        with self.store.connect() as conn:
            conn.execute("UPDATE parts SET code=?,name=?", ("\t-7", "+件,号\n行"))
        row = self.csv_response(server, CYCLE_CSV)[1][0]
        self.assertEqual((row["code"], row["name"]), ("'\t-7", "'+件,号\n行"))

    def test_empty_csv_has_headers_only(self):
        server = self.start_http()
        fields, rows = self.csv_response(server, FORECAST_CSV)
        self.assertEqual((len(fields), rows), (18, []))
        fields, rows = self.csv_response(server, CYCLE_CSV + "?include_never_counted=false")
        self.assertEqual((len(fields), rows), (13, []))

    def test_cycle_huge_stock_json_and_csv(self):
        server = self.start_http()
        self.stock(1)
        self.stock(1, batch="C")
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET quantity=?", (2**62,))
        plan = self.request(server, CYCLE)
        row = plan["rows"][0]
        self.assertEqual((row["stock"], row["amount_cents"]), ("9223372036854775808", "1844674407370955161600"))
        self.assertEqual(plan["summary"]["warnings"][0]["kind"], "aggregate_out_of_int64")
        self.assertEqual(self.csv_response(server, CYCLE_CSV)[1][0]["amount_cents"], "1844674407370955161600")

    def test_locked_public_read_and_denied_writes(self):
        server = self.start_http(locked=True)
        self.pair()
        for route in (FORECAST, CYCLE):
            self.assertEqual(self.request(server, route)["rows"][0]["code"], "P")
        for route in (FORECAST_CSV, CYCLE_CSV):
            self.assertEqual(self.csv_response(server, route)[1][0]["code"], "P")
        for method, route in (("POST", "/api/parts"), ("POST", "/api/counts"), ("PUT", f"/api/parts/{self.part}"),
                              ("DELETE", f"/api/parts/{self.part}")):
            self.assertIn("管理员", self.request(server, route, 401, method, {})["error"])

    def test_planning_urls_accept_no_mutations(self):
        server = self.start_http(locked=True)
        before = self.dump()
        for route in (FORECAST, CYCLE, FORECAST_CSV, CYCLE_CSV):
            for method in ("POST", "PUT", "DELETE"):
                self.assertIn("不存在", self.request(server, route, 404, method, {})["error"])
        self.assertEqual(self.dump(), before)

    def test_all_reports_no_movements_audit_or_other_writes(self):
        server = self.start_http()
        self.pair()
        self.sheet("2032-03-09")
        def counts():
            with self.store.connect() as conn:
                return tuple(conn.execute("SELECT (SELECT COUNT(*) FROM movements), (SELECT COUNT(*) FROM audit_logs)").fetchone())
        original = self.dump()
        baseline = counts()
        self.request(server, FORECAST + "?min_history=2")
        self.request(server, CYCLE)
        self.csv_response(server, FORECAST_CSV + "?min_history=2")
        self.csv_response(server, CYCLE_CSV)
        self.assertEqual(counts(), baseline)
        self.assertEqual(self.dump(), original)

    def test_planning_single_read_transaction_batch_queries(self):
        for letter in "ABCDE":
            self.pair(self.add_part(letter))
        for action, expected in ((self.forecast, 2), (self.plan, 4)):
            report, trace = self.traced(action)
            self.assertEqual(len(report["rows"]), 5 if action == self.forecast else 6)
            self.assertEqual(trace[:2], ["PRAGMA query_only=ON", "BEGIN"])
            self.assertEqual(trace[-1], "COMMIT")
            self.assertEqual(sum(sql.strip().startswith("SELECT") for sql in trace), expected)

    def test_panels_real_events_and_downloads(self):
        self.pair()
        self.outbound(9, part=self.add_part("Q"))
        self.stock(1)
        self.sheet("2032-03-01")
        samples = {"forecast": self.forecast(), "cyclePlan": self.plan()}
        run = subprocess.run(["node", str(Path(__file__).with_name("v513_preview.cjs"))], input=json.dumps(samples),
                             capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("v5.13 forecast OK", run.stdout)
        self.assertIn("v5.13 cyclePlan OK", run.stdout)
        self.assertIn("v5.13 downloads OK", run.stdout)
