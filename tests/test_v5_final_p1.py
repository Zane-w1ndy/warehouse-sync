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


if __name__ == "__main__":
    unittest.main()
