import json
import sqlite3
import threading
import unittest
from contextlib import closing
from datetime import date, timedelta
if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection
from pathlib import Path
from tempfile import TemporaryDirectory

from server import AppError, ConflictError, WarehouseStore, build_server


class R3FixesTests(unittest.TestCase):
    def setUp(self):
        # TEMP/TMP 已指向隔离临时目录；全部使用独立临时 SQLite 库
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "r3.db"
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

    @staticmethod
    def http(server, method, path, body=None):
        conn = http_connection(server)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        conn.request(method, path, raw, {"Content-Type": "application/json"} if raw else {})
        resp = conn.getresponse()
        raw_resp = resp.read()
        parsed = json.loads(raw_resp) if resp.getheader("Content-Type", "").startswith("application/json") else raw_resp
        conn.close()
        return resp.status, parsed

    # 1. 新 P0：普通出库/损耗只能扣 available，拒绝非 available status 参数
    def test_r3_1_outbound_rejects_non_available_status(self):
        part = self.store.create_part({"code": "Q1", "name": "状态件", "stock": 5, "unit_price": 10})
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 6, "status": "quarantine", "batch": "QB"})
        default_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "DEFAULT")
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'EB','',?,'expired',3,?,?)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )

        for payload in (
            {"kind": "outbound", "quantity": 2, "status": "quarantine"},
            {"kind": "outbound", "quantity": 2, "status": "expired"},
            {"kind": "loss", "quantity": 1, "status": "quarantine"},
            {"kind": "outbound", "quantity": 1, "status": "invalid-status"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(AppError) as ctx:
                    self.store.add_movement(part["id"], payload)
                self.assertEqual(ctx.exception.status, 400)

        server = build_server("127.0.0.1", 0, str(Path(self.temp.name) / "http_status.db"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            s_part = server.warehouse_store.create_part({"code": "HQ", "name": "HTTP隔离件", "stock": 5})  # type: ignore[attr-defined]
            server.warehouse_store.add_movement(s_part["id"], {"kind": "inbound", "quantity": 6, "status": "quarantine"})  # type: ignore[attr-defined]
            status, body = self.http(server, "POST", f"/api/parts/{s_part['id']}/movements",
                                     {"kind": "outbound", "quantity": 2, "status": "quarantine"})
            self.assertEqual(status, 400, body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        dist = {(r["status"]): r["quantity"] for r in self.store.stock_distribution(part["id"])}
        self.assertEqual(dist, {"available": 5, "quarantine": 6, "expired": 3})  # 非可用库存未被扣减
        # 普通出库不传 status 仍只扣 available，隔离不动
        out = self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 2})
        self.assertEqual(out["part"]["stock"], 3)
        self.assertEqual({r["status"]: r["quantity"] for r in self.store.stock_distribution(part["id"])}, {"available": 3, "quarantine": 6, "expired": 3})
        # 非可用库存只能通过专门接口带审计变更
        rel = self.store.release_quarantine({"part_id": part["id"], "batch": "QB", "quantity": 2})
        self.assertEqual(rel["part"]["stock"], 5)
        self.assertEqual(self.store.audit(10, 0, "release")["total"], 1)

    # 2. 新 P0：盘点空批次/空序列号精确匹配，不当通配符扣到其他明细
    def test_r3_2_count_exact_empty_batch_and_serial(self):
        part = self.store.create_part({"code": "EX", "name": "精确扣减件", "stock": 0})
        batches = [
            ("", "", 10),
            ("B2", "", 20),
            ("", "SN-X", 30),
            ("B2", "SN-Y", 40),
        ]
        for b, s, q in batches:
            self.store.receive_batch({"lines": [{"part_id": part["id"], "quantity": q, "batch": b, "serial_no": s}]})

        def post_one(batch, serial, counted):
            sheet = self.store.create_count_sheet({"ref_no": f"C-{batch}-{serial}", "lines": [
                {"part_id": part["id"], "location_code": "DEFAULT", "batch": batch, "serial_no": serial}
            ]})
            self.assertEqual(sheet["lines"][0]["book_quantity"], next(q for b, s, q in self._dims_now(part["id"]) if b == batch and s == serial))
            self.store.post_count_sheet(sheet["id"], {"lines": [{"line_id": sheet["lines"][0]["id"], "counted_quantity": counted}]})

        # 空批次+空序列号实盘减到 6：只能扣 ('','') 这一行 4 件，其他行不动
        post_one("", "", 6)
        self.assertEqual(dict(((b, s), q) for b, s, q in self._dims_now(part["id"])), {("", ""): 6, ("B2", ""): 20, ("", "SN-X"): 30, ("B2", "SN-Y"): 40})
        # 非空序列号+空批次
        post_one("", "SN-X", 25)
        self.assertEqual(dict(((b, s), q) for b, s, q in self._dims_now(part["id"])), {("", ""): 6, ("B2", ""): 20, ("", "SN-X"): 25, ("B2", "SN-Y"): 40})
        # 非空批次+空序列号
        post_one("B2", "", 17)
        self.assertEqual(dict(((b, s), q) for b, s, q in self._dims_now(part["id"])), {("", ""): 6, ("B2", ""): 17, ("", "SN-X"): 25, ("B2", "SN-Y"): 40})

    def _dims_now(self, part_id):
        return [(r["batch"], r["serial_no"], r["quantity"]) for r in self.store.stock_distribution(part_id)]

    # 3. 新 P0：同维度已有 expired 行时再过期 → 合并数量、无唯一冲突、重启幂等
    def test_r3_3_expire_merge_with_existing_expired_row_and_restart(self):
        part = self.store.create_part({"code": "EXP", "name": "临期件", "stock": 4})
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        default_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "DEFAULT")
        # 同 5 元组下同时存在 expired(3) 与 available(4)（唯一键含 status 允许共存）
        self.exec_sql("DELETE FROM stock_items WHERE part_id=?", (part["id"],))
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'B1','',?,'expired',3,?,?)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'B1','',?,'available',4,?,?)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        rows = self.store.stock_distribution(part["id"])
        expired_rows = [r for r in self.rows_sql("SELECT * FROM stock_items WHERE part_id=? AND batch='B1'", (part["id"],))]
        self.assertEqual(len(expired_rows), 1)  # 合并成一行，没有 UNIQUE 冲突
        self.assertEqual(expired_rows[0]["status"], "expired")
        self.assertEqual(expired_rows[0]["quantity"], 7)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "expired")
        self.assertEqual(self.store.list_parts()[0]["stock"], 0)
        self.assertGreaterEqual(self.store.audit(10, 0, "expire")["total"], 1)

        # 再造一组碰撞，直接走启动路径（重启 WarehouseStore）验证启动迁移与刷新也不崩且幂等
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'B2','',?,'expired',2,?,?)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        self.exec_sql(
            "INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at) VALUES(?,?,'B2','',?,'available',5,?,?)",
            (part["id"], default_id, yesterday, yesterday, yesterday),
        )
        reopened = WarehouseStore(self.db_path, seed=False)
        self.assertEqual(len(reopened.list_parts()), 1)
        b2 = self.rows_sql("SELECT * FROM stock_items WHERE part_id=? AND batch='B2'", (part["id"],))
        self.assertEqual([(r["status"], r["quantity"]) for r in b2], [("expired", 7)])
        WarehouseStore(self.db_path, seed=False)  # 再启动一次幂等
        b1_again = self.rows_sql("SELECT * FROM stock_items WHERE part_id=? ORDER BY batch", (part["id"],))
        self.assertEqual([(r["batch"], r["quantity"], r["status"]) for r in b1_again], [("B1", 7, "expired"), ("B2", 7, "expired")])

    # 4 & 5. P1-5 / 迁移：真实旧版 v5.0 表结构迁移保留 stock_items.id，旧草稿作废版本绑定并按真实库存重算账面
    def _create_legacy_v5(self):
        path = Path(self.temp.name) / "real-v5.db"
        conn = sqlite3.connect(path)
        try:
            # 按 1fa71d3（v5.0.0）真实 DDL 建库：stock_items 无 status 唯一键/unit_cost，count_lines 为旧四元组唯一键且无 serial_no/expiry_date/status/part_version
            conn.executescript("""
            CREATE TABLE schema_version (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, updated_at TEXT NOT NULL);
            INSERT INTO schema_version VALUES(1, 5, '2026-12-28T00:00:00Z');
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES('data_version','42'), ('database_epoch','3');
            CREATE TABLE parts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                spec TEXT NOT NULL DEFAULT '', warehouse TEXT NOT NULL DEFAULT '主仓', batch TEXT NOT NULL DEFAULT '',
                stock INTEGER NOT NULL DEFAULT 0 CHECK(stock >= 0), safe_stock INTEGER NOT NULL DEFAULT 0 CHECK(safe_stock >= 0),
                inbound INTEGER NOT NULL DEFAULT 0 CHECK(inbound >= 0), outbound INTEGER NOT NULL DEFAULT 0 CHECK(outbound >= 0),
                loss INTEGER NOT NULL DEFAULT 0 CHECK(loss >= 0), loss_reason TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '件', unit_price REAL NOT NULL DEFAULT 0, avg_cost REAL NOT NULL DEFAULT 0,
                min_stock INTEGER NOT NULL DEFAULT 0 CHECK(min_stock >= 0), supplier TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)));
            CREATE TABLE locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, code TEXT NOT NULL UNIQUE,
                parent_id INTEGER REFERENCES locations(id), location_type TEXT NOT NULL DEFAULT 'bin',
                note TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)));
            CREATE TABLE stock_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
                location_id INTEGER NOT NULL REFERENCES locations(id), batch TEXT NOT NULL DEFAULT '',
                serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available','quarantine','expired')),
                quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0), updated_at TEXT NOT NULL,
                received_at TEXT NOT NULL DEFAULT '',
                UNIQUE(part_id, location_id, batch, serial_no, expiry_date));
            CREATE TABLE movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
                kind TEXT NOT NULL CHECK(kind IN ('inbound','outbound','loss','transfer','adjustment','reversal')),
                quantity INTEGER NOT NULL CHECK(quantity > 0), reason TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
                operator TEXT NOT NULL, request_id TEXT UNIQUE, version INTEGER NOT NULL, created_at TEXT NOT NULL,
                location_id INTEGER REFERENCES locations(id), target_location_id INTEGER REFERENCES locations(id),
                batch TEXT NOT NULL DEFAULT '', serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
                unit_cost REAL NOT NULL DEFAULT 0, amount REAL NOT NULL DEFAULT 0, ref_no TEXT NOT NULL DEFAULT '');
            CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id INTEGER, payload TEXT NOT NULL, operator TEXT NOT NULL, version INTEGER NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE watch_list (part_id INTEGER PRIMARY KEY REFERENCES parts(id), created_at TEXT NOT NULL);
            CREATE TABLE external_sources (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL DEFAULT '', table_name TEXT NOT NULL DEFAULT '', query TEXT NOT NULL DEFAULT '', mapping TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE count_sheets (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ref_no TEXT NOT NULL UNIQUE, scope TEXT NOT NULL DEFAULT 'all',
                location_id INTEGER REFERENCES locations(id), status TEXT NOT NULL DEFAULT 'draft',
                snapshot_version INTEGER NOT NULL, snapshot_at TEXT NOT NULL, posted_at TEXT NOT NULL DEFAULT '',
                reversed_at TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
            CREATE TABLE count_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT, sheet_id INTEGER NOT NULL REFERENCES count_sheets(id),
                part_id INTEGER NOT NULL REFERENCES parts(id), location_id INTEGER NOT NULL REFERENCES locations(id),
                batch TEXT NOT NULL DEFAULT '', book_quantity INTEGER NOT NULL DEFAULT 0,
                counted_quantity INTEGER, difference INTEGER, posted_quantity INTEGER NOT NULL DEFAULT 0,
                UNIQUE(sheet_id, part_id, location_id, batch));

            INSERT INTO parts(id,code,name,stock,unit_price,avg_cost,version,location,created_at,updated_at)
                VALUES(1,'OLD-P','旧零件',15,10,10,7,'DEFAULT','2026-12-01','2026-12-01');
            INSERT INTO locations(id,name,code,location_type) VALUES(1,'默认库位','DEFAULT','default'),(2,'二号位','R2','bin');
            INSERT INTO stock_items(id,part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at)
                VALUES(101,1,1,'B1','','','available',10,'2026-12-01','2026-12-01'),
                      (250,1,1,'B2','','','available',5,'2026-12-01','2026-12-01');
            INSERT INTO count_sheets(id,ref_no,scope,status,snapshot_version,snapshot_at,operator)
                VALUES(11,'OLD-DRAFT','all','draft',3,'2026-12-01','old');
            INSERT INTO count_lines(id,sheet_id,part_id,location_id,batch,book_quantity)
                VALUES(501,11,1,1,'B1',999),(777,11,1,1,'B2',1);
            """)
            conn.commit()
        finally:
            conn.close()
        return path

    def test_r3_4_real_legacy_v5_schema_migration_preserves_ids_and_invalidates_draft(self):
        path = self._create_legacy_v5()
        store = WarehouseStore(path, seed=False)
        self._assert_movement_keys(store)
        stock_rows = self._query_rows(path, "SELECT id,batch,quantity FROM stock_items ORDER BY id")
        self.assertEqual([(r["id"], r["batch"], r["quantity"]) for r in stock_rows], [(101, "B1", 10), (250, "B2", 5)])
        sheet = store.get_count_sheet(11)
        self.assertEqual(sheet["status"], "needs_recount")  # 明确标记需重新盘点
        lines = {l["id"]: l for l in sheet["lines"]}
        self.assertEqual(set(lines), {501, 777})  # 明细 id 也保留
        self.assertEqual(lines[501]["book_quantity"], 10)  # 账面量按真实库存重算（原 999 作废）
        self.assertEqual(lines[777]["book_quantity"], 5)
        self.assertTrue(all(l["part_version"] == -1 for l in lines.values()))  # 不套用当前 parts.version=7

        # 直接过账拒绝（409）；即使有人把状态改回 draft，版本绑定 -1 仍然拦截 409，绝不静默按错数过账
        with self.assertRaises(ConflictError) as ctx1:
            store.post_count_sheet(11, {"lines": [{"line_id": 501, "counted_quantity": 10}, {"line_id": 777, "counted_quantity": 5}]})
        self.assertEqual(ctx1.exception.status, 409)
        self._exec_on(path, "UPDATE count_sheets SET status='draft' WHERE id=11")
        with self.assertRaises(ConflictError):
            store.post_count_sheet(11, {"lines": [{"line_id": 501, "counted_quantity": 10}, {"line_id": 777, "counted_quantity": 5}]})
        self.assertEqual(next(p for p in store.list_parts() if p["id"] == 1)["stock"], 15)

        # 新建库存明细 id 不与保留的旧 id 冲突且大于历史最大值
        added = store.add_movement(1, {"kind": "inbound", "quantity": 1, "batch": "B3"})
        self.assertIsNotNone(added)
        new_row = [r for r in self._query_rows(path, "SELECT id FROM stock_items WHERE batch='B3'")][0]
        self.assertGreater(new_row["id"], 250)
        reopened = WarehouseStore(path, seed=False)  # 二次启动幂等，id 不重排
        self._assert_movement_inbound(reopened, 1)

    def _assert_movement_keys(self, store):
        with store.connect() as conn:
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='movement_items'").fetchone()[0]
            self.assertNotIn("movements_v50", ddl.lower())
            keys = conn.execute("PRAGMA foreign_key_list(movement_items)")
            self.assertEqual([(r["table"], r["to"]) for r in keys if r["from"] == "movement_id"],
                             [("movements", "id")])
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def _assert_movement_inbound(self, store, part_id):
        result = store.add_movement(part_id, {"kind": "inbound", "quantity": 1, "batch": "AFTER"})
        movement_id = result["movement"]["id"]
        with store.connect() as conn:
            rows = conn.execute("""SELECT m.id, m.part_id, m.kind, m.quantity, i.movement_id, i.direction, i.quantity
                                   FROM movements m JOIN movement_items i ON i.movement_id=m.id
                                   WHERE m.id=? AND i.batch='AFTER'""", (movement_id,))
            self.assertEqual([tuple(r) for r in rows], [(movement_id, part_id, "inbound", 1, movement_id, "in", 1)])
        self._assert_movement_keys(store)

    def test_movement_items_migration_preserves_history(self):
        path = self._create_legacy_v5()
        with closing(sqlite3.connect(path)) as conn, conn:
            # 模拟已创建新明细表，但父表仍是 v5.0 的库。历史 ID 不连续，一笔流水可对应多行。
            WarehouseStore._create_v5_schema(conn)
            conn.executescript("""
                INSERT INTO movements(id,part_id,kind,quantity,operator,version,created_at,batch,unit_cost,amount)
                    VALUES(17,1,'inbound',10,'old',6,'2026-12-01','B1',10,100),
                          (91,1,'inbound',5,'old',7,'2026-12-02','B2',10,50);
                INSERT INTO movement_items(id,movement_id,direction,stock_item_id,location_id,batch,quantity,unit_cost)
                    VALUES(42,17,'in',101,1,'B1',4,10), (75,17,'in',101,1,'B1',6,10),
                          (108,91,'in',250,1,'B2',5,10);
                CREATE INDEX idx_history_batch ON movements(batch);
                UPDATE sqlite_sequence SET seq=150 WHERE name='movements';
            """)
        movements = self._query_rows(path, "SELECT * FROM movements ORDER BY id")
        items = self._query_rows(path, "SELECT * FROM movement_items ORDER BY id")
        self.assertEqual([(r["id"], r["quantity"]) for r in movements], [(17, 10), (91, 5)])
        self.assertEqual([(r["id"], r["movement_id"], r["quantity"]) for r in items],
                         [(42, 17, 4), (75, 17, 6), (108, 91, 5)])
        for _ in range(2):
            store = WarehouseStore(path, seed=False)
            self._assert_movement_keys(store)
            self.assertEqual(self._query_rows(path, "SELECT * FROM movements ORDER BY id"),
                             [dict(r, line_freight=0, line_cost=0) for r in movements])
            self.assertEqual(self._query_rows(path, "SELECT * FROM movement_items ORDER BY id"), items)
            self.assertIn("idx_history_batch", [r["name"] for r in self._query_rows(path, "PRAGMA index_list(movements)")])
        self._assert_movement_inbound(store, 1)
        self.assertEqual(self._query_rows(path, "SELECT id FROM movements WHERE batch='AFTER'"), [{"id": 151}])

    def _simulate_old_movement_rename(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("PRAGMA legacy_alter_table=OFF")
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='movements'").fetchone()[0]
            conn.execute("CREATE TABLE movement_links(ref INTEGER REFERENCES movements(id))")
            conn.execute("INSERT INTO movement_links SELECT id FROM movements")
            conn.execute("ALTER TABLE movements RENAME TO movements_v50")
            conn.execute(ddl)
            conn.execute("INSERT INTO movements SELECT * FROM movements_v50")
        self.assertEqual([r["table"] for r in self.rows_sql("PRAGMA foreign_key_list(movement_items)")
                          if r["from"] == "movement_id"], ["movements_v50"])

    def test_movement_items_repairs_dangling_v50_foreign_keys(self):
        part = self.store.create_part({"code": "FK", "name": "旧流水"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 6})
        items = self.rows_sql("SELECT * FROM movement_items")
        self._simulate_old_movement_rename()
        self.exec_sql("DROP TABLE movements_v50")
        # 新版库中也可能同时存在正常引用正式表名的对象。
        self.exec_sql("CREATE VIEW movement_summary AS SELECT id,quantity FROM movements")
        self.exec_sql("CREATE TABLE movement_notes(ref INTEGER REFERENCES movements(id))")
        self.exec_sql("""CREATE TRIGGER note_inbound AFTER INSERT ON movement_items BEGIN
                         INSERT INTO movement_notes SELECT id FROM movements WHERE id=NEW.movement_id; END""")
        self.assertEqual({r["table"] for r in self.rows_sql("PRAGMA foreign_key_check")},
                         {"movement_items", "movement_links"})

        repaired = WarehouseStore(self.db_path, seed=False)
        self._assert_movement_keys(repaired)
        self.assertEqual([r["table"] for r in self.rows_sql("PRAGMA foreign_key_list(movement_links)")], ["movements"])
        self.assertEqual(self.rows_sql("SELECT * FROM movement_items"), items)
        backups = list(self.db_path.parent.glob("r3.db.bak-v5.1-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual({r["parent"] for r in self._query_rows(backups[0], "PRAGMA foreign_key_check")},
                         {"movements_v50"})
        epoch = repaired.epoch()
        reopened = WarehouseStore(self.db_path, seed=False)
        self.assertEqual(reopened.epoch(), epoch)
        self.assertEqual(list(self.db_path.parent.glob("r3.db.bak-v5.1-*")), backups)
        self._assert_movement_inbound(reopened, part["id"])
        self.assertEqual(self.rows_sql("SELECT quantity FROM movement_summary ORDER BY id"),
                         [{"quantity": 6}, {"quantity": 1}])
        self.assertEqual(self.rows_sql("SELECT ref FROM movement_notes"), [{"ref": 2}])

    def test_movement_items_repairs_empty_dangling_fk(self):
        part = self.store.create_part({"code": "EMPTY", "name": "空流水"})
        self._simulate_old_movement_rename()
        self.exec_sql("DROP TABLE movements_v50")
        self.assertEqual(self.rows_sql("PRAGMA foreign_key_check"), [])  # 没有明细时，行级检查发现不了坏引用
        self._assert_movement_inbound(WarehouseStore(self.db_path, seed=False), part["id"])

    def test_movement_items_recovers_partial_v50_copy(self):
        part = self.store.create_part({"code": "COPY", "name": "未完成复制"})
        for qty in (3, 7):
            self.store.add_movement(part["id"], {"kind": "inbound", "quantity": qty})
        original = self.rows_sql("SELECT * FROM movements ORDER BY id")
        self._simulate_old_movement_rename()
        self.exec_sql("DELETE FROM movements WHERE quantity=7")
        self.assertEqual(len(self.rows_sql("SELECT * FROM movements")), 1)
        for _ in range(2):
            store = WarehouseStore(self.db_path, seed=False)
            self._assert_movement_keys(store)
            self.assertEqual(self.rows_sql("SELECT * FROM movements ORDER BY id"), original)
            self.assertEqual(self.rows_sql("SELECT name FROM sqlite_master WHERE name IN ('movements_v50','movements_new')"), [])
        self._assert_movement_inbound(store, part["id"])

    def test_movement_items_conflicting_v50_copy_rolls_back(self):
        part = self.store.create_part({"code": "DUP", "name": "冲突流水"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 3})
        self._simulate_old_movement_rename()
        self.exec_sql("UPDATE movements SET quantity=7")
        with self.assertRaises(sqlite3.IntegrityError):
            WarehouseStore(self.db_path, seed=False)
        self.assertEqual(self.rows_sql("SELECT quantity FROM movements"), [{"quantity": 7}])
        self.assertEqual(self.rows_sql("SELECT quantity FROM movements_v50"), [{"quantity": 3}])
        self.assertEqual(self.rows_sql("SELECT name FROM sqlite_master WHERE name='movements_new'"), [])

    def test_movement_items_missing_parent_rolls_back_fk_repair(self):
        part = self.store.create_part({"code": "GAP", "name": "缺失主记录"})
        self.store.add_movement(part["id"], {"kind": "inbound", "quantity": 5})
        self._simulate_old_movement_rename()
        self.exec_sql("DROP TABLE movements_v50")
        self.exec_sql("DELETE FROM movements")
        # 无法恢复父行时，不能通过删明细或伪造流水来让检查通过。
        with self.assertRaisesRegex(sqlite3.IntegrityError, "流水迁移后外键检查失败"):
            WarehouseStore(self.db_path, seed=False)
        self.assertEqual(self.rows_sql("SELECT id FROM movements"), [])
        self.assertEqual(self.rows_sql("SELECT movement_id,quantity FROM movement_items"),
                         [{"movement_id": 1, "quantity": 5}])
        self.assertEqual({r["parent"] for r in self.rows_sql("PRAGMA foreign_key_check")}, {"movements_v50"})

    @staticmethod
    def _query_rows(path, sql):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql).fetchall()]
        finally:
            conn.close()

    @staticmethod
    def _exec_on(path, sql):
        conn = sqlite3.connect(path)
        try:
            conn.execute(sql)
            conn.commit()
        finally:
            conn.close()

    # 6. 部分修复 P1-8：receive_batch 整单/单行统一支持 location_id、location_code、location 并强制校验 400
    def test_r3_6_receive_batch_all_location_keys_and_validation(self):
        part = self.store.create_part({"code": "RL", "name": "库位入库件", "stock": 0})
        loc_a = self.store.create_location({"code": "WA", "name": "A位"})
        loc_b = self.store.create_location({"code": "WB", "name": "B位"})
        self.exec_sql("INSERT INTO locations(name,code,active) VALUES('停用库位','WD',0)")

        # 整单分别传 location_id、location_code、location
        r1 = self.store.receive_batch({"location_id": loc_a["id"], "lines": [{"part_id": part["id"], "quantity": 2}]})
        r2 = self.store.receive_batch({"location_code": "WB", "lines": [{"part_id": part["id"], "quantity": 3}]})
        r3 = self.store.receive_batch({"location": "WA", "lines": [{"part_id": part["id"], "quantity": 4}]})
        self.assertEqual(r1["movements"][0]["location_id"], loc_a["id"])
        self.assertEqual(r2["movements"][0]["location_id"], loc_b["id"])
        self.assertEqual(r3["movements"][0]["location_id"], loc_a["id"])
        # 单行 location_code 覆盖整单 location_id
        r4 = self.store.receive_batch({"location_id": loc_a["id"], "lines": [{"part_id": part["id"], "quantity": 1, "location_code": "WB"}]})
        self.assertEqual(r4["movements"][0]["location_id"], loc_b["id"])

        bad_payloads = [
            {"location_id": 999999, "lines": [{"part_id": part["id"], "quantity": 1}]},
            {"location_code": "NO-SUCH-CODE", "lines": [{"part_id": part["id"], "quantity": 1}]},
            {"location": "NO-SUCH-LOC", "lines": [{"part_id": part["id"], "quantity": 1}]},
            {"location_id": 99999, "lines": [{"part_id": part["id"], "quantity": 1, "location_id": loc_a["id"]}]},
            {"location_id": 3, "lines": [{"part_id": part["id"], "quantity": 1, "location_code": "WD"}]},
        ]
        default_id = next(l["id"] for l in self.store.list_locations() if l["code"] == "DEFAULT")
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(AppError) as ctx:
                    self.store.receive_batch(payload)
                self.assertEqual(ctx.exception.status, 400)

        # HTTP 整单 location_code 与无效 location_id 一致生效
        server = build_server("127.0.0.1", 0, str(Path(self.temp.name) / "recv_http.db"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            s_part = server.warehouse_store.create_part({"code": "HRL", "name": "H", "stock": 0})  # type: ignore[attr-defined]
            _, hloc = self.http(server, "POST", "/api/locations", {"code": "WA", "name": "A位"})
            status, ok = self.http(server, "POST", "/api/inbound/batch", {"location_code": "WA", "lines": [{"part_id": s_part["id"], "quantity": 2}]})
            self.assertEqual(status, 201, ok)
            self.assertEqual(ok["movements"][0]["location_id"], hloc["id"])
            status, ok2 = self.http(server, "POST", "/api/inbound/batch", {"location_id": hloc["id"], "lines": [{"part_id": s_part["id"], "quantity": 1}]})
            self.assertEqual(status, 201, ok2)
            self.assertEqual(ok2["movements"][0]["location_id"], hloc["id"])
            status, err = self.http(server, "POST", "/api/inbound/batch", {"location_id": 987654, "lines": [{"part_id": s_part["id"], "quantity": 2}]})
            self.assertEqual(status, 400, err)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertTrue(default_id > 0)

    # 7. 部分修复 P1-10：调拨继承原 received_at（库龄连续）与成本
    def test_r3_7_transfer_preserves_received_at_and_unit_cost(self):
        part = self.store.create_part({"code": "AGE", "name": "库龄调拨件", "stock": 0, "unit_price": 99})
        loc_src = self.store.create_location({"code": "SRC-A", "name": "源位"})
        loc_dst = self.store.create_location({"code": "DST-A", "name": "目标位"})
        exp = (date.today() + timedelta(days=20)).isoformat()
        self.store.receive_batch({"location_id": loc_src["id"], "lines": [
            {"part_id": part["id"], "quantity": 10, "unit_cost": 7.5, "batch": "B-AGE", "serial_no": "S-AGE", "expiry_date": exp}
        ]})
        old_ts = (date.today() - timedelta(days=45)).isoformat() + "T08:00:00Z"
        self.exec_sql("UPDATE stock_items SET received_at=? WHERE batch='B-AGE'", (old_ts,))
        src_before = self.rows_sql("SELECT received_at,unit_cost FROM stock_items WHERE batch='B-AGE'")[0]
        self.assertEqual(src_before["received_at"], old_ts)
        self.assertEqual(src_before["unit_cost"], 7.5)

        self.store.transfer({"part_id": part["id"], "source_location": "SRC-A", "target_location": "DST-A", "quantity": 4})
        dst_row = next(r for r in self.rows_sql("SELECT * FROM stock_items WHERE location_id=?", (loc_dst["id"],)) if r["batch"] == "B-AGE")
        self.assertEqual(dst_row["received_at"], old_ts)  # 库龄连续，未重置为当前时间
        self.assertEqual(dst_row["unit_cost"], 7.5)
        self.assertEqual(dst_row["expiry_date"], exp)
        self.assertEqual(dst_row["serial_no"], "S-AGE")

        # 剩余全量转入目标已有同键行：合并后仍保留最早的 received_at 与成本
        self.store.transfer({"part_id": part["id"], "source_location": "SRC-A", "target_location": "DST-A", "quantity": 6})
        merged = [r for r in self.rows_sql("SELECT * FROM stock_items WHERE location_id=? AND batch='B-AGE'", (loc_dst["id"],))]
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["quantity"], 10)
        self.assertEqual(merged[0]["received_at"], old_ts)
        self.assertEqual(merged[0]["unit_cost"], 7.5)
        # 库龄分布应落入 31-90 天桶而非 0-30 天新入库桶
        aging = self.store.analytics(30)["aging"]["buckets"]
        b_31 = next(b for b in aging if b["key"] == "31-90")
        self.assertGreaterEqual(b_31["quantity"], 10)


if __name__ == "__main__":
    unittest.main()
