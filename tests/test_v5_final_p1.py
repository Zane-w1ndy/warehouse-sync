import sqlite3
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from server import WarehouseStore


class FinalP1StockItemCostTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "final_p1.db"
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
        return sum(Decimal(str(r["quantity"])) * Decimal(str(r["unit_cost"])) for r in rows)

    # 1. 期初明细写入成本 → 异价合并守恒为 3/60 → 调拨 10 件结转 30、全部 20 件结转 60
    def test_initial_stock_cost_and_weighted_merge_and_transfer(self):
        part = self.store.create_part({"code": "P1I", "name": "期初成本件", "stock": 10, "unit_price": 2, "avg_cost": 2})
        pid = part["id"]
        rows = self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=?", (pid,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quantity"], 10)
        self.assertIsNotNone(rows[0]["unit_cost"])
        self.assertAlmostEqual(rows[0]["unit_cost"], 2.0, places=9)

        self.store.add_movement(pid, {"kind": "inbound", "quantity": 10, "unit_cost": 4})
        rows = self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=? AND status='available'", (pid,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quantity"], 20)
        self.assertAlmostEqual(rows[0]["unit_cost"], 3.0, places=9)
        self.assertAlmostEqual(float(self.total_item_value(pid)), 60.0, places=6)
        p_now = next(p for p in self.store.list_parts() if p["id"] == pid)
        self.assertAlmostEqual(p_now["avg_cost"], 3.0, places=6)
        self.assertAlmostEqual(p_now["stock"] * p_now["avg_cost"], 60.0, places=6)

        self.store.create_location({"code": "P1DST", "name": "目标库位"})
        res_half = self.store.transfer({"part_id": pid, "source_location": "DEFAULT", "target_location": "P1DST", "quantity": 10})
        self.assertAlmostEqual(res_half["movement"]["unit_cost"], 3.0, places=6)
        dst_rows = self.rows_sql(
            "SELECT s.quantity, s.unit_cost FROM stock_items s JOIN locations l ON l.id=s.location_id WHERE s.part_id=? AND l.code='P1DST'",
            (pid,),
        )
        self.assertEqual(sum(r["quantity"] for r in dst_rows), 10)
        self.assertAlmostEqual(float(sum(Decimal(str(r["quantity"])) * Decimal(str(r["unit_cost"])) for r in dst_rows)), 30.0, places=6)
        self.assertAlmostEqual(float(self.total_item_value(pid)), 60.0, places=6)

        self.store.transfer({"part_id": pid, "source_location": "DEFAULT", "target_location": "P1DST", "quantity": 10})
        dst_rows = self.rows_sql(
            "SELECT s.quantity, s.unit_cost FROM stock_items s JOIN locations l ON l.id=s.location_id WHERE s.part_id=? AND l.code='P1DST'",
            (pid,),
        )
        self.assertEqual(sum(r["quantity"] for r in dst_rows), 20)
        self.assertAlmostEqual(float(self.total_item_value(pid)), 60.0, places=6)

        # 运行期明细 unit_cost 意外为 NULL 时，合并按零件当前移动加权均价（4.5）参与而非直接采用另一方 6
        self.exec_sql("UPDATE stock_items SET unit_cost=NULL WHERE part_id=?", (pid,))
        self.store.add_movement(pid, {"kind": "inbound", "quantity": 20, "unit_cost": 6, "location_code": "P1DST"})
        rows_p1dst = self.rows_sql(
            "SELECT s.quantity, s.unit_cost FROM stock_items s JOIN locations l ON l.id=s.location_id WHERE s.part_id=? AND l.code='P1DST'",
            (pid,),
        )
        self.assertEqual(len(rows_p1dst), 1)
        self.assertEqual(rows_p1dst[0]["quantity"], 40)
        self.assertAlmostEqual(rows_p1dst[0]["unit_cost"], 4.5, places=9)

        # 过期合并遇到 NULL 同样回退零件 avg_cost（3.0）而非 100% 采用 6.0
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        loc = next(l for l in self.store.list_locations() if l["code"] == "P1DST")
        self.exec_sql("UPDATE parts SET avg_cost=3 WHERE id=?", (pid,))
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'EXP','',?,'expired',10,datetime('now'),datetime('now'),NULL)",
            (pid, loc["id"], yesterday),
        )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'EXP','',?,'available',10,datetime('now'),datetime('now'),6.0)",
            (pid, loc["id"], yesterday),
        )
        self.store.stock_distribution(pid)  # 触发过期刷新合并
        exp_rows = self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=? AND batch='EXP'", (pid,))
        self.assertEqual(len(exp_rows), 1)
        self.assertEqual(exp_rows[0]["quantity"], 20)
        self.assertAlmostEqual(exp_rows[0]["unit_cost"], 4.5, places=9)

    # 2. 真实无 unit_cost 列的旧表迁移回填有效均价、NULL 均价回退参考价，后续异价合并金额守恒
    def test_legacy_schema_without_unit_cost_migration_backfill(self):
        part = self.store.create_part({"code": "P1M", "name": "迁移件1", "stock": 10, "unit_price": 2, "avg_cost": 2})
        part2 = self.store.create_part({"code": "P1M2", "name": "迁移件2", "stock": 5, "unit_price": 5, "avg_cost": 5})
        # 降级回真实 v5.0 stock_items：无 unit_cost 列、唯一键不含 status
        self.exec_sql("ALTER TABLE stock_items RENAME TO stock_items_v50_nocost")
        self.exec_sql("""CREATE TABLE stock_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
            location_id INTEGER NOT NULL REFERENCES locations(id), batch TEXT NOT NULL DEFAULT '',
            serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available','quarantine','expired')),
            quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0), updated_at TEXT NOT NULL,
            received_at TEXT NOT NULL DEFAULT '',
            UNIQUE(part_id, location_id, batch, serial_no, expiry_date))""")
        self.exec_sql("""INSERT INTO stock_items(id,part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at)
            SELECT id,part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at FROM stock_items_v50_nocost""")
        self.exec_sql("DROP TABLE stock_items_v50_nocost")

        upgraded = WarehouseStore(self.db_path, seed=False)
        cols = {r["name"] for r in self.rows_sql("PRAGMA table_info(stock_items)")}
        self.assertIn("unit_cost", cols)
        rows = self.rows_sql("SELECT part_id, quantity, unit_cost FROM stock_items WHERE part_id IN (?,?) ORDER BY part_id", (part["id"], part2["id"]))
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertIsNotNone(r["unit_cost"])
        self.assertAlmostEqual(rows[0]["unit_cost"], 2.0, places=9)
        self.assertAlmostEqual(rows[1]["unit_cost"], 5.0, places=9)

        upgraded.add_movement(part["id"], {"kind": "inbound", "quantity": 10, "unit_cost": 4})
        mrows = self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=?", (part["id"],))
        self.assertEqual(len(mrows), 1)
        self.assertEqual(mrows[0]["quantity"], 20)
        self.assertAlmostEqual(mrows[0]["unit_cost"], 3.0, places=9)
        self.assertAlmostEqual(float(self.total_item_value(part["id"])), 60.0, places=6)
        p_after = next(p for p in upgraded.list_parts() if p["id"] == part["id"])
        self.assertAlmostEqual(p_after["avg_cost"], 3.0, places=6)

        # 表无需重建但存量 unit_cost 为 NULL 的场景，重启同样回填
        self.exec_sql("UPDATE stock_items SET unit_cost=NULL WHERE part_id=?", (part["id"],))
        WarehouseStore(self.db_path, seed=False)
        self.assertIsNotNone(self.rows_sql("SELECT unit_cost FROM stock_items WHERE part_id=?", (part["id"],))[0]["unit_cost"])


    # 3. 混合场景：部分明细有明确成本、部分为 NULL → 残值法反推缺失行成本，调拨与重启幂等守恒
    def test_mixed_known_and_null_cost_residual_backfill_and_transfer(self):
        part = self.store.create_part({"code": "P1Mix", "name": "混合成本件", "stock": 20, "unit_price": 3, "avg_cost": 3})
        pid = part["id"]
        self.store.create_location({"code": "P1MixA", "name": "A库位"})
        self.store.create_location({"code": "P1MixB", "name": "B库位"})
        self.store.create_location({"code": "P1MixC", "name": "C库位"})
        loc_a = self.rows_sql("SELECT id FROM locations WHERE code='P1MixA'")[0]["id"]
        loc_b = self.rows_sql("SELECT id FROM locations WHERE code='P1MixB'")[0]["id"]
        # 早期 v5.1 表已有 unit_cost 列，但历史数据仅部分行有值：A 10 件 NULL（真实单价 2），B 10 件 4
        self.exec_sql("DELETE FROM stock_items WHERE part_id=?", (pid,))
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'A',?,'','available',10,datetime('now'),datetime('now'),NULL)",
            (pid, loc_a, ''),
        )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'B',?,'','available',10,datetime('now'),datetime('now'),4)",
            (pid, loc_b, ''),
        )
        self.exec_sql("UPDATE parts SET stock=20, avg_cost=3 WHERE id=?", (pid,))

        upgraded = WarehouseStore(self.db_path, seed=False)
        a_rows = self.rows_sql("SELECT unit_cost FROM stock_items WHERE part_id=? AND location_id=?", (pid, loc_a))
        b_rows = self.rows_sql("SELECT unit_cost FROM stock_items WHERE part_id=? AND location_id=?", (pid, loc_b))
        self.assertAlmostEqual(a_rows[0]["unit_cost"], 2.0, places=6)
        self.assertAlmostEqual(b_rows[0]["unit_cost"], 4.0, places=6)
        p_now = next(p for p in upgraded.list_parts() if p["id"] == pid)
        self.assertAlmostEqual(float(self.total_item_value(pid)), 60.0, places=6)
        self.assertAlmostEqual(float(self.total_item_value(pid)), p_now["avg_cost"] * p_now["stock"], places=6)

        # 从 A 库位调拨 10 件到 C：结转单价约 2、金额约 20，而非均价 30 或 B 价 40
        res = upgraded.transfer({"part_id": pid, "source_location": "P1MixA", "target_location": "P1MixC", "quantity": 10})
        self.assertAlmostEqual(res["movement"]["unit_cost"], 2.0, places=6)
        self.assertAlmostEqual(res["movement"]["quantity"] * res["movement"]["unit_cost"], 20.0, places=6)
        transferred_value = sum(Decimal(str(s["quantity"])) * Decimal(str(s["unit_cost"])) for s in res["items"])
        self.assertAlmostEqual(float(transferred_value), 20.0, places=6)
        loc_c = self.rows_sql("SELECT id FROM locations WHERE code='P1MixC'")[0]["id"]
        a_after_val = sum(
            Decimal(str(r["quantity"])) * Decimal(str(r["unit_cost"]))
            for r in self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=? AND location_id=? AND quantity>0", (pid, loc_a))
        )
        c_val = sum(
            Decimal(str(r["quantity"])) * Decimal(str(r["unit_cost"]))
            for r in self.rows_sql("SELECT quantity, unit_cost FROM stock_items WHERE part_id=? AND location_id=? AND quantity>0", (pid, loc_c))
        )
        self.assertAlmostEqual(float(a_after_val + c_val), 20.0, places=6)  # 转出前后源+目标价值守恒
        self.assertAlmostEqual(float(self.total_item_value(pid)), 60.0, places=6)
        p_after = next(p for p in upgraded.list_parts() if p["id"] == pid)
        self.assertAlmostEqual(p_after["avg_cost"], 3.0, places=6)
        self.assertEqual(p_after["stock"], 20)

        # 再次模拟重启：已回填成本不漂移、avg_cost 仍为 3、明细总价值仍为 60
        snapshot_before = sorted((r["id"], r["quantity"], r["unit_cost"]) for r in self.rows_sql("SELECT id, quantity, unit_cost FROM stock_items WHERE part_id=?", (pid,)))
        WarehouseStore(self.db_path, seed=False)
        snapshot_after = sorted((r["id"], r["quantity"], r["unit_cost"]) for r in self.rows_sql("SELECT id, quantity, unit_cost FROM stock_items WHERE part_id=?", (pid,)))
        self.assertEqual(snapshot_before, snapshot_after)
        self.assertAlmostEqual(float(self.total_item_value(pid)), 60.0, places=6)
        p_reboot = next(p for p in self.store.list_parts() if p["id"] == pid)
        self.assertAlmostEqual(p_reboot["avg_cost"], 3.0, places=6)

    # 4. 全 NULL 场景残值法仍反推回均价 3；remaining<0 异常数据不崩溃、不填负成本且记审计
    def test_all_null_residual_and_negative_remaining_guard(self):
        part_all = self.store.create_part({"code": "P1AllN", "name": "全空成本件", "stock": 20, "unit_price": 3, "avg_cost": 3})
        part_neg = self.store.create_part({"code": "P1NegR", "name": "残值异常件", "stock": 20, "unit_price": 2, "avg_cost": 2})
        for p in (part_all, part_neg):
            self.store.create_location({"code": f"A{p['id']}", "name": "A"})
            self.store.create_location({"code": f"B{p['id']}", "name": "B"})

        loc_a1 = self.rows_sql("SELECT id FROM locations WHERE code=?", (f"A{part_all['id']}",))[0]["id"]
        loc_b1 = self.rows_sql("SELECT id FROM locations WHERE code=?", (f"B{part_all['id']}",))[0]["id"]
        loc_a2 = self.rows_sql("SELECT id FROM locations WHERE code=?", (f"A{part_neg['id']}",))[0]["id"]
        loc_b2 = self.rows_sql("SELECT id FROM locations WHERE code=?", (f"B{part_neg['id']}",))[0]["id"]
        for pid in (part_all["id"], part_neg["id"]):
            self.exec_sql("DELETE FROM stock_items WHERE part_id=?", (pid,))
        for loc_id in (loc_a1, loc_b1):
            self.exec_sql(
                "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'', '', '','available',10,datetime('now'),datetime('now'),NULL)",
                (part_all["id"], loc_id),
            )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'', '', '','available',10,datetime('now'),datetime('now'),NULL)",
            (part_neg["id"], loc_a2),
        )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost) VALUES(?,?,'', '', '','available',10,datetime('now'),datetime('now'),10)",
            (part_neg["id"], loc_b2),
        )
        self.exec_sql("UPDATE parts SET stock=20, avg_cost=3 WHERE id=?", (part_all["id"],))
        self.exec_sql("UPDATE parts SET stock=20, avg_cost=2 WHERE id=?", (part_neg["id"],))

        # 不崩溃完成启动与回填
        WarehouseStore(self.db_path, seed=False)

        rows_all = self.rows_sql("SELECT unit_cost FROM stock_items WHERE part_id=?", (part_all["id"],))
        self.assertEqual(len(rows_all), 2)
        for r in rows_all:
            self.assertAlmostEqual(r["unit_cost"], 3.0, places=6)
        self.assertAlmostEqual(float(self.total_item_value(part_all["id"])), 60.0, places=6)

        rows_neg = self.rows_sql("SELECT unit_cost FROM stock_items WHERE part_id=?", (part_neg["id"],))
        self.assertEqual(len(rows_neg), 2)
        for r in rows_neg:
            self.assertIsNotNone(r["unit_cost"])
            self.assertGreaterEqual(r["unit_cost"], 0)
        self.assertAlmostEqual(rows_neg[1]["unit_cost"], 10.0, places=6)
        audit_rows = self.rows_sql(
            "SELECT action, entity_id, payload FROM audit_logs WHERE action='backfill_cost' AND entity_id=?",
            (part_neg["id"],),
        )
        self.assertEqual(len(audit_rows), 1)
        self.assertIn("known_cost_exceeds_book_value", audit_rows[0]["payload"])


if __name__ == "__main__":
    unittest.main()
