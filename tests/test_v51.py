import json
import shutil
import sqlite3
import threading
import unittest
from datetime import date, timedelta
if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection
from pathlib import Path
from tempfile import TemporaryDirectory

from server import (
    AppError,
    CODE128_PATTERNS,
    NotFoundError,
    WarehouseStore,
    build_server,
    code128_pattern,
    code128_svg,
    render_label_card,
)


try:
    from v4_fixture import make_v4_database
except ImportError:
    from tests.v4_fixture import make_v4_database


PROJECT_TEMP = Path(__file__).resolve().parents[1] / ".test-tmp"
PROJECT_TEMP.mkdir(exist_ok=True)


class V51StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.store = WarehouseStore(Path(self.temp.name) / "v51.db", seed=False)

    def tearDown(self):
        self.temp.cleanup()

    def make_part(self, code="P-1", **extra):
        payload = {"code": code, "name": f"测试件{code}", "stock": 10, "min_stock": 5, "unit_price": 2}
        payload.update(extra)
        return self.store.create_part(payload)

    # ---- a. 库位树与迁移 ----
    def test_location_tree_paths_subtree_filters_and_cycle_guard(self):
        shelf = self.store.create_location({"code": "A-01", "name": "货架A"})
        self.assertEqual(shelf["parent_id"], 1)  # 未指定父库位时挂到根库位 DEFAULT
        self.assertEqual(shelf["path"], "DEFAULT / A-01")
        layer = self.store.create_location({"code": "A-01-L2", "name": "第2层", "parent_id": shelf["id"]})
        slot = self.store.create_location({"code": "A-01-L2-03", "name": "3号位", "parent_id": layer["id"]})
        other = self.store.create_location({"code": "B-01", "name": "货架B"})
        tree = self.store.location_tree()
        root = next(node for node in tree["tree"] if node["code"] == "DEFAULT")
        shelf_node = next(node for node in root["children"] if node["code"] == "A-01")
        layer_node = next(node for node in shelf_node["children"] if node["code"] == "A-01-L2")
        self.assertEqual([child["code"] for child in layer_node["children"]], ["A-01-L2-03"])
        self.assertEqual(layer_node["depth"], 2)
        self.assertEqual(layer_node["path"], "DEFAULT / A-01 / A-01-L2")
        slot_item = next(item for item in tree["items"] if item["id"] == slot["id"])
        self.assertEqual(slot_item["path"], "DEFAULT / A-01 / A-01-L2 / A-01-L2-03")

        p1 = self.make_part("P-1", stock=6, location="A-01-L2-03")
        p2 = self.make_part("P-2", stock=4, location="A-01-L2")
        p3 = self.make_part("P-3", stock=7, location="B-01")
        in_shelf = self.store.stock_distribution(location="A-01")
        self.assertEqual(sorted(row["part_code"] for row in in_shelf), ["P-1", "P-2"])
        direct_only = self.store.stock_distribution(location="A-01", include_children=False)
        self.assertEqual(direct_only, [])
        self.assertEqual(self.store.stock_distribution(location="A-01-L2", include_children=False)[0]["part_code"], "P-2")
        self.assertEqual(len(self.store.stock_distribution(location="DEFAULT")), 3)

        self.store.transfer({"part_id": p1["id"], "source_location": "A-01-L2-03", "target_location": "B-01", "quantity": 2})
        self.assertEqual(len(self.store.recent_transfers(location="A-01")), 1)
        self.assertEqual(len(self.store.recent_transfers(location="B-01")), 1)
        self.assertEqual(len(self.store.recent_transfers(location="A-01-L2")), 1)  # A-01-L2 是源库位 A-01-L2-03 的父级，子树过滤同样命中

        renamed = self.store.update_location(shelf["id"], {"name": "货架A-改", "parent_id": other["id"]})
        self.assertEqual(renamed["name"], "货架A-改")
        self.assertEqual(renamed["path"], "DEFAULT / B-01 / A-01")
        with self.assertRaises(AppError):
            self.store.update_location(shelf["id"], {"parent_id": slot["id"]})
        with self.assertRaises(AppError):
            self.store.update_location(shelf["id"], {"parent_id": shelf["id"]})
        with self.assertRaises(AppError):
            self.store.create_location({"code": "A-01", "name": "重复编码"})
        self.assertTrue(p3["id"] > 0)

    def test_v5_database_upgrades_in_place_to_v51_with_backup_and_root_parent(self):
        path = Path(self.temp.name) / "legacy-v5.db"
        legacy = WarehouseStore(path, seed=False)
        part = legacy.create_part({"code": "LEG-1", "name": "旧版零件", "stock": 5})
        legacy.create_location({"code": "R1", "name": "旧货架"})
        epoch_before = legacy.epoch()
        connection = sqlite3.connect(path)
        try:
            connection.execute("DROP TABLE loans")
            connection.execute("DROP TABLE count_adjustments")
            connection.execute("DROP TABLE attr_template")
            connection.execute("DELETE FROM meta WHERE key='schema_revision'")
            connection.execute("ALTER TABLE parts DROP COLUMN custom_fields")
            connection.execute("ALTER TABLE count_sheets DROP COLUMN batch")
            connection.execute("UPDATE locations SET parent_id=NULL WHERE code='R1'")
            connection.commit()
        finally:
            connection.close()
        upgraded = WarehouseStore(path, seed=False)
        connection = sqlite3.connect(path)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            part_columns = {row[1] for row in connection.execute("PRAGMA table_info(parts)")}
            sheet_columns = {row[1] for row in connection.execute("PRAGMA table_info(count_sheets)")}
            revision = connection.execute("SELECT value FROM meta WHERE key='schema_revision'").fetchone()[0]
            default_id = connection.execute("SELECT id FROM locations WHERE code='DEFAULT'").fetchone()[0]
            r1_parent = connection.execute("SELECT parent_id FROM locations WHERE code='R1'").fetchone()[0]
            legacy_custom = connection.execute("SELECT custom_fields FROM parts WHERE code='LEG-1'").fetchone()[0]
            schema_version = connection.execute("SELECT version FROM schema_version").fetchone()[0]
        finally:
            connection.close()
        self.assertTrue({"loans", "count_adjustments", "attr_template"}.issubset(tables))
        self.assertIn("custom_fields", part_columns)
        self.assertIn("batch", sheet_columns)
        self.assertEqual(revision, "5.1")
        self.assertEqual(r1_parent, default_id)
        self.assertEqual(json.loads(legacy_custom), {})
        self.assertEqual(schema_version, 5)
        self.assertEqual(len(list(Path(self.temp.name).glob("legacy-v5.db.bak-v5.1-*"))), 1)
        self.assertNotEqual(upgraded.epoch(), epoch_before)
        # 升级后可正常使用新功能：借出 / 属性 / 盘点调整单
        loan = upgraded.create_loan({"code": "LEG-1", "quantity": 2, "borrower": "老王"})
        self.assertEqual(loan["loan"]["remaining"], 2)
        self.assertEqual(next(p for p in upgraded.list_parts() if p["id"] == part["id"])["stock"], 3)

    def test_v4_database_upgrade_supports_loan_movement_and_default_root(self):
        path = Path(self.temp.name) / "old-v4.db"
        make_v4_database(path)
        store = WarehouseStore(path, seed=False)
        locations = store.list_locations()
        default_id = next(item["id"] for item in locations if item["code"] == "DEFAULT")
        for item in locations:
            if item["code"] != "DEFAULT":
                self.assertEqual(item["parent_id"], default_id)
        part = next(p for p in store.list_parts() if p["stock"] > 0)
        loan = store.create_loan({"part_id": part["id"], "quantity": 1, "borrower": "升级验证"})
        self.assertEqual(loan["movement"]["kind"], "loan")
        self.assertEqual(loan["loan"]["status"], "open")
        self.assertTrue(list(Path(self.temp.name).glob("old-v4.db.bak-v5-*")))

    # ---- b. 条码标签 ----
    def test_code128_pattern_and_svg_contains_bars_and_text(self):
        self.assertEqual(len(CODE128_PATTERNS), 107)
        # "A" → StartB(104) + 'A'(33) + 校验位 (104 + 33*1) % 103 = 34 + Stop(106)
        self.assertEqual((104 + 33 * 1) % 103, 34)
        expected = "211214" + "111323" + CODE128_PATTERNS[34] + "2331112"
        self.assertEqual(code128_pattern("A"), [int(digit) for digit in expected])
        svg = code128_svg("A")
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn('data-symbology="Code128"', svg)
        self.assertIn('data-value="A"', svg)
        self.assertIn(">A</text>", svg)
        self.assertEqual(svg.count("<rect"), 14)  # 1 个白底 + 13 根条（3+3+3+4）
        self.assertEqual(code128_pattern("BRG-6204")[:6], [2, 1, 1, 2, 1, 4])  # StartB
        with self.assertRaises(AppError):
            code128_svg("中文编码")
        with self.assertRaises(AppError):
            code128_svg("")

    def test_render_labels_page_fragment_has_text_qr_and_barcode(self):
        self.make_part("BRG-6204", name="深沟球轴承", spec="6204-2RS", location="A-01-03", stock=8)
        result = self.store.render_labels({"items": [{"code": "BRG-6204", "quantity": 2}], "size": "60x40"})
        html = result["labels_html"]
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["size"]["width_mm"], 60)
        self.assertEqual(html.count('class="label"'), 2)
        self.assertEqual(html.count("深沟球轴承"), 2)
        self.assertEqual(html.count('class="label"'), 2)
        self.assertGreaterEqual(html.count("BRG-6204"), 10)  # 编码文字 + 二维码/一维码文本与属性
        self.assertIn('data-qr-text="BRG-6204"', html)
        self.assertIn('data-code128-text="BRG-6204"', html)
        self.assertIn('data-symbology="Code128"', html)
        self.assertIn('<svg xmlns="http://www.w3.org/2000/svg"', html)  # 二维码 SVG
        self.assertIn("width:60mm;height:40mm", html)
        self.assertIn("A-01-03", html)
        self.assertIn("@page", result["html"])
        preset_40 = self.store.render_labels({"items": [{"part_id": 1, "quantity": 1}], "size": "40x30"})
        self.assertIn("width:40mm;height:30mm", preset_40["labels_html"])
        with self.assertRaises(AppError):
            self.store.render_labels({"items": [{"code": "BRG-6204", "quantity": 1}], "size": "99x99"})
        with self.assertRaises(AppError):
            self.store.render_labels({"items": [{"code": "BRG-6204", "quantity": 0}]})
        with self.assertRaises(AppError):
            self.store.render_labels({"items": []})
        with self.assertRaises(NotFoundError):
            self.store.render_labels({"items": [{"code": "NOPE", "quantity": 1}]})
        self.assertIn('data-value="X1"', render_label_card({"code": "X1", "name": "卡片"}, {"width_mm": 40, "height_mm": 30}))

    # ---- c. 盘点范围 / 差异单 / 冲销 ----
    def test_count_sheet_scope_by_location_tree_and_batch(self):
        shelf = self.store.create_location({"code": "A", "name": "A 区"})
        a1 = self.store.create_location({"code": "A1", "name": "A1 位", "parent_id": shelf["id"]})
        a2 = self.store.create_location({"code": "A2", "name": "A2 位", "parent_id": shelf["id"]})
        self.store.create_location({"code": "B", "name": "B 区"})
        self.make_part("P-1", stock=6, location="A1", batch="B1")
        self.make_part("P-2", stock=4, location="A1", batch="B2")
        self.make_part("P-3", stock=5, location="A2", batch="B1")
        self.make_part("P-4", stock=7, location="B", batch="B1")
        sheet = self.store.create_count_sheet({"ref_no": "C-SCOPE", "location_code": "A", "batch": "B1"})
        self.assertEqual(sheet["scope"], "location_batch")
        self.assertEqual(sheet["batch"], "B1")
        self.assertEqual(sheet["location_id"], shelf["id"])
        books = {line["code"]: line["book_quantity"] for line in sheet["lines"]}
        self.assertEqual(books, {"P-1": 6, "P-3": 5})
        self.assertEqual({line["batch"] for line in sheet["lines"]}, {"B1"})
        whole = self.store.create_count_sheet({"ref_no": "C-SCOPE-2", "location_code": "A"})
        self.assertEqual(whole["scope"], "location")
        self.assertEqual({line["code"]: line["book_quantity"] for line in whole["lines"]}, {"P-1": 6, "P-2": 4, "P-3": 5})
        self.assertTrue({a1["id"], a2["id"]} <= {line["location_id"] for line in whole["lines"]})
        outside = self.store.create_part({"code": "P-5", "name": "范围外", "stock": 1, "location": "B"})
        with self.assertRaises(AppError):
            self.store.create_count_sheet({"ref_no": "C-BAD", "location_code": "A", "lines": [
                {"part_id": outside["id"], "location_code": "B", "batch": "", "book_quantity": 1}
            ]})

    def test_count_variance_generates_adjustment_and_reverse_restores_stock(self):
        p1 = self.make_part("P-1", stock=10)
        p2 = self.make_part("P-2", stock=5)
        sheet = self.store.create_count_sheet({"ref_no": "C-VAR"})
        line_by_code = {line["code"]: line["id"] for line in sheet["lines"]}
        before = self.store.count_variance(sheet["id"])
        self.assertEqual(before["uncounted"], 2)
        self.assertEqual(before["totals"]["difference_lines"], 0)
        result = self.store.generate_count_adjustment(sheet["id"], {"lines": [
            {"line_id": line_by_code["P-1"], "counted_quantity": 7},
            {"line_id": line_by_code["P-2"], "counted_quantity": 8},
        ]}, "盘点员甲")
        self.assertEqual(result["status"], "posted")
        self.assertEqual([item["code"] for item in result["gains"]], ["P-2"])
        self.assertEqual(result["gains"][0]["difference"], 3)
        self.assertEqual([item["code"] for item in result["losses"]], ["P-1"])
        self.assertEqual(result["totals"]["gain_qty"], 3)
        self.assertEqual(result["totals"]["loss_qty"], 3)
        self.assertEqual(result["totals"]["net_qty"], 0)
        self.assertEqual(result["totals"]["difference_lines"], 2)
        adjustment = result["adjustment"]
        self.assertEqual(adjustment["ref_no"], "ADJ-C-VAR")
        self.assertEqual(adjustment["status"], "posted")
        stocks = {item["code"]: item["stock"] for item in self.store.list_parts()}
        self.assertEqual(stocks, {"P-1": 7, "P-2": 8})
        again = self.store.generate_count_adjustment(sheet["id"])
        self.assertEqual(again["adjustment"]["id"], adjustment["id"])  # 幂等
        self.assertEqual(self.store.audit(50, 0, "adjustment")["total"], 1)
        self.assertEqual(len(self.store.list_count_adjustments()), 1)

        reversed_result = self.store.reverse_count_adjustment(adjustment["id"])
        self.assertEqual(reversed_result["status"], "reversed")
        self.assertEqual(self.store.get_count_sheet(sheet["id"])["status"], "reversed")
        stocks = {item["code"]: item["stock"] for item in self.store.list_parts()}
        self.assertEqual(stocks, {"P-1": 10, "P-2": 5})
        self.assertEqual(self.store.audit(50, 0, "reverse")["total"], 1)
        with self.assertRaises(AppError):
            self.store.reverse_count_adjustment(adjustment["id"])
        with self.assertRaises(AppError):
            self.store.generate_count_adjustment(sheet["id"])
        self.assertEqual(len(self.store.list_count_adjustments()), 1)

        p3 = self.make_part("P-3", stock=3)
        zero_sheet = self.store.create_count_sheet({"ref_no": "C-ZERO", "lines": [
            {"part_id": p3["id"], "location_code": "DEFAULT", "batch": "", "book_quantity": 3}
        ]})
        with self.assertRaises(AppError) as context:
            self.store.generate_count_adjustment(zero_sheet["id"], {"lines": [
                {"line_id": zero_sheet["lines"][0]["id"], "counted_quantity": 3}
            ]})
        self.assertIn("没有盘盈盘亏", str(context.exception))

    # ---- d. 自定义属性模板 ----
    def save_template(self):
        return self.store.save_attr_template({"fields": [
            {"key": "color", "label": "颜色", "type": "enum", "required": True, "options": ["红", "蓝"]},
            {"key": "weight", "label": "重量", "type": "number"},
            {"key": "shelf_no", "label": "货架号", "type": "integer"},
            {"key": "check_date", "label": "检验日期", "type": "date"},
            {"key": "fragile", "label": "易碎", "type": "boolean"},
            {"key": "maker", "label": "厂家", "type": "text"},
        ]})

    def test_attr_template_normalization_and_validation(self):
        with self.assertRaises(AppError):
            self.store.save_attr_template({"fields": [{"key": "x", "type": "dict"}]})
        with self.assertRaises(AppError):
            self.store.save_attr_template({"fields": [{"key": "x", "type": "enum", "options": []}]})
        with self.assertRaises(AppError):
            self.store.save_attr_template({"fields": [{"key": "x", "type": "text"}, {"key": "x", "type": "text"}]})
        with self.assertRaises(AppError):
            self.store.save_attr_template({"fields": [{"key": "a b", "type": "text"}]})
        saved = self.save_template()
        self.assertEqual([field["key"] for field in saved["fields"]], ["color", "weight", "shelf_no", "check_date", "fragile", "maker"])
        self.assertEqual(self.store.get_attr_template()["fields"][0]["options"], ["红", "蓝"])

        with self.assertRaises(AppError) as missing:
            self.make_part("NO-COLOR")
        self.assertIn("颜色", str(missing.exception))
        invalid_cases = [
            {"color": "绿"},
            {"color": "红", "weight": "abc"},
            {"color": "红", "shelf_no": "1.5"},
            {"color": "红", "check_date": "2026/12/01"},
            {"color": "红", "fragile": "也许"},
            {"color": "红", "unknown": "1"},
        ]
        for custom in invalid_cases:
            with self.subTest(custom=custom):
                with self.assertRaises(AppError):
                    self.make_part("BAD", custom_fields=custom)
        self.assertFalse([item for item in self.store.list_parts() if item["code"] == "BAD"])

        part = self.make_part("OK-1", custom_fields={
            "color": "红", "weight": "1.25", "shelf_no": "3", "check_date": "2026-12-01", "fragile": "是", "maker": " 三菱 ",
        })
        self.assertEqual(json.loads(part["custom_fields"]), {
            "color": "红", "weight": 1.25, "shelf_no": 3, "check_date": "2026-12-01", "fragile": True, "maker": "三菱",
        })
        updated = self.store.update_part(part["id"], {"custom_fields": {"weight": 2}, "version": part["version"]})
        self.assertEqual(json.loads(updated["custom_fields"])["weight"], 2.0)
        self.assertEqual(json.loads(updated["custom_fields"])["color"], "红")
        with self.assertRaises(AppError):
            self.store.update_part(part["id"], {"custom_fields": {"color": ""}, "version": updated["version"]})
        renamed = self.store.update_part(part["id"], {"name": "改名不改属性", "version": updated["version"]})
        self.assertEqual(json.loads(renamed["custom_fields"]), json.loads(updated["custom_fields"]))
        self.assertEqual(json.loads(renamed["custom_fields"])["color"], "红")

    def test_attr_template_csv_export_import_and_row_atomicity(self):
        self.save_template()
        self.make_part("CSV-1", stock=5, custom_fields={"color": "红", "weight": "2.5", "fragile": "是"})
        exported = self.store.export_parts_csv()
        header = exported.splitlines()[0]
        self.assertIn("属性:颜色", header)
        self.assertIn("属性:重量", header)
        self.assertIn("属性:易碎", header)
        self.assertIn("红", exported)
        self.assertIn("2.5", exported)
        self.assertIn("是", exported)

        result = self.store.import_parts_csv("编码,名称,属性:颜色,属性:重量\nCSV-2,新件,蓝,1.5\nCSV-3,坏件,绿,1\n")
        self.assertEqual(result["created"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["code"], "CSV-3")
        codes = {item["code"]: item for item in self.store.list_parts()}
        self.assertNotIn("CSV-3", codes)
        self.assertEqual(json.loads(codes["CSV-2"]["custom_fields"]), {"color": "蓝", "weight": 1.5})
        roundtrip = self.store.import_parts_csv(exported)
        self.assertEqual(roundtrip["errors"], [])
        self.assertEqual(json.loads(next(item for item in self.store.list_parts() if item["code"] == "CSV-1")["custom_fields"])["color"], "红")

    # ---- e. 借出 / 归还 ----
    def test_loan_return_flow_overdue_alert_and_audit(self):
        part = self.make_part("P-1", stock=10)
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        with self.assertRaises(AppError):
            self.store.create_loan({"code": "P-1", "quantity": 1, "borrower": ""})
        with self.assertRaises(AppError):
            self.store.create_loan({"code": "P-1", "quantity": 1, "borrower": "张三", "due_date": "2026/01/01"})
        with self.assertRaises(AppError):
            self.store.create_loan({"code": "P-1", "quantity": 99, "borrower": "张三"})
        result = self.store.create_loan({"code": "P-1", "quantity": 4, "borrower": "张三", "due_date": yesterday, "note": "项目借用"})
        loan = result["loan"]
        self.assertEqual(loan["status"], "open")
        self.assertEqual(loan["remaining"], 4)
        self.assertTrue(loan["overdue"])
        self.assertEqual(loan["days_overdue"], 1)
        self.assertEqual(loan["ref_no"], result["movement"]["ref_no"])
        self.assertEqual(next(p for p in self.store.list_parts() if p["id"] == part["id"])["stock"], 6)
        self.assertEqual(self.store.audit(5)["items"][0]["action"], "loan")
        self.assertEqual(self.store.audit(5)["items"][0]["payload"]["borrower"], "张三")
        alerts = self.store.alerts()
        self.assertTrue(any(item["id"] == loan["id"] for item in alerts["overdue_loans"]))
        self.assertEqual(len(self.store.list_loans(overdue_only=True)), 1)
        self.assertEqual(len(self.store.list_loans(status="returned")), 0)

        with self.assertRaises(AppError):
            self.store.return_loan(loan["id"], {"quantity": 5})
        returned = self.store.return_loan(loan["id"], {})
        self.assertEqual(returned["loan"]["status"], "returned")
        self.assertEqual(returned["loan"]["remaining"], 0)
        self.assertFalse(returned["loan"]["overdue"])
        self.assertEqual(returned["part"]["stock"], 10)
        self.assertEqual(self.store.audit(5)["items"][0]["action"], "return")
        self.assertFalse(self.store.list_loans(overdue_only=True))
        with self.assertRaises(AppError):
            self.store.return_loan(loan["id"], {})
        self.assertEqual(self.store.audit(50, 0, "loan")["total"], 1)
        self.assertEqual(self.store.audit(50, 0, "return")["total"], 1)

    def test_loan_partial_return_to_other_location(self):
        part = self.make_part("P-1", stock=5)
        self.store.create_location({"code": "R2", "name": "二号位"})
        loan = self.store.create_loan({"part_id": part["id"], "quantity": 4, "borrower": "李四", "location_code": "DEFAULT"})["loan"]
        self.assertEqual(self.store.stock_distribution(part["id"], "DEFAULT")[0]["quantity"], 1)
        partial = self.store.return_loan(loan["id"], {"quantity": 2, "location_code": "R2"})
        self.assertEqual(partial["loan"]["status"], "partial")
        self.assertEqual(partial["loan"]["remaining"], 2)
        self.assertEqual(partial["part"]["stock"], 3)
        distribution = {row["location_code"]: row["quantity"] for row in self.store.stock_distribution(part["id"])}
        self.assertEqual(distribution, {"DEFAULT": 1, "R2": 2})
        self.assertEqual(len(self.store.list_loans(status="partial")), 1)
        final = self.store.return_loan(loan["id"], {})
        self.assertEqual(final["loan"]["status"], "returned")
        self.assertEqual(final["part"]["stock"], 5)

    # ---- f. 补货建议 ----
    def test_replenishment_formula_uses_recent_outbound_and_min_stock(self):
        fast = self.make_part("FAST", stock=30, min_stock=5, unit_price=2)
        self.make_part("LOW", stock=2, min_stock=5, unit_price=1)
        self.make_part("OK", stock=100, min_stock=5)
        old = self.make_part("OLD", stock=30, min_stock=5)
        self.store.add_movement(fast["id"], {"kind": "outbound", "quantity": 20})
        old_move = self.store.add_movement(old["id"], {"kind": "outbound", "quantity": 10})
        connection = sqlite3.connect(self.store.db_path)
        try:
            connection.execute(
                "UPDATE movements SET created_at=? WHERE id=?",
                ((date.today() - timedelta(days=40)).isoformat() + "T00:00:00Z", old_move["movement"]["id"]),
            )
            connection.commit()
        finally:
            connection.close()
        result = self.store.replenishment(30, 30)
        self.assertEqual(result["days"], 30)
        self.assertEqual(result["cover_days"], 30)
        self.assertIn("建议采购量 = max(0", result["formula"])
        items = {item["code"]: item for item in result["items"]}
        self.assertEqual(sorted(items), ["FAST", "LOW"])  # OK 库存充足；OLD 出库在 30 天窗口外
        self.assertEqual(items["FAST"]["outbound_qty"], 20)
        self.assertEqual(items["FAST"]["avg_daily"], round(20 / 30, 4))
        self.assertEqual(items["FAST"]["cover_qty"], 20)  # ceil(20 / 30 × 30)
        self.assertEqual(items["FAST"]["available"], 10)
        self.assertEqual(items["FAST"]["target_stock"], 25)  # 最低库存 5 + 覆盖量 20
        self.assertEqual(items["FAST"]["suggested_qty"], 15)
        self.assertEqual(items["FAST"]["estimated_cost"], 30.0)
        self.assertFalse(items["FAST"]["below_min"])
        self.assertEqual(items["LOW"]["outbound_qty"], 0)
        self.assertEqual(items["LOW"]["suggested_qty"], 3)  # 最低库存 5 − 当前 2
        self.assertTrue(items["LOW"]["below_min"])
        self.assertEqual(result["items"][0]["code"], "LOW")
        longer = self.store.replenishment(30, 60)
        fast_item = next(item for item in longer["items"] if item["code"] == "FAST")
        self.assertEqual(fast_item["cover_qty"], 40)  # ceil(20 / 30 × 60)
        self.assertEqual(fast_item["suggested_qty"], 35)
        self.assertEqual(self.store.alerts()["replenishment"]["count"], 2)
        with self.assertRaises(AppError):
            self.store.replenishment(0, 30)
        with self.assertRaises(AppError):
            self.store.replenishment(400, 30)

    # ---- g. 周转率 / 库龄 ----
    def test_turnover_rate_and_aging_distribution_from_real_data(self):
        part = self.make_part("TURN", stock=10, unit_price=10)
        self.store.receive_batch({"lines": [{"part_id": part["id"], "quantity": 10, "unit_cost": 10}], "freight": 0})
        self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 4})
        analytics = self.store.analytics(30)
        turnover = analytics["turnover"]
        self.assertEqual(turnover["days"], 30)
        self.assertEqual(turnover["outbound_cost"], 40.0)
        self.assertEqual(turnover["inbound_cost"], 100.0)
        self.assertEqual(turnover["closing_value"], 160.0)
        self.assertEqual(turnover["opening_value"], 100.0)  # 期末 160 − 入库 100 + 出库 40
        self.assertEqual(turnover["average_value"], 130.0)
        self.assertEqual(turnover["rate"], 0.3077)  # 40 / 130
        self.assertEqual(turnover["annualized_rate"], round(0.3077 * 365 / 30, 4))
        fresh = analytics["aging"]["buckets"][0]
        self.assertEqual((fresh["key"], fresh["quantity"], fresh["value"]), ("0-30", 16, 160.0))

        mid = self.make_part("MID", stock=5, unit_price=4)
        old = self.make_part("OLD", stock=3, unit_price=5)
        connection = sqlite3.connect(self.store.db_path)
        try:
            connection.execute(
                "UPDATE stock_items SET received_at=? WHERE part_id=?",
                ((date.today() - timedelta(days=45)).isoformat() + "T00:00:00Z", mid["id"]),
            )
            connection.execute(
                "UPDATE stock_items SET received_at=? WHERE part_id=?",
                ((date.today() - timedelta(days=181)).isoformat() + "T00:00:00Z", old["id"]),
            )
            connection.commit()
        finally:
            connection.close()
        aging = self.store.analytics(30)["aging"]
        self.assertEqual([bucket["key"] for bucket in aging["buckets"]], ["0-30", "31-90", "91-180", "180+"])
        buckets = {bucket["key"]: bucket for bucket in aging["buckets"]}
        self.assertEqual((buckets["0-30"]["quantity"], buckets["0-30"]["value"]), (16, 160.0))
        self.assertEqual((buckets["31-90"]["quantity"], buckets["31-90"]["value"], buckets["31-90"]["part_count"]), (5, 20.0, 1))
        self.assertEqual((buckets["91-180"]["quantity"], buckets["91-180"]["value"]), (0, 0.0))
        self.assertEqual((buckets["180+"]["quantity"], buckets["180+"]["value"]), (3, 15.0))
        self.assertEqual(aging["total_quantity"], 24)
        self.assertEqual(aging["total_value"], 195.0)
        self.assertEqual(buckets["0-30"]["share"], round(16 / 24, 4))
        self.assertAlmostEqual(sum(bucket["share"] for bucket in aging["buckets"]), 1.0, places=3)
        self.assertAlmostEqual(sum(bucket["value_share"] for bucket in aging["buckets"]), 1.0, places=3)
        with self.assertRaises(AppError):
            self.store.analytics(0)
        empty = WarehouseStore(Path(self.temp.name) / "empty.db", seed=False).analytics(30)
        self.assertEqual(empty["turnover"]["rate"], 0.0)
        self.assertEqual(empty["aging"]["total_quantity"], 0)


