"""复审 R2 的业务反例。仅使用临时库和本机 HTTP 夹具。"""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from server import AppError, ConflictError, WarehouseStore, build_server

if __package__:
    from . import http_fixture
else:
    import http_fixture


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "review.db"
        self.store = WarehouseStore(self.db, seed=False)

    def query(self, sql, *args):
        with self.store.connect() as conn:
            return [tuple(row) for row in conn.execute(sql, args)]

    def part(self, code="X", **fields):
        return self.store.create_part(dict(code=code, name=code, **fields))["id"]

    def move(self, part, quantity, kind="inbound", **fields):
        return self.store.add_movement(part, dict(kind=kind, quantity=quantity, **fields))

    def two_serials(self):
        part = self.part(stock=1, batch="a", serial_no="A", expiry_date="2090-01-01", avg_cost=10)
        self.move(part, 1, batch="b", serial_no="B", expiry_date="2091-01-01", unit_cost=30)
        return self.store.create_loan(dict(part_id=part, borrower="甲", quantity=2))["loan"]

    def test_return_serial_reverse_location_expiry(self):
        loan = self.two_serials()
        target = self.store.create_location({"code": "L", "name": "归还位"})["id"]
        with patch.object(self.store, "_today", return_value="2090-01-02"):
            result = self.store.return_loan(loan["id"], dict(serial_no="B", location_id=target, quantity=1))
            self.assertEqual(self.query("SELECT serial_no,quantity,status,location_id,unit_cost FROM stock_items WHERE quantity>0"),
                             [("B", 1, "available", target, 30)])
            items = self.store.get_loan(loan["id"])["items"]
            self.assertEqual([(i["serial_no"], i["returned_quantity"]) for i in items], [("A", 0), ("B", 1)])
            self.assertEqual(result["items"][0]["loan_item_id"], items[1]["id"])
            self.assertEqual(self.query("""SELECT m.kind,i.direction,i.serial_no,s.quantity,i.unit_cost
                FROM movement_items i JOIN movements m ON m.id=i.movement_id
                JOIN stock_items s ON s.id=i.stock_item_id WHERE i.loan_item_id=? ORDER BY i.id""", items[1]["id"]),
                [("loan", "out", "B", 0, 30), ("return", "in", "B", 1, 30)])
            last = self.store.return_loan(loan["id"], {"loan_item_id": items[0]["id"]})
        self.assertEqual((last["part"]["stock"], last["loan"]["status"]), (1, "returned"))
        self.assertEqual(self.query("SELECT serial_no, status FROM stock_items WHERE quantity>0 ORDER BY serial_no"),
                         [("A", "expired"), ("B", "available")])
        self.assertEqual(self.query("PRAGMA foreign_key_check"), [])

    def test_return_wrong_slice_rollback(self):
        loan = self.two_serials()
        first, second = [r[0] for r in self.query("SELECT id FROM loan_items ORDER BY id")]
        version = self.store.current_version()
        for fields in (dict(loan_item_id=first, serial_no="B"), dict(serial_no="C"), dict(batch="b", serial_no="A"),
                       dict(expiry_date="2091-01-01", serial_no="A"), dict(loan_item_id=second, quantity=2)):
            with self.subTest(fields=fields), self.assertRaises(ConflictError):
                self.store.return_loan(loan["id"], {"quantity": 1, **fields})
        self.assertEqual(self.store.current_version(), version)
        self.assertEqual(self.query("SELECT returned_quantity FROM loan_items ORDER BY id"), [(0,), (0,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM movements WHERE kind='return'"), [(0,)])
        result = self.store.return_loan(loan["id"], {"loan_item_id": second})
        self.assertEqual((result["loan"]["remaining"], result["items"][0]["serial_no"]), (1, "B"))
        with self.assertRaises(ConflictError):
            self.store.return_loan(loan["id"], {"serial_no": "B"})

    def test_outbound_loan_return_book_value(self):
        part = self.part()
        for batch, cost in zip("ABC", (10, 30, 50)):
            self.move(part, 1, batch=batch, unit_cost=cost)
        out = self.move(part, 1, "outbound", batch="A")
        self.assertEqual((out["movement"]["amount"], out["part"]["stock"] * out["part"]["avg_cost"]), (30, 60))
        loan = self.store.create_loan(dict(part_id=part, quantity=1, batch="B", borrower="甲"))
        returned = self.store.return_loan(loan["loan"]["id"])["part"]
        self.assertEqual((returned["stock"], returned["avg_cost"], returned["stock"] * returned["avg_cost"]), (2, 30, 60))
        self.assertEqual(loan["part"]["stock"] * loan["part"]["avg_cost"] + loan["movement"]["amount"], 60)
        self.assertEqual(self.query("SELECT kind,amount FROM movements WHERE kind IN ('loan','return') ORDER BY id"),
                         [("loan", 30), ("return", 30)])

    def test_return_ambiguous_batch_and_legacy_quantity(self):
        part = self.part(stock=1, batch="same", serial_no="A")
        self.move(part, 1, batch="same", serial_no="B")
        loan = self.store.create_loan(dict(part_id=part, quantity=2, borrower="甲"))["loan"]
        with self.assertRaises(ConflictError):
            self.store.return_loan(loan["id"], {"batch": "same", "quantity": 1})
        result = self.store.return_loan(loan["id"], {"quantity": 1})
        first = loan["items"][0]
        self.assertEqual((result["items"][0]["loan_item_id"], result["items"][0]["serial_no"]), (first["id"], "A"))
        self.assertEqual(self.query("SELECT serial_no,returned_quantity FROM loan_items ORDER BY id"), [("A", 1), ("B", 0)])
        self.assertEqual(self.store.audit(action="return")["items"][0]["payload"]["items"][0]["loan_item_id"], first["id"])

    def test_legacy_loan_upgrade_keeps_ids_and_cost(self):
        loan = self.two_serials()
        # 在临时库模拟升级前的借单和流水结构，历史借出按实物单价入账。
        self.query("ALTER TABLE movement_items DROP COLUMN loan_item_id")
        self.query("ALTER TABLE loan_items DROP COLUMN book_unit_cost")
        old = self.query("SELECT id,loan_id,serial_no,quantity,unit_cost FROM loan_items ORDER BY id")
        history = self.query("SELECT id,movement_id,serial_no,stock_item_id FROM movement_items ORDER BY id")
        for _ in range(2):
            self.store = WarehouseStore(self.db, seed=False)
            self.assertEqual(self.query("SELECT id,loan_id,serial_no,quantity,unit_cost FROM loan_items ORDER BY id"), old)
            self.assertEqual(self.query("SELECT id,movement_id,serial_no,stock_item_id FROM movement_items ORDER BY id"), history)
        backups = list(self.db.parent.glob("review.db.bak-*"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertNotIn("book_unit_cost", [r[1] for r in backup.execute("PRAGMA table_info(loan_items)")])
            self.assertEqual(backup.execute("SELECT id,loan_id,serial_no,quantity,unit_cost FROM loan_items ORDER BY id").fetchall(), old)
        self.assertEqual([r[2:5] for r in self.query("PRAGMA foreign_key_list(movement_items)") if r[3] == "loan_item_id"],
                         [("loan_items", "loan_item_id", "id")])
        result = self.store.return_loan(loan["id"], {"loan_item_id": old[1][0]})
        self.assertEqual((result["part"]["stock"], result["part"]["avg_cost"]), (1, 30))
        self.assertEqual(self.query("SELECT amount,serial_no FROM movements WHERE kind='return'"), [(30, "B")])
        self.assertEqual(self.query("PRAGMA foreign_key_check"), [])

    def test_return_frozen_book_cost_after_reprice(self):
        loan = self.two_serials()
        self.move(loan["part_id"], 1, batch="c", unit_cost=80)
        self.store = WarehouseStore(self.db, seed=False)
        first = self.store.return_loan(loan["id"], {"quantity": 1})
        self.assertEqual((first["part"]["avg_cost"], first["items"][0]["unit_cost"]), (50, 10))
        last = self.store.return_loan(loan["id"])
        self.assertEqual(last["part"]["stock"] * last["part"]["avg_cost"], 120)
        self.assertEqual(self.query("SELECT amount FROM movements WHERE kind='return' ORDER BY id"), [(20,), (20,)])

    def test_csv_stock_dimensions_and_metadata(self):
        header = "code,name,stock,status,expiry_date,serial_no,unit_price\n"
        result = self.store.import_parts_csv(header + "X,X,9,quarantine,2020-01-01,S,2.675\n")
        self.assertEqual((result["created"], result["initial"], self.query("SELECT stock FROM parts")), (1, 0, [(0,)]))
        self.assertEqual([(w["line"], w["code"]) for w in result["warnings"]], [(2, "X")])
        self.assertEqual(self.query("SELECT id FROM stock_items"), [])
        result = self.store.import_parts_csv(header + "Q,Q,9,quarantine,2020-01-01,S,2.675\n"
                                             "E,E,2,available,2020-01-01,T,1\n", apply_stock=True)
        self.assertEqual((result["initial"], result["errors"]), (2, []))
        self.assertEqual(self.query("""SELECT p.code,p.stock,s.quantity,s.status,s.expiry_date,s.serial_no,p.unit_price
                                    FROM parts p JOIN stock_items s ON s.part_id=p.id ORDER BY p.code"""),
                         [("E", 0, 2, "expired", "2020-01-01", "T", 1), ("Q", 0, 9, "quarantine", "2020-01-01", "S", 2.68)])

    def test_csv_bad_dimensions_and_existing_row_atomicity(self):
        self.part(stock=1)
        result = self.store.import_parts_csv('编码,名称,库存,库存状态,效期,序列号\nA,"跨\n行",3,available,2026-2-01,A\n'
                                             'B,B,8,unknown,,B\nX,改名,7,quarantine,,X\nC,C,1,quarantine,,C\n', apply_stock=True)
        self.assertEqual([(e["line"], e["line_end"]) for e in result["errors"]], [(2, 3), (4, 4), (5, 5)])
        self.assertEqual(result["total"], 4)
        self.assertEqual((result["created"], result["updated"], result["adjusted"]), (1, 0, 0))
        self.assertEqual(self.query("SELECT name,stock FROM parts ORDER BY code"), [("C", 0), ("X", 1)])
        with self.assertRaisesRegex(AppError, "字段冲突"):
            self.store.import_parts_csv("code,status,库存状态\nQ,available,quarantine\n", apply_stock=True)

    def test_backfill_nonnegative_micro_amounts(self):
        for code, known, count, qty in (("A", 30000, 1, 30000), ("B", 3999999, 4, 1000000)):
            part = self.part(code, stock=1, avg_cost=1, batch="K")
            self.query("UPDATE stock_items SET unit_cost=? WHERE part_id=?", known, part)
            for i in range(count):
                self.query("""INSERT INTO stock_items(part_id,location_id,batch,serial_no,quantity,unit_cost,updated_at,received_at)
                              SELECT part_id,location_id,?,?,?,NULL,updated_at,received_at FROM stock_items
                              WHERE part_id=? AND batch='K'""", str(i), f"S{i}", qty, part)
        ids = self.query("SELECT id,serial_no FROM stock_items ORDER BY id")
        for _ in range(2):
            self.store = WarehouseStore(self.db, seed=False)
            self.assertEqual(self.query("SELECT id,serial_no FROM stock_items ORDER BY id"), ids)
            for code, target in (("A", 30001), ("B", 4000001)):
                with self.subTest(code=code):
                    rows = self.query("SELECT quantity,unit_cost FROM stock_items s JOIN parts p ON p.id=s.part_id WHERE p.code=?", code)
                    self.assertGreaterEqual(min(cost for _, cost in rows), 0)
                    value = sum(q * Decimal(str(cost)) for q, cost in rows)
                    self.assertEqual(value.quantize(Decimal("0.000001")), target)
        self.assertEqual(self.query("SELECT unit_cost FROM stock_items WHERE batch='K' ORDER BY id"), [(30000,), (3999999,)])

    def test_backfill_value_mismatch_rolls_back(self):
        self.part(stock=3, avg_cost=10)
        self.query("UPDATE stock_items SET unit_cost=NULL")
        self.query("""CREATE TRIGGER wrong_cost AFTER UPDATE OF unit_cost ON stock_items WHEN OLD.unit_cost IS NULL
                      BEGIN UPDATE stock_items SET unit_cost=1 WHERE id=NEW.id; END""")
        with self.assertRaisesRegex(ConflictError, "人工核对"):
            WarehouseStore(self.db, seed=False)
        self.assertEqual(self.query("SELECT quantity,unit_cost FROM stock_items"), [(3, None)])
        self.assertEqual(self.query("SELECT stock,avg_cost FROM parts"), [(3, 10)])

    def test_conflicting_count_releases_delete(self):
        part = self.part(stock=1)
        stale = self.store.create_count_sheet({})
        self.move(part, 1, "outbound")
        with self.assertRaises(ConflictError):
            self.store.post_count_sheet(stale["id"])
        fresh = self.store.create_count_sheet({})
        self.store.post_count_sheet(fresh["id"], {"lines": [{"line_id": fresh["lines"][0]["id"], "counted_quantity": 0}]})
        self.assertTrue(self.store.delete_part(part, require_empty=True)["deleted"])
        self.assertEqual(self.query("SELECT status FROM count_sheets ORDER BY id"), [("needs_recount",), ("posted",)])
        self.assertEqual(self.query("SELECT book_quantity,counted_quantity FROM count_lines WHERE sheet_id=?", stale["id"]), [(1, None)])
        self.assertEqual(self.query("SELECT entity_id FROM audit_logs WHERE action='needs_recount'"), [(stale["id"],)])

    def test_expiry_conflict_same_commit(self):
        for entry in ("post_count_sheet", "generate_count_adjustment"):
            with self.subTest(entry=entry):
                part = self.part(entry, stock=2, expiry_date="2090-01-01", batch=entry)
                sheet = self.store.create_count_sheet({"batch": entry})
                snapshot = sheet["lines"][0]["part_version"]
                with patch.object(self.store, "_today", return_value="2090-01-02"), self.assertRaises(ConflictError) as ctx:
                    getattr(self.store, entry)(sheet["id"], {"lines": [{"line_id": sheet["lines"][0]["id"], "counted_quantity": 1}]})
                self.assertIn(f"当前版本 {snapshot + 1}", str(ctx.exception))
                self.assertEqual(self.query("SELECT stock,version FROM parts WHERE id=?", part), [(0, snapshot + 1)])
                self.assertEqual(self.query("SELECT action FROM audit_logs WHERE version=?", snapshot + 1), [("expire",)])
                self.assertEqual(self.query("""SELECT h.status,c.counted_quantity,c.movement_id FROM count_lines c
                                           JOIN count_sheets h ON h.id=c.sheet_id WHERE h.id=?""", sheet["id"]),
                                 [("needs_recount", None, None)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM count_adjustments"), [(0,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM movements"), [(0,)])

    def test_delete_releases_historical_stale_sheet_only(self):
        empty = self.part()
        other = self.part("other", stock=1)
        sheet = self.store.create_count_sheet({})
        with self.assertRaisesRegex(ConflictError, "盘点"):
            self.store.delete_part(empty)
        self.move(other, 1, "outbound")
        self.assertTrue(self.store.delete_part(empty)["deleted"])
        self.assertEqual(self.store.get_count_sheet(sheet["id"])["status"], "needs_recount")
        self.assertEqual(self.query("SELECT part_id,book_quantity FROM count_lines ORDER BY part_id"), [(empty, 0), (other, 1)])

    def test_delete_http_default_and_flags(self):
        part = self.part(stock=9, status="quarantine")
        with build_server(host="127.0.0.1", port=0, db_path=self.db) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            worker.start()
            try:
                for suffix in ("", "?require_empty=0", "?require_empty=1"):
                    with closing(http_fixture.http_connection(server)) as client:
                        client.request("DELETE", f"/api/parts/{part}{suffix}")
                        response = client.getresponse()
                        self.assertEqual(response.status, 409)
                        self.assertIn("实物库存", response.read().decode("utf-8"))
            finally:
                server.shutdown()
                worker.join()
        with self.assertRaises(ConflictError):
            self.store.delete_part(part, require_empty=False)
        self.assertEqual(self.query("SELECT active,stock FROM parts WHERE id=?", part), [(1, 0)])
        self.assertEqual(self.query("SELECT status,quantity FROM stock_items WHERE part_id=?", part), [("quarantine", 9)])

    def test_outbound_expiry_monotonic(self):
        part = self.part(stock=1, expiry_date="2090-01-01")
        before = self.move(part, 2, batch="fresh")["part"]["version"]
        with patch.object(self.store, "_today", return_value="2090-01-02"):
            result = self.move(part, 1, "outbound", batch="fresh")
        self.assertEqual(self.query("SELECT action,version FROM audit_logs WHERE version>? ORDER BY id", before),
                         [("expire", before + 1), ("movement", before + 2)])
        self.assertEqual((result["part"]["version"], result["movement"]["version"], result["part"]["stock"]),
                         (before + 2, before + 2, 1))

    def test_outbound_checks_refreshed_version(self):
        part = self.part(stock=1, expiry_date="2090-01-01")
        before = self.move(part, 2, batch="fresh")["part"]["version"]
        with patch.object(self.store, "_today", return_value="2090-01-02"):
            with self.assertRaises(ConflictError):
                self.move(part, 1, "outbound", batch="fresh", version=before)
            self.assertEqual(self.query("SELECT stock,version FROM parts"), [(2, before + 1)])
            self.assertEqual(self.move(part, 1, "outbound", version=before + 1)["part"]["stock"], 1)
        self.assertEqual(self.query("SELECT COUNT(*) FROM movements WHERE kind='outbound'"), [(1,)])

    def test_transfer_serial_roundtrip_and_zero_history(self):
        part = self.part(stock=1, serial_no="S", expiry_date="2090-01-01")
        self.store.create_location({"code": "L", "name": "中转位"})
        original = self.store.stock_distribution(part)[0]["id"]
        for src, dst in (("DEFAULT", "L"), ("L", "DEFAULT")):
            data = dict(part_id=part, source_location=src, target_location=dst, quantity=1, serial_no="S")
            self.store.transfer(data)
            self.assertEqual(self.store.stock_distribution(part, src, include_children=False), [])
            self.assertEqual([(r["location_code"], r["quantity"]) for r in self.store.stock_distribution(part)], [(dst, 1)])
            with self.assertRaises(AppError):
                self.store.transfer(data)
        self.assertEqual(self.store.stock_distribution(part)[0]["id"], original)
        with patch.object(self.store, "_today", return_value="2090-01-02"):
            self.assertEqual(self.store.stock_distribution(part)[0]["status"], "expired")
        self.assertEqual(self.query("SELECT quantity,status FROM stock_items ORDER BY id"), [(1, "expired"), (0, "available")])
        self.assertEqual(self.query("""SELECT COUNT(*) FROM movement_items i JOIN stock_items s ON s.id=i.stock_item_id
                                   WHERE i.serial_no='S'"""), [(4,)])

    def test_http_strict_tcp_forbids_fallback(self):
        denied = PermissionError()
        denied.winerror = 10013
        with patch.dict(os.environ, WAREHOUSE_REQUIRE_TCP="1"), patch.object(http_fixture.HTTPConnection, "connect", side_effect=denied):
            with self.assertRaises(PermissionError) as ctx:
                http_fixture.http_connection(Mock(server_address=("127.0.0.1", 1)))
        self.assertEqual(ctx.exception.winerror, 10013)
