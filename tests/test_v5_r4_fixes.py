import sqlite3
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from server import ConflictError, WarehouseStore


class R4FixesTests(unittest.TestCase):
    def setUp(self):
        # TEMP/TMP 指向隔离临时目录，测试库独立，不触碰正式业务库
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "r4.db"
        self.store = WarehouseStore(self.db_path, seed=False)

    def exec_sql(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def rows_sql(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def total_item_value(self, part_id):
        rows = self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=?", (part_id,))
        return sum(Decimal(str(r["quantity"])) * Decimal(str(r["unit_cost"] or 0)) for r in rows)

    # 1. 异价合并与过期合并加权成本、总价值守恒
    def test_r4_1_weighted_cost_merge_and_expire_conservation(self):
        part = self.store.create_part({"code": "WC", "name": "异价合并件", "stock": 0, "unit_price": 2})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 2, "batch": "B"})
        v1 = self.total_item_value(part["id"])
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 4, "batch": "B"})
        rows = self.rows_sql("SELECT quantity,unit_cost FROM stock_items WHERE part_id=? AND batch='B' AND status='available'", (part["id"],))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quantity"], 20)
        self.assertAlmostEqual(rows[0]["unit_cost"], 3.0, places=9)
        self.assertAlmostEqual(float(self.total_item_value(part["id"])), 60.0, places=6)
        self.assertAlmostEqual(self.total_item_value(part["id"]), v1 + Decimal(40), places=6)

        # 过期合并：已有 expired 10@2 与新过期 available 10@4 合并 → 均价 3.00 且总价值 60 守恒
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        default_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "DEFAULT")
        self.exec_sql("DELETE FROM stock_items WHERE part_id=?", (part["id"],))
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'EX','',?,'expired',10,?, ?,2.0)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'EX','',?,'available',10,?, ?,4.0)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        value_before = self.total_item_value(part["id"])
        self.assertEqual(value_before, Decimal("60.0"))
        self.store.stock_distribution(part["id"])  # 触发过期刷新合并
        exp_rows = self.rows_sql("SELECT quantity,unit_cost FROM stock_items WHERE part_id=? AND batch='EX'", (part["id"],))
        self.assertEqual(len(exp_rows), 1)
        self.assertEqual(exp_rows[0]["quantity"], 20)
        self.assertAlmostEqual(exp_rows[0]["unit_cost"], 3.0, places=9)
        self.assertAlmostEqual(float(self.total_item_value(part["id"])), 60.0, places=6)

        # 调拨异价合并：源 5@2 转入目标已有 10@4 同键行，总价值 50 守恒
        self.exec_sql("DELETE FROM stock_items WHERE part_id=?", (part["id"],))
        self.store.create_location({"code": "TA", "name": "A"})
        self.store.create_location({"code": "TB", "name": "B"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 5, "unit_cost": 2, "batch": "TB1", "location_code": "TA"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 4, "batch": "TB1", "location_code": "TB"})
        before_transfer_val = self.total_item_value(part["id"])
        self.store.transfer({"part_id": part["id"], "source_location": "TA", "target_location": "TB", "quantity": 5})
        after_transfer_val = self.total_item_value(part["id"])
        self.assertAlmostEqual(float(after_transfer_val - before_transfer_val), 0.0, places=6)  # 调拨不丢钱不增钱
        tb_row = next(r for r in self.rows_sql("SELECT s.* FROM stock_items s JOIN locations l ON l.id=s.location_id WHERE l.code='TB' AND s.batch='TB1'"))
        self.assertEqual(tb_row["quantity"], 15)
        self.assertAlmostEqual(tb_row["unit_cost"], 10 / 3, places=6)
        self.assertAlmostEqual(tb_row["quantity"] * tb_row["unit_cost"], 50.0, places=6)

    # 2. 数字编码不误作 ID
    def test_r4_2_numeric_code_not_mistaken_for_id(self):
        default_loc = next(l for l in self.store.list_locations() if l["code"] == "DEFAULT")
        loc_one = self.store.create_location({"code": "1", "name": "编码为1的库位"})
        self.assertNotEqual(default_loc["id"], loc_one["id"])
        # 再建一个编码恰好等于 loc_one.id 的库位，形成 id 与 code 数字交叉
        cross_loc = self.store.create_location({"code": str(loc_one["id"]), "name": "交叉编码位"})
        part = self.store.create_part({"code": "NUM", "name": "数字库位件", "stock": 0})

        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 5, "location_code": "1"})
        dist = {r["location_code"]: r["quantity"] for r in self.store.stock_distribution(part["id"])}
        self.assertEqual(dist, {"1": 5})  # location_code='1' 命中 code='1'，绝不串到 id=1 的 DEFAULT

        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 7, "location_id": loc_one["id"]})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 3, "location_id": str(loc_one["id"])})  # location_id 字符串数字仍按 ID
        rows_loc_one = [r for r in self.store.stock_distribution(part["id"]) if r["location_id"] == loc_one["id"]]
        self.assertEqual(sum(r["quantity"] for r in rows_loc_one), 15)

        # location_code 传交叉字符串数字 → 只按 code 命中 cross_loc
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 2, "location_code": str(loc_one["id"])})
        self.assertEqual(sum(r["quantity"] for r in self.store.stock_distribution(part["id"]) if r["location_id"] == cross_loc["id"]), 2)
        # location 字符串数字优先按 code
        self.store.receive_batch({"location": "1", "lines": [{"part_id": part["id"], "quantity": 4}]})
        self.assertEqual(sum(r["quantity"] for r in self.store.stock_distribution(part["id"]) if r["location_id"] == loc_one["id"]), 19)
        # location 传 int 按 ID
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 1, "location": default_loc["id"]})
        self.assertEqual(sum(r["quantity"] for r in self.store.stock_distribution(part["id"]) if r["location_id"] == default_loc["id"]), 1)
        # 出库 location_code='1' 只从编码 '1' 扣减，不动 DEFAULT
        self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 6, "location_code": "1"})
        by_code = {r["location_code"]: r["quantity"] for r in self.store.stock_distribution(part["id"])}
        self.assertEqual(by_code["1"], 13)
        self.assertEqual(by_code[str(loc_one["id"])], 2)
        self.assertEqual(by_code["DEFAULT"], 1)

    # 3. 最大余数法：任何行不负、总和精确等于总运费
    def test_r4_3_largest_remainder_freight_conservation(self):
        parts = [self.store.create_part({"code": f"F-{i}", "name": f"运费{i}", "stock": 0}) for i in range(4)]
        # 旧算法会产生末行 -0.000001：3 行等权分 0.000001 元
        p3 = [self.store.create_part({"code": f"T-{i}", "name": f"小额{i}", "stock": 0}) for i in range(3)]
        res1 = self.store.receive_batch({
            "lines": [{"part_id": p["id"], "quantity": 1, "unit_cost": 1} for p in p3],
            "freight": 0.000001, "freight_allocation": "quantity",
        })
        s1 = [m["line_freight"] for m in res1["movements"]]
        self.assertTrue(all(x >= 0 for x in s1), s1)
        self.assertAlmostEqual(sum(s1), 0.000001, places=12)
        self.assertEqual(sum(Decimal(str(x)) for x in s1), Decimal("0.000001"))

        # 1000 件极端权重倾斜 + 微额运费
        skew = [
            {"part_id": parts[0]["id"], "quantity": 1000, "unit_cost": 0.01},
            {"part_id": parts[1]["id"], "quantity": 1, "unit_cost": 0.01},
            {"part_id": parts[2]["id"], "quantity": 3, "unit_cost": 0.01},
            {"part_id": parts[3]["id"], "quantity": 1, "unit_cost": 0.01},
        ]
        for freight in (0.01, 0.000003, 0.000007):
            res = self.store.receive_batch({"lines": skew, "freight": freight, "freight_allocation": "quantity"})
            shares = [m["line_freight"] for m in res["movements"]]
            self.assertTrue(all(x >= 0 for x in shares), shares)
            self.assertAlmostEqual(sum(shares), freight, places=12)
        # 大量 1 元以下极小运费、按金额分摊（含 0 成本行）也不出负数且严格守恒
        many_lines = [{"part_id": p["id"], "quantity": i + 1, "unit_cost": 0 if i % 3 == 0 else 0.02} for i, p in enumerate(parts * 5)]
        res_many = self.store.receive_batch({"lines": many_lines, "freight": 0.000019, "freight_allocation": "amount"})
        sm = [m["line_freight"] for m in res_many["movements"]]
        self.assertTrue(all(x >= 0 for x in sm))
        self.assertAlmostEqual(sum(sm), 0.000019, places=12)

    # 4. 盘点过账先刷新过期状态再校验版本快照
    def test_r4_4_post_count_refreshes_expiry_before_version_check(self):
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        part = self.store.create_part({"code": "CT", "name": "跨日盘点件", "stock": 10, "expiry_date": tomorrow})
        sheet = self.store.create_count_sheet({"ref_no": "CT-EXP"})
        line = next(l for l in sheet["lines"] if l["part_id"] == part["id"])
        self.assertEqual(line["book_quantity"], 10)

        # 盘点后直接改库把效期改到昨天（不更新 parts.version / stock），模拟跨日刚过期尚未刷新
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.exec_sql("UPDATE stock_items SET expiry_date=? WHERE part_id=?", (yesterday, part["id"]))
        part_before = self.rows_sql("SELECT version,stock FROM parts WHERE id=?", (part["id"],))[0]
        self.assertEqual(part_before["version"], line["part_version"])  # 过账前 part.version 尚未因过期改变

        with self.assertRaises(ConflictError) as ctx:
            self.store.post_count_sheet(sheet["id"], {"lines": [{"line_id": line["id"], "counted_quantity": 10}]})
        self.assertEqual(ctx.exception.status, 409)
        # 过期刷新已在同一事务提交：明细已转 expired、可用库存合计已归零，盘点单仍为草稿未过账
        status_now = self.rows_sql("SELECT status FROM stock_items WHERE part_id=?", (part["id"],))[0]["status"]
        self.assertEqual(status_now, "expired")
        part_after = self.rows_sql("SELECT stock FROM parts WHERE id=?", (part["id"],))[0]
        self.assertEqual(part_after["stock"], 0)
        self.assertEqual(self.store.get_count_sheet(sheet["id"])["status"], "draft")

    # 5. 全部实物在库统一移动加权均价，隔离入库/释放/普通出库全程总成本守恒
    def test_r4_5_unified_moving_average_with_quarantine(self):
        part = self.store.create_part({"code": "MA", "name": "均价守恒件", "stock": 0, "unit_price": 2, "avg_cost": 0})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 2, "batch": "N1"})
        self.assertAlmostEqual(self.store.list_parts()[0]["avg_cost"], 2.0, places=6)
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 4, "status": "quarantine", "batch": "Q1"})
        p_q = next(p for p in self.store.list_parts() if p["id"] == part["id"])
        self.assertEqual(p_q["stock"], 10)  # 可用仍 10，隔离 10 不计入可用数量
        self.assertAlmostEqual(p_q["avg_cost"], 3.0, places=6)  # 但移动加权均价按全部 20 件总成本 60 计算为 3.00

        released = self.store.release_quarantine({"part_id": part["id"], "batch": "Q1"})
        self.assertEqual(released["part"]["stock"], 20)
        self.assertAlmostEqual(released["part"]["avg_cost"], 3.0, places=6)  # 纯状态转换不改变均价与总价值

        out = self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 10})
        self.assertEqual(out["movement"]["unit_cost"], 3.0)
        self.assertEqual(out["movement"]["amount"], 30.0)
        remaining = out["part"]
        self.assertEqual(remaining["stock"], 10)
        self.assertAlmostEqual(remaining["stock"] * remaining["avg_cost"], 30.0, places=6)
        self.assertAlmostEqual(out["movement"]["amount"] + remaining["stock"] * remaining["avg_cost"], 60.0, places=6)  # 全程总成本守恒

        # 反向顺序（先入隔离再入可用）均价同样按全实物加权为 3.00
        part2 = self.store.create_part({"code": "MA2", "name": "反向件", "stock": 0, "unit_price": 4})
        self.store.add_movement(part2["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 4, "status": "quarantine"})
        self.store.add_movement(part2["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 2, "status": "available"})
        p2 = next(p for p in self.store.list_parts() if p["id"] == part2["id"])
        self.assertAlmostEqual(p2["avg_cost"], 3.0, places=6)


if __name__ == "__main__":
    unittest.main()
