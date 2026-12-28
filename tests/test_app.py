import json
import threading
import unittest
import uuid
if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection
from pathlib import Path
from tempfile import TemporaryDirectory

from server import WarehouseStore, build_server


PROJECT_TEMP = Path(__file__).resolve().parents[1] / ".test-tmp"
PROJECT_TEMP.mkdir(exist_ok=True)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.store = WarehouseStore(f"{self.temp.name}/test.db")

    def tearDown(self):
        self.temp.cleanup()

    def test_seed_and_summary(self):
        summary = self.store.summary()
        self.assertEqual(summary["part_count"], 3)
        self.assertEqual(summary["total_stock"], 186)
        self.assertEqual(summary["low_count"], 2)

    def test_movement_is_versioned_and_idempotent(self):
        part = self.store.list_parts()[0]
        first = self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 5, "version": part["version"], "request_id": "case-1"}, "tester")
        second = self.store.add_movement(part["id"], {"kind": "outbound", "quantity": 5, "version": 0, "request_id": "case-1"}, "tester")
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["part"]["stock"], second["part"]["stock"])
        with self.assertRaises(Exception):
            self.store.update_part(part["id"], {"name": "过期修改", "version": 0})

    def test_compare_external(self):
        part = self.store.list_parts()[0]
        result = self.store.compare_external([{"code": part["code"], "name": "外部名称", "stock": 999}, {"code": "NEW-1", "name": "新件"}])
        self.assertEqual(result["matched_count"], 1)
        self.assertEqual(len(result["changed"]), 1)
        self.assertEqual(len(result["missing_locally"]), 1)
        self.assertEqual(len(result["missing_externally"]), 2)

    def test_stock_is_locked_in_edit_and_only_adjusted_via_audit(self):
        part = self.store.list_parts()[0]
        from server import AppError
        with self.assertRaises(AppError):
            self.store.update_part(part["id"], {"stock": part["stock"] + 99, "version": part["version"]})
        adjusted = self.store.adjust_stock(part["id"], {"stock": part["stock"] + 5, "reason": "月度盘点", "version": part["version"]})
        self.assertEqual(adjusted["part"]["stock"], part["stock"] + 5)
        self.assertEqual(adjusted["delta"], 5)
        audit = self.store.audit(10)
        self.assertEqual(audit["items"][0]["action"], "adjust")
        self.assertEqual(audit["items"][0]["payload"]["delta"], 5)

    def test_csv_export_import_and_backup_restore(self):
        csv_text = self.store.export_parts_csv()
        self.assertTrue(csv_text.startswith("编码,名称"))
        # B26：仅资料模式（apply_stock=False）新建编码期初库存为 0；这里显式用期初/盘点模式建立期初库存
        result = self.store.import_parts_csv("编码,名称,库存,单位,单价,供应商,库位,备注\nIMP-1,导入测试件,7,个,3.5,测试供应商,C-1-1,备注A\nBRG-6204,深沟球轴承改名,,个,,新供应商,,\n", apply_stock=True)
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["errors"], [])
        imported = [item for item in self.store.list_parts() if item["code"] == "IMP-1"][0]
        self.assertEqual(imported["stock"], 7)
        self.assertEqual(imported["unit_price"], 3.5)
        backup = self.store.backup_bytes()
        self.assertTrue(backup.startswith(b"SQLite format 3\x00"))
        self.assertEqual(self.store.adjust_stock(imported["id"], {"stock": 0})["delta"], -7)
        self.store.delete_part(imported["id"])
        self.assertFalse([item for item in self.store.list_parts() if item["code"] == "IMP-1"])
        self.store.restore_from_bytes(backup)
        self.assertTrue([item for item in self.store.list_parts() if item["code"] == "IMP-1"])
        self.assertEqual(next(item["stock"] for item in self.store.list_parts() if item["code"] == "IMP-1"), 7)
        from server import qr_svg, _qr_matrix
        svg = qr_svg("http://192.168.1.36:8765/")
        self.assertTrue(svg.startswith("<svg"))
        self.assertEqual(len(_qr_matrix("http://192.168.1.36:8765/")), 25)

    def test_restore_invalid_schema_keeps_data_and_epoch_changes(self):
        import os
        import sqlite3
        import tempfile
        from server import AppError
        epoch_before = self.store.epoch()
        backup = self.store.backup_bytes()
        part = self.store.list_parts()[0]
        self.store.adjust_stock(part["id"], {"stock": part["stock"] + 1, "version": part["version"], "reason": "调整"})
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        probe = sqlite3.connect(path)
        probe.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        probe.commit()
        probe.close()
        with open(path, "rb") as handle:
            bad = handle.read()
        os.remove(path)
        with self.assertRaises(AppError):
            self.store.restore_from_bytes(bad)
        current = [item for item in self.store.list_parts() if item["id"] == part["id"]][0]
        self.assertEqual(current["stock"], part["stock"] + 1)
        restored = self.store.restore_from_bytes(backup)
        self.assertTrue(restored["restored"])
        self.assertNotEqual(restored["epoch"], epoch_before)
        self.assertEqual(self.store.epoch(), restored["epoch"])
        state = self.store.sync_state(999999)
        self.assertEqual(state["epoch"], restored["epoch"])
        self.assertEqual(state["changes"], [])

    def test_csv_import_is_atomic_and_stock_mode_is_explicit(self):
        part = self.store.list_parts()[0]
        result = self.store.import_parts_csv(f"编码,名称,库存\n{part['code']},改名失败,abc\n")
        self.assertEqual(len(result["errors"]), 1)
        current = [item for item in self.store.list_parts() if item["id"] == part["id"]][0]
        self.assertEqual(current["name"], part["name"])
        result = self.store.import_parts_csv(f"编码,名称,库存\n{part['code']},改名小数,3.9\n")
        self.assertEqual(len(result["errors"]), 1)
        current = [item for item in self.store.list_parts() if item["id"] == part["id"]][0]
        self.assertEqual(current["name"], part["name"])
        result = self.store.import_parts_csv(f"编码,名称,库存\n{part['code']},仅改名字,999\n")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["adjusted"], 0)
        current = [item for item in self.store.list_parts() if item["id"] == part["id"]][0]
        self.assertEqual(current["name"], "仅改名字")
        self.assertEqual(current["stock"], part["stock"])
        result = self.store.import_parts_csv(f"编码,库存\n{part['code']},50\n", apply_stock=True)
        self.assertEqual(result["adjusted"], 1)
        current = [item for item in self.store.list_parts() if item["id"] == part["id"]][0]
        self.assertEqual(current["stock"], 50)

    def test_csv_version_mismatch_is_rejected(self):
        part = self.store.list_parts()[0]
        stale = part["version"]
        self.store.adjust_stock(part["id"], {"stock": part["stock"] + 2, "version": stale, "reason": "调整"})
        result = self.store.import_parts_csv(f"编码,名称,版本\n{part['code']},旧表改名,{stale}\n")
        self.assertEqual(len(result["errors"]), 1)
        current = [item for item in self.store.list_parts() if item["id"] == part["id"]][0]
        self.assertEqual(current["name"], part["name"])
        self.assertEqual(current["stock"], part["stock"] + 2)

    def test_delete_requires_current_version(self):
        from server import ConflictError
        part = self.store.list_parts()[0]
        moved = self.store.adjust_stock(part["id"], {"stock": 0, "version": part["version"], "reason": "清零"})
        self.assertEqual(moved["part"]["stock"], 0)
        with self.assertRaises(ConflictError):
            self.store.delete_part(part["id"], "tester", part["version"])
        deleted = self.store.delete_part(part["id"], "tester", moved["part"]["version"])
        self.assertTrue(deleted["deleted"])

    def test_dashboard_snapshot_and_sync_epoch(self):
        data = self.store.dashboard()
        self.assertEqual(data["version"], data["summary"]["version"])
        self.assertEqual(data["epoch"], data["summary"]["epoch"])
        self.assertEqual(len(data["parts"]), data["summary"]["part_count"])
        self.assertIn("items", data["audit"])
        state = self.store.sync_state(0)
        self.assertEqual(state["epoch"], data["epoch"])
        self.assertEqual(state["current_version"], data["version"])


