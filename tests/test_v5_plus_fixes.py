import json
import sqlite3
from decimal import Decimal
import threading
import unittest
from datetime import date, timedelta
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory

from server import AppError, ConflictError, WarehouseStore, build_server


class PlusStoreTests(unittest.TestCase):
    def setUp(self):
        # TEMP/TMP 由监督方指向隔离临时目录，测试库全部放独立临时目录，绝不触碰正式库
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "plus.db"
        self.store = WarehouseStore(self.db_path, seed=False)

    def make_part(self, code="P-1", stock=0, **extra):
        payload = {"code": code, "name": f"零件{code}", "stock": stock, "unit_price": 10}
        payload.update(extra)
        return self.store.create_part(payload)

    def rows_sql(self, sql, params=()):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in connection.execute(sql, params).fetchall()]
        finally:
            connection.close()

    def exec_sql(self, sql, params=()):
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(sql, params)
            connection.commit()
        finally:
            connection.close()

    # ---- P0-1 调拨保留实际扣减明细的批次/序列号/效期/成本/状态 ----
    def test_p0_1_transfer_preserves_dimensions_and_cost(self):
        part = self.make_part(stock=0)
        future1 = (date.today() + timedelta(days=12)).isoformat()
        future2 = (date.today() + timedelta(days=40)).isoformat()
        self.store.receive_batch({"lines": [
            {"part_id": part["id"], "quantity": 5, "unit_cost": 12, "batch": "B1", "serial_no": "SN1", "expiry_date": future1},
            {"part_id": part["id"], "quantity": 4, "unit_cost": 8, "batch": "B2", "serial_no": "SN2", "expiry_date": future2},
        ]})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 3, "batch": "BQ", "status": "quarantine", "expiry_date": future2})
        self.store.create_location({"code": "T2", "name": "目标位"})

        # 只传 stock_item_id（前端未传效期/序列号）也必须按源明细原样转入
        b2_row = next(r for r in self.rows_sql("SELECT * FROM stock_items WHERE batch='B2'"))
        res = self.store.transfer({"part_id": part["id"], "source_location": "DEFAULT", "target_location": "T2", "quantity": 2, "stock_item_id": b2_row["id"]})
        self.assertEqual(res["movement"]["expiry_date"], future2)
        t2_rows = self.store.stock_distribution(part["id"], "T2")
        self.assertEqual(len(t2_rows), 1)
        self.assertEqual((t2_rows[0]["batch"], t2_rows[0]["serial_no"], t2_rows[0]["expiry_date"]), ("B2", "SN2", future2))
        self.assertEqual(t2_rows[0]["quantity"], 2)
        self.assertEqual(t2_rows[0]["status"], "available")
        self.assertEqual(t2_rows[0]["unit_cost"], 8.0)  # 调拨保留原明细成本
        self.assertEqual(res["movement"]["unit_cost"], 8.0)
        self.assertEqual(res["items"][0]["unit_cost"], 8.0)

        # 调拨隔离库存保留 quarantine 状态，不能变成可用
        q_res = self.store.transfer({"part_id": part["id"], "source_location": "DEFAULT", "target_location": "T2", "quantity": 3, "batch": "BQ", "status": "quarantine"})
        q_target = [r for r in self.store.stock_distribution(part["id"], "T2") if r["status"] == "quarantine"]
        self.assertEqual(len(q_target), 1)
        self.assertEqual(q_target[0]["quantity"], 3)
        self.assertEqual(q_target[0]["expiry_date"], future2)
        self.assertEqual(self.store.list_parts()[0]["stock"], 9)  # 全仓可用 = B1(5) + B2(4)，调拨不增减总量
        default_avail = sum(r["quantity"] for r in self.store.stock_distribution(part["id"], "DEFAULT", include_children=False) if r["status"] == "available")
        self.assertEqual(default_avail, 7)  # DEFAULT 可用剩 B1(5) + B2剩余(2)
        self.assertTrue(res["idempotent"] is False and q_res["part"]["stock"] == 9)
        all_rows = self.store.stock_distribution(part["id"])
        self.assertEqual(sum(r["quantity"] for r in all_rows), 12)  # 总量守恒

    # ---- P0-2 隔离库存不被普通入库合并、单独放行接口与旧库安全迁移 ----
    def test_p0_2_status_unique_and_quarantine_release(self):
        part = self.make_part(stock=0)
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 5, "batch": "B9", "status": "quarantine"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 4, "batch": "B9", "status": "available", "unit_cost": 6})
        rows = [r for r in self.store.stock_distribution(part["id"]) if r["batch"] == "B9"]
        self.assertEqual({(r["status"], r["quantity"]) for r in rows}, {("quarantine", 5), ("available", 4)})
        self.assertEqual(self.store.list_parts()[0]["stock"], 4)

        released = self.store.release_quarantine({"part_id": part["id"], "batch": "B9", "quantity": 3})
        self.assertEqual(released["quantity"], 3)
        self.assertEqual(released["part"]["stock"], 7)
        self.assertEqual(self.store.audit(5, 0, "release")["total"], 1)
        with self.assertRaises(AppError):
            self.store.release_quarantine({"part_id": part["id"], "batch": "B9", "quantity": 10})

        # 过期隔离不能转成可用
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        default_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "DEFAULT")
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'EXPQ','',?,'quarantine',2,?,?)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        with self.assertRaises(AppError):
            self.store.release_quarantine({"part_id": part["id"], "batch": "EXPQ"})

    def test_p0_2_legacy_unique_constraint_migration_is_safe_and_idempotent(self):
        part = self.make_part(stock=3)
        # 把表降级回 v5.0 旧唯一键（不含 status）
        self.exec_sql("ALTER TABLE stock_items RENAME TO stock_items_backup_test")
        self.exec_sql("""CREATE TABLE stock_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
            location_id INTEGER NOT NULL REFERENCES locations(id), batch TEXT NOT NULL DEFAULT '',
            serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available','quarantine','expired')),
            quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0), updated_at TEXT NOT NULL,
            received_at TEXT NOT NULL DEFAULT '',
            UNIQUE(part_id, location_id, batch, serial_no, expiry_date))""")
        self.exec_sql("INSERT INTO stock_items(id,part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) SELECT id,part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at FROM stock_items_backup_test")
        self.exec_sql("DROP TABLE stock_items_backup_test")

        upgraded = WarehouseStore(self.db_path, seed=False)
        idx_cols = self.rows_sql("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='stock_items'")
        self.assertTrue(idx_cols)
        # 迁移后同批次隔离与普通入库分行
        upgraded.add_movement(part["id"], {"kind": "inbound", "quantity": 2, "status": "quarantine"})
        statuses = {r["status"] for r in upgraded.stock_distribution(part["id"])}
        self.assertIn("quarantine", statuses)
        self.assertIn("available", statuses)
        backups = list(Path(self.temp.name).glob("plus.db.bak-v5.1-*"))
        self.assertEqual(len(backups), 1)
        WarehouseStore(self.db_path, seed=False)  # 再次启动幂等，不重复备份或丢数据
        self.assertEqual(len(list(Path(self.temp.name).glob("plus.db.bak-v5.1-*"))), 1)

    # ---- P0-3 查询刷新过期同事务更新合计/version，启动对账修复不崩溃 ----
    def test_p0_3_expiry_query_atomic_and_startup_reconcile(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        part = self.make_part(stock=10)
        # 模拟直接改库制造未同步的过期 available 行与不一致 parts.stock
        self.exec_sql("UPDATE stock_items SET expiry_date=? WHERE part_id=?", (yesterday, part["id"]))
        self.exec_sql("UPDATE parts SET stock=10 WHERE id=?", (part["id"],))
        before_version = int(self.store.current_version())
        dist = self.store.stock_distribution(part["id"])  # 查询触发过期刷新
        self.assertEqual(len(dist), 1)
        self.assertEqual(dist[0]["status"], "expired")
        self.assertEqual(self.store.list_parts()[0]["stock"], 0)
        self.assertGreater(int(self.store.current_version()), before_version)

        # 模拟人为/旧版本造成 parts.stock 与明细不一致，重启不得抛异常且自动修复
        self.exec_sql("UPDATE parts SET stock=888 WHERE id=?", (part["id"],))
        reopened = WarehouseStore(self.db_path, seed=False)
        self.assertEqual(next(p for p in reopened.list_parts() if p["id"] == part["id"])["stock"], 0)
        self.assertGreaterEqual(reopened.audit(20, 0, "reconcile")["total"], 1)

    # ---- P0-4 盘点完整维度不丢行，禁止 INSERT OR IGNORE 吞行 ----
    def test_p0_4_count_full_dimensions_and_no_silent_ignore(self):
        part = self.make_part(stock=0)
        exp1 = (date.today() + timedelta(days=20)).isoformat()
        exp2 = (date.today() + timedelta(days=60)).isoformat()
        self.store.receive_batch({"lines": [
            {"part_id": part["id"], "quantity": 2, "batch": "B", "serial_no": "S1", "expiry_date": exp1},
            {"part_id": part["id"], "quantity": 3, "batch": "B", "serial_no": "S2", "expiry_date": exp1},
            {"part_id": part["id"], "quantity": 4, "batch": "B", "serial_no": "S1", "expiry_date": exp2},
        ]})
        sheet = self.store.create_count_sheet({"ref_no": "CDIM-1"})
        b_lines = [l for l in sheet["lines"] if l["batch"] == "B"]
        self.assertEqual(len(b_lines), 3)
        self.assertEqual({(l["serial_no"], l["expiry_date"], l["book_quantity"]) for l in b_lines}, {("S1", exp1, 2), ("S2", exp1, 3), ("S1", exp2, 4)})

        # 显式传重复完整维度 -> 显式报错，不吞行
        with self.assertRaises(AppError):
            self.store.create_count_sheet({"ref_no": "CDIM-DUP", "lines": [
                {"part_id": part["id"], "location_code": "DEFAULT", "batch": "B", "serial_no": "S1", "expiry_date": exp1},
                {"part_id": part["id"], "location_code": "DEFAULT", "batch": "B", "serial_no": "S1", "expiry_date": exp1},
            ]})

        # 过账按对应明细维度调整，不串行
        inputs = []
        for line in b_lines:
            if line["serial_no"] == "S1" and line["expiry_date"] == exp1:
                inputs.append({"line_id": line["id"], "counted_quantity": 5})
            elif line["serial_no"] == "S2":
                inputs.append({"line_id": line["id"], "counted_quantity": 1})
            else:
                inputs.append({"line_id": line["id"], "counted_quantity": line["book_quantity"]})
        self.store.post_count_sheet(sheet["id"], {"lines": inputs})
        dist = {(r["serial_no"], r["expiry_date"]): r["quantity"] for r in self.store.stock_distribution(part["id"])}
        self.assertEqual(dist, {("S1", exp1): 5, ("S2", exp1): 1, ("S1", exp2): 4})
        self.store.reverse_count_sheet(sheet["id"])
        dist_after = {(r["serial_no"], r["expiry_date"]): r["quantity"] for r in self.store.stock_distribution(part["id"])}
        self.assertEqual(dist_after, {("S1", exp1): 2, ("S2", exp1): 3, ("S1", exp2): 4})

    # ---- P1-5 盘点账面量服务端生成、版本冲突返回 409 ----
    def test_p1_5_count_server_book_quantity_and_409_conflict(self):
        part = self.make_part(stock=10)
        sheet = self.store.create_count_sheet({"ref_no": "CV-1", "lines": [
            {"part_id": part["id"], "location_code": "DEFAULT", "batch": "", "book_quantity": 999}
        ]})
        self.assertEqual(sheet["lines"][0]["book_quantity"], 10)
        self.assertEqual(sheet["lines"][0]["part_version"], part["version"])
        self.assertTrue(sheet["snapshot_version"] >= 0)

        # 盘点期间发生出库，version 改变
        self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 2})
        with self.assertRaises(ConflictError) as ctx:
            self.store.post_count_sheet(sheet["id"], {"lines": [{"line_id": sheet["lines"][0]["id"], "counted_quantity": 8}]})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.store.get_count_sheet(sheet["id"])["status"], "draft")

        fresh = self.store.create_count_sheet({"ref_no": "CV-2"})
        posted = self.store.post_count_sheet(fresh["id"], {"lines": [{"line_id": fresh["lines"][0]["id"], "counted_quantity": 8}]})
        self.assertEqual(posted["status"], "posted")

    def test_p1_5_http_post_conflict_returns_409(self):
        server = build_server("127.0.0.1", 0, str(Path(self.temp.name) / "http.db"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            store = server.warehouse_store  # type: ignore[attr-defined]
            part = next(p for p in store.list_parts() if p["stock"] >= 5)
            _, sheet = self.http(port, "POST", "/api/counts", {"ref_no": "HC-409"})
            store.add_movement(part["id"], {"kind": "outbound", "quantity": 1})
            status, body = self.http(port, "POST", f"/api/counts/{sheet['id']}/post", {
                "lines": [{"line_id": l["id"], "counted_quantity": l["book_quantity"]} for l in sheet["lines"]]
            })
            self.assertEqual(status, 409, body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @staticmethod
    def http(port, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, raw, {"Content-Type": "application/json"} if raw else {})
        resp = conn.getresponse()
        payload = json.loads(resp.read() or b"{}")
        conn.close()
        return resp.status, payload

    # ---- P1-6 运费守恒与精确行金额持久化 ----
    def test_p1_6_freight_conservation_and_line_amounts(self):
        p1 = self.make_part("F1", stock=0, unit_price=10)
        p2 = self.make_part("F2", stock=0, unit_price=3)
        result = self.store.receive_batch({"lines": [
            {"part_id": p1["id"], "quantity": 1000, "unit_cost": 10},
            {"part_id": p2["id"], "quantity": 7, "unit_cost": 3},
        ], "freight": 0.01, "freight_allocation": "quantity"})
        shares = [Decimal(str(m["line_freight"])) for m in result["movements"]]
        self.assertEqual(sum(shares), Decimal("0.01"))
        total_amount = round(sum(m["amount"] for m in result["movements"]), 6)
        self.assertEqual(total_amount, round(1000 * 10 + 7 * 3 + 0.01, 6))
        stored = self.rows_sql("SELECT line_freight, line_cost, amount FROM movements WHERE ref_no IS NOT NULL AND line_cost>0")
        self.assertTrue(stored)
        self.assertTrue(all(abs(r["line_cost"] - r["amount"]) < 1e-6 for r in stored))
        # 1000 件纯单行情形下 0.01 运费不被四舍五入吞掉
        solo = self.store.receive_batch({"lines": [{"part_id": p1["id"], "quantity": 1000, "unit_cost": 10}], "freight": 0.01})
        self.assertEqual(solo["movements"][0]["line_freight"], 0.01)
        self.assertAlmostEqual(solo["movements"][0]["amount"], 10000.01, places=6)
        self.assertAlmostEqual(solo["movements"][0]["unit_cost"], 10.00001, places=6)

    # ---- P1-7 合法 0 均价不回退参考价 ----
    def test_p1_7_zero_cost_not_replaced_on_restart_or_outbound(self):
        part = self.make_part("Z0", stock=10, unit_price=50, avg_cost=0)
        self.assertEqual(part["avg_cost"], 0.0)
        reopened = WarehouseStore(self.db_path, seed=False)
        current = next(p for p in reopened.list_parts() if p["id"] == part["id"])
        self.assertEqual(current["avg_cost"], 0.0)
        out = reopened.add_movement(part["id"], {"kind": "outbound", "quantity": 3})
        self.assertEqual(out["movement"]["unit_cost"], 0.0)
        self.assertEqual(out["movement"]["amount"], 0.0)
        self.assertEqual(out["part"]["avg_cost"], 0.0)

        p2 = reopened.create_part({"code": "Z2", "name": "零成本入库", "stock": 0, "unit_price": 30})
        reopened.add_movement(p2["id"], {"kind": "inbound", "quantity": 5, "unit_cost": 0})
        self.assertEqual(next(p for p in reopened.list_parts() if p["id"] == p2["id"])["avg_cost"], 0.0)

    # ---- P1-8 显式无效库位 400，不跨库位扣货或落默认库位 ----
    def test_p1_8_invalid_explicit_location_rejected(self):
        part = self.make_part("L1", stock=10)
        server = build_server("127.0.0.1", 0, str(Path(self.temp.name) / "loc.db"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            for payload in (
                {"kind": "outbound", "quantity": 2, "location_code": "NOPE-99"},
                {"kind": "inbound", "quantity": 2, "location_id": 999999},
                {"kind": "outbound", "quantity": 2, "location": "NOPE-99"},
            ):
                status, body = self.http(port, "POST", f"/api/parts/{part['id']}/movements", payload)
                self.assertEqual(status, 400, body)
                self.assertIn("库位", body["error"])
            # 停用库位同样 400
            self.exec_sql("INSERT INTO locations(name,code,active) VALUES('停用位','OFF1',0)")
            with self.assertRaises(AppError) as ctx:
                self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 1, "location_code": "OFF1"})
            self.assertEqual(ctx.exception.status, 400)

            # 显式有效但无货的库位：不能跨库位扣 DEFAULT
            self.store.create_location({"code": "EMPTY-L", "name": "空库位"})
            status, _ = self.http(port, "POST", f"/api/parts/{part['id']}/movements", {"kind": "outbound", "quantity": 2, "location_code": "EMPTY-L"})
            self.assertEqual(status, 400)
            self.assertEqual(next(p for p in self.store.list_parts() if p["id"] == part["id"])["stock"], 10)

            # 批量入库显式无效库位不落默认库位；未传库位时允许走默认
            with self.assertRaises(AppError) as ctx2:
                self.store.receive_batch({"lines": [{"part_id": part["id"], "quantity": 2, "location_code": "GHOST"}]})
            self.assertEqual(ctx2.exception.status, 400)
            ok = self.store.receive_batch({"lines": [{"part_id": part["id"], "quantity": 2}]})
            default_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "DEFAULT")
            self.assertEqual(ok["movements"][0]["location_id"], default_id)
            with self.assertRaises(AppError):
                self.store.transfer({"part_id": part["id"], "source_location": "GHOST", "target_location": "DEFAULT", "quantity": 1})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_quarantine_release_and_stock_status_endpoints(self):
        server = build_server("127.0.0.1", 0, str(Path(self.temp.name) / "rel.db"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            store = server.warehouse_store  # type: ignore[attr-defined]
            part = store.create_part({"code": "REL-1", "name": "放行测试", "stock": 0})
            store.add_movement(part["id"], {"kind": "inbound", "quantity": 4, "status": "quarantine", "batch": "QB"})
            status, result = self.http(port, "POST", "/api/stock/release", {"code": "REL-1", "batch": "QB"})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["quantity"], 4)
            self.assertEqual(result["part"]["stock"], 4)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    # ---- P1-9 周转天数按零件真实出库计算 ----
    def test_p1_9_turnover_days_per_part(self):
        moving = self.make_part("MOV", stock=20)
        idle = self.make_part("IDL", stock=50)
        self.store.add_movement(moving["id"], {"kind": "outbound", "quantity": 10})
        reports = self.store.reports(7)
        m_row = next(r for r in reports["aging"] if r["id"] == moving["id"])
        i_row = next(r for r in reports["aging"] if r["id"] == idle["id"])
        self.assertAlmostEqual(m_row["turnover_days"], round(m_row["stock"] / (10 / 7), 4), places=3)
        self.assertEqual(m_row["stock"], 10)  # 原库存 20 出库 10 后剩 10，周转天数 = 10 / (10/7) = 7 天
        self.assertIsNone(i_row["turnover_days"])
        self.assertEqual(i_row["turnover_label"], "无周转/呆滞")
        self.assertTrue(i_row["idle"])
        self.assertIn(i_row["code"], [r["code"] for r in reports["slow_moving"]])

    # ---- P1-10 库龄只统计在库>0 明细，清零再入库重置首次入库时间 ----
    def test_p1_10_aging_ignores_cleared_rows_and_resets_received_at(self):
        part = self.make_part("AG", stock=10)
        old_ts = (date.today() - timedelta(days=200)).isoformat() + "T00:00:00Z"
        self.exec_sql("UPDATE stock_items SET received_at=? WHERE part_id=?", (old_ts, part["id"]))
        self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 10})  # 清零旧行
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 5})    # 同键再入库
        # 再塞一条 quantity=0 但 received_at 极老的明细行
        self.store.create_location({"code": "ZLOC", "name": "老库位"})
        zloc_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "ZLOC")
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'OLDZ','','','available',0,?,?)",
            (part["id"], zloc_id, old_ts, old_ts),
        )
        item = next(r for r in self.store.reports(7)["aging"] if r["id"] == part["id"])
        self.assertGreater(item["earliest_inbound_at"][:10], (date.today() - timedelta(days=2)).isoformat())


if __name__ == "__main__":
    unittest.main()