class V51HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.server = build_server("127.0.0.1", 0, f"{self.temp.name}/http.db")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def request(self, method, path, body=None):
        connection = http_connection(self.server)
        encoded = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        connection.request(method, path, encoded, {"Content-Type": "application/json"} if encoded else {})
        response = connection.getresponse()
        raw = response.read()
        content_type = response.getheader("Content-Type", "")
        parsed = json.loads(raw) if content_type.startswith("application/json") else raw
        connection.close()
        return response.status, parsed

    def test_http_labels_barcode_template_and_part_validation(self):
        status, page = self.request("GET", "/labels")
        self.assertEqual(status, 200)
        self.assertIn("标签".encode("utf-8"), page)
        status, presets = self.request("GET", "/api/label-presets")
        self.assertEqual(status, 200)
        self.assertEqual({item["key"] for item in presets["presets"]}, {"40x30", "50x30", "60x40", "70x40", "70x50"})
        status, svg = self.request("GET", "/api/barcode.svg?text=BRG-6204")
        self.assertEqual(status, 200)
        self.assertTrue(svg.startswith(b"<svg"))
        self.assertIn(b'data-value="BRG-6204"', svg)
        status, rendered = self.request("POST", "/api/labels/render", {"items": [{"code": "BRG-6204", "quantity": 2}], "size": "40x30"})
        self.assertEqual(status, 200)
        self.assertEqual(rendered["count"], 2)
        self.assertIn('data-qr-text="BRG-6204"', rendered["labels_html"])
        self.assertIn('data-code128-text="BRG-6204"', rendered["labels_html"])
        status, error = self.request("POST", "/api/labels/render", {"items": [{"code": "BRG-6204", "quantity": 1}], "size": "1x1"})
        self.assertEqual(status, 400)

        status, template = self.request("GET", "/api/attr-template")
        self.assertEqual(status, 200)
        self.assertEqual(template["fields"], [])
        status, saved = self.request("PUT", "/api/attr-template", {"fields": [{"key": "color", "label": "颜色", "type": "text", "required": True}]})
        self.assertEqual(status, 200)
        self.assertEqual(saved["fields"][0]["key"], "color")
        status, _ = self.request("POST", "/api/parts", {"code": "HTTP-ATTR", "name": "缺属性"})
        self.assertEqual(status, 400)
        status, created = self.request("POST", "/api/parts", {"code": "HTTP-ATTR", "name": "带属性", "stock": 3, "custom_fields": {"color": "红"}})
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(created["custom_fields"]), {"color": "红"})
        status, exported = self.request("GET", "/api/export/parts.csv")
        self.assertEqual(status, 200)
        self.assertIn("属性:颜色", exported.decode("utf-8-sig"))
        self.assertIn("红", exported.decode("utf-8-sig"))

    def test_http_loans_counts_adjustments_and_analytics(self):
        yesterday = (date.today() - timedelta(days=2)).isoformat()
        status, loan_result = self.request("POST", "/api/loans", {"code": "BRG-6204", "quantity": 2, "borrower": "李四", "due_date": yesterday})
        self.assertEqual(status, 201)
        loan_id = loan_result["loan"]["id"]
        self.assertTrue(loan_result["loan"]["overdue"])
        status, overdue = self.request("GET", "/api/loans?overdue=1")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in overdue["items"]], [loan_id])
        status, alerts = self.request("GET", "/api/alerts")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["id"] == loan_id for item in alerts["overdue_loans"]))
        self.assertIn("items", alerts["replenishment"])
        status, returned = self.request("POST", f"/api/loans/{loan_id}/return", {})
        self.assertEqual(status, 200)
        self.assertEqual(returned["loan"]["status"], "returned")
        self.assertEqual(returned["part"]["stock"], 128)

        status, analytics = self.request("GET", "/api/analytics")
        self.assertEqual(status, 200)
        self.assertIn("rate", analytics["turnover"])
        self.assertEqual(len(analytics["aging"]["buckets"]), 4)
        status, replenish = self.request("GET", "/api/replenishment?days=30&cover_days=30")
        self.assertEqual(status, 200)
        self.assertIn("建议采购量", replenish["formula"])
        self.assertTrue(replenish["items"])
        status, _ = self.request("GET", "/api/replenishment?days=0")
        self.assertEqual(status, 400)

        status, tree = self.request("GET", "/api/locations/tree")
        self.assertEqual(status, 200)
        self.assertEqual(tree["tree"][0]["code"], "DEFAULT")
        status, created_loc = self.request("POST", "/api/locations", {"code": "HZ-01", "name": "货架01"})
        self.assertEqual(status, 201)
        status, moved = self.request("PUT", f"/api/locations/{created_loc['id']}", {"name": "货架01-改"})
        self.assertEqual(status, 200)
        self.assertEqual(moved["name"], "货架01-改")

        status, sheet = self.request("POST", "/api/counts", {"ref_no": "HC-1"})
        self.assertEqual(status, 201)
        counted_lines = [{"line_id": line["id"], "counted_quantity": line["book_quantity"] + (1 if index == 0 else 0)} for index, line in enumerate(sheet["lines"])]
        status, variance = self.request("GET", f"/api/counts/{sheet['id']}/variance")
        self.assertEqual(status, 200)
        self.assertEqual(variance["uncounted"], len(sheet["lines"]))
        status, adjusted = self.request("POST", f"/api/counts/{sheet['id']}/adjust", {"lines": counted_lines})
        self.assertEqual(status, 200)
        self.assertEqual(adjusted["totals"]["gain_qty"], 1)
        self.assertEqual(adjusted["totals"]["difference_lines"], 1)
        adjustment_id = adjusted["adjustment"]["id"]
        status, adjustments = self.request("GET", "/api/adjustments")
        self.assertEqual(status, 200)
        self.assertEqual(adjustments["items"][0]["id"], adjustment_id)
        status, reversed_result = self.request("POST", f"/api/adjustments/{adjustment_id}/reverse", {})
        self.assertEqual(status, 200)
        self.assertEqual(reversed_result["status"], "reversed")


if __name__ == "__main__":
    unittest.main()