class HttpTests(unittest.TestCase):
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
        data = json.loads(response.read()) if response.getheader("Content-Type", "").startswith("application/json") else response.read()
        connection.close()
        return response.status, data

    def test_http_flow(self):
        status, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        status, created = self.request("POST", "/api/parts", {"code": "HTTP-1", "name": "HTTP 测试件", "stock": 10, "safe_stock": 5})
        self.assertEqual(status, 201)
        status, moved = self.request("POST", f"/api/parts/{created['id']}/movements", {"kind": "loss", "quantity": 2, "version": created["version"], "request_id": "http-loss-1"})
        self.assertEqual(status, 201)
        self.assertEqual(moved["part"]["loss"], 2)
        status, compare = self.request("POST", "/api/compare", {"records": [{"code": "HTTP-1", "name": "HTTP 测试件", "stock": 8}]})
        self.assertEqual(status, 200)
        self.assertEqual(compare["matched_count"], 1)

    def test_export_csv_has_bom_and_qr_endpoint_works(self):
        connection = http_connection(self.server)
        connection.request("GET", "/api/export/parts.csv")
        response = connection.getresponse()
        body = response.read()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        self.assertIn("深沟球轴承".encode("utf-8"), body)
        connection = http_connection(self.server)
        connection.request("GET", "/api/qr.svg?text=http%3A%2F%2F192.168.1.36%3A8765%2F")
        response = connection.getresponse()
        svg = response.read()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(svg.startswith(b"<svg"))
        self.assertEqual(self.request("GET", "/api/auth/status")[1]["required"], False)

    def test_dashboard_sync_and_adjust_validation(self):
        status, dashboard = self.request("GET", "/api/dashboard")
        self.assertEqual(status, 200)
        self.assertIn("epoch", dashboard)
        self.assertEqual(dashboard["version"], dashboard["summary"]["version"])
        self.assertEqual(len(dashboard["parts"]), dashboard["summary"]["part_count"])
        status, sync = self.request("GET", "/api/sync?since_version=0")
        self.assertEqual(status, 200)
        self.assertEqual(sync["epoch"], dashboard["epoch"])
        part = dashboard["parts"][0]
        status, error = self.request("POST", f"/api/parts/{part['id']}/adjust", {"stock": "", "version": part["version"]})
        self.assertEqual(status, 400)
        status, error = self.request("POST", f"/api/parts/{part['id']}/adjust", {"stock": "3.5", "version": part["version"]})
        self.assertEqual(status, 400)
        status, adjusted = self.request("POST", f"/api/parts/{part['id']}/adjust", {"stock": part["stock"] + 1, "version": part["version"]})
        self.assertEqual(status, 200)
        latest_version = adjusted["part"]["version"]
        status, deleted = self.request("DELETE", f"/api/parts/{part['id']}?version={part['version']}")
        self.assertEqual(status, 409)
        status, deleted = self.request("DELETE", f"/api/parts/{part['id']}?version={latest_version}")
        self.assertEqual(status, 409)
        self.assertIn("实物库存", deleted["error"])
        status, cleared = self.request("POST", f"/api/parts/{part['id']}/adjust", {"stock": 0, "version": latest_version})
        self.assertEqual(status, 200)
        status, deleted = self.request("DELETE", f"/api/parts/{part['id']}?version={cleared['part']['version']}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])


class AuthHttpTests(unittest.TestCase):
    def setUp(self):
        self.test_password = uuid.uuid4().hex
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.server = build_server("127.0.0.1", 0, f"{self.temp.name}/auth.db", password=self.test_password)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = http_connection(self.server)
        encoded = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        merged = {"Content-Type": "application/json"} if encoded else {}
        merged.update(headers or {})
        connection.request(method, path, encoded, merged)
        response = connection.getresponse()
        raw = response.read()
        parsed = json.loads(raw) if response.getheader("Content-Type", "").startswith("application/json") else raw
        connection.close()
        return response.status, parsed

    def test_password_required_for_writes(self):
        status, info = self.request("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(info["required"])
        self.assertFalse(info["authenticated"])
        status, _ = self.request("POST", "/api/parts", {"code": "AUTH-1", "name": "未授权"})
        self.assertEqual(status, 401)
        status, _ = self.request("POST", "/api/auth/login", {"password": "wrong"})
        self.assertEqual(status, 401)
        status, login = self.request("POST", "/api/auth/login", {"password": self.test_password})
        self.assertEqual(status, 200)
        token = login["token"]
        status, created = self.request("POST", "/api/parts", {"code": "AUTH-1", "name": "授权件", "stock": 3}, {"X-Auth-Token": token})
        self.assertEqual(status, 201)
        self.assertEqual(created["stock"], 3)
        status, _ = self.request("GET", "/api/backup.db")
        self.assertEqual(status, 401)
        status, backup = self.request("GET", "/api/backup.db", headers={"X-Auth-Token": token})
        self.assertEqual(status, 200)
        self.assertTrue(backup.startswith(b"SQLite format 3\x00"))
        status, _ = self.request("DELETE", f"/api/parts/{created['id']}")
        self.assertEqual(status, 401)
        self.assertEqual(self.server.warehouse_store.adjust_stock(created["id"], {"stock": 0})["delta"], -3)
        status, _ = self.request("DELETE", f"/api/parts/{created['id']}", headers={"X-Auth-Token": token})
        self.assertEqual(status, 200)
        status, audit = self.request("GET", "/api/audit?limit=20&action=delete")
        self.assertEqual(status, 200)
        self.assertEqual(audit["total"], 1)
        self.assertEqual(len(audit["items"]), 1)


if __name__ == "__main__":
    unittest.main()
