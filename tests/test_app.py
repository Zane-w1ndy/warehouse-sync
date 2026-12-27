import json
import threading
import unittest
from http.client import HTTPConnection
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


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.server = build_server("127.0.0.1", 0, f"{self.temp.name}/http.db")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def request(self, method, path, body=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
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


if __name__ == "__main__":
    unittest.main()
