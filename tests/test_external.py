import json
import sqlite3
import threading
import unittest
if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection
from pathlib import Path
from tempfile import TemporaryDirectory

import external_db
from server import AppError, ConflictError, WarehouseStore, build_server


PROJECT_TEMP = Path(__file__).resolve().parents[1] / ".test-tmp"
PROJECT_TEMP.mkdir(exist_ok=True)


def make_source_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE 物料表 (
            物料编码 TEXT, 物料名称 TEXT, 规格 TEXT, 仓库 TEXT, 库存数量 INTEGER,
            安全库存 INTEGER, 单位 TEXT, 单价 REAL, 供应商 TEXT, 库位 TEXT, 备注 TEXT
        );
        INSERT INTO 物料表 VALUES('BRG-6204','深沟球轴承-外部','6204-2RS','A区',120,60,'个',12.5,'华东轴承','A-01-03','外部表');
        INSERT INTO 物料表 VALUES('NEW-EXT','外部新增件','EXT-1','B区',9,3,'件',3.2,'外部供应商','B-09','新');
        INSERT INTO 物料表 VALUES('BAD-1','坏库存件','X','A区','abc',0,'件',1,'','','');
        INSERT INTO 物料表 VALUES('','无编码','X','A区',1,0,'件',1,'','','');
        """
    )
    connection.commit()
    connection.close()


class ExternalDbTests(unittest.TestCase):
    def test_read_sqlite_schema_raw_and_normalize(self):
        with TemporaryDirectory(dir=PROJECT_TEMP) as temp:
            path = Path(temp) / "source.db"
            make_source_db(path)
            schema = external_db.read_sqlite_schema(str(path))
            names = [table["name"] for table in schema["tables"]]
            self.assertIn("物料表", names)
            raw = external_db.read_raw("sqlite", path=str(path), table="物料表")
            self.assertEqual(raw["total"], 4)
            mapping = external_db.clean_mapping(raw["columns"], external_db.auto_mapping(raw["columns"]), auto=True)
            self.assertEqual(mapping.get("code"), "物料编码")
            self.assertEqual(mapping.get("name"), "物料名称")
            normalized = external_db.normalize_records(raw["rows"], mapping)
            self.assertEqual(len(normalized["records"]), 2)
            self.assertEqual(len(normalized["errors"]), 2)
            record = normalized["records"][0]
            self.assertEqual(record["code"], "BRG-6204")
            self.assertEqual(record["stock"], 120)
            self.assertEqual(record["unit_price"], 12.5)

    def test_sqlite_is_readonly_and_rejects_write_queries(self):
        with TemporaryDirectory(dir=PROJECT_TEMP) as temp:
            path = Path(temp) / "source.db"
            make_source_db(path)
            with self.assertRaises(AppError):
                external_db.read_raw("sqlite", path=str(path), query="DELETE FROM 物料表")
            with self.assertRaises(AppError):
                external_db.read_raw("sqlite", path=str(path), query="UPDATE 物料表 SET 库存数量=0")
            raw = external_db.read_raw("sqlite", path=str(path), query="SELECT 物料编码, 物料名称 FROM 物料表 LIMIT 5")
            self.assertEqual(raw["total"], 4)
            self.assertEqual(set(raw["columns"]), {"物料编码", "物料名称"})
            connection = sqlite3.connect(path)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM 物料表").fetchone()[0], 4)
            connection.close()

    def test_csv_and_json_text_reads(self):
        raw = external_db.read_raw("csv", content="编码,名称,库存\nCSV-1,CSV 件,7\n")
        mapping = external_db.auto_mapping(raw["columns"])
        normalized = external_db.normalize_records(raw["rows"], mapping)
        self.assertEqual(normalized["records"][0]["code"], "CSV-1")
        self.assertEqual(normalized["records"][0]["stock"], 7)
        payload = json.dumps([{"code": "J-1", "name": "JSON 件", "stock": 4}], ensure_ascii=False)
        raw = external_db.read_raw("json", content=payload)
        normalized = external_db.normalize_records(raw["rows"], external_db.auto_mapping(raw["columns"]))
        self.assertEqual(normalized["records"][0]["name"], "JSON 件")


class ExternalStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.store = WarehouseStore(f"{self.temp.name}/local.db")
        self.source = Path(self.temp.name) / "source.db"
        make_source_db(self.source)

    def tearDown(self):
        self.temp.cleanup()

    def test_read_external_compare_apply_and_audit(self):
        read = self.store.read_external({"kind": "sqlite", "path": str(self.source), "table": "物料表"})
        self.assertEqual(read["mapped_count"], 2)
        self.assertEqual(read["errors"][0]["row"], 3)
        records = read["records"]
        comparison = self.store.compare_external(records)
        self.assertEqual(comparison["external_count"], 2)
        self.assertEqual(comparison["changed_count"], 1)
        self.assertEqual(comparison["external_only_count"], 1)
        self.assertEqual(comparison["local_only_count"], 2)
        statuses = {item["code"]: item["status"] for item in comparison["items"]}
        self.assertEqual(statuses["BRG-6204"], "changed")
        self.assertEqual(statuses["NEW-EXT"], "external_only")

        with self.assertRaises(ConflictError):
            self.store.apply_external(records, ["BRG-6204"], expected_version=comparison["local_version"] + 99)

        applied = self.store.apply_external(
            records, ["BRG-6204", "NEW-EXT"], expected_version=comparison["local_version"], source_label="测试 ERP"
        )
        self.assertEqual(applied["created"], 1)
        self.assertEqual(applied["updated"], 1)
        self.assertEqual(applied["adjusted"], 1)
        self.assertEqual(applied["errors"], [])
        parts = {part["code"]: part for part in self.store.list_parts()}
        self.assertEqual(parts["BRG-6204"]["stock"], 120)
        self.assertEqual(parts["BRG-6204"]["name"], "深沟球轴承-外部")
        self.assertEqual(parts["NEW-EXT"]["stock"], 9)
        audit = self.store.audit(limit=5, action="external_sync")
        self.assertEqual(audit["total"], 1)
        self.assertEqual(audit["items"][0]["payload"]["source"], "测试 ERP")

    def test_external_sources_roundtrip(self):
        saved = self.store.save_external_source({
            "name": "ERP 物料表", "kind": "sqlite", "path": str(self.source),
            "table": "物料表", "query": "", "mapping": {"code": "物料编码", "name": "物料名称", "stock": "库存数量"},
        })
        self.assertEqual(saved["name"], "ERP 物料表")
        self.assertEqual(saved["mapping"]["code"], "物料编码")
        items = self.store.list_external_sources()
        self.assertEqual(len(items), 1)
        again = self.store.save_external_source({"name": "ERP 物料表", "kind": "sqlite", "path": str(self.source), "table": "物料表", "mapping": {}})
        self.assertEqual(again["id"], saved["id"])
        self.assertEqual(len(self.store.list_external_sources()), 1)
        deleted = self.store.delete_external_source(saved["id"])
        self.assertTrue(deleted["deleted"])
        self.assertEqual(self.store.list_external_sources(), [])


class ExternalHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.source = Path(self.temp.name) / "source.db"
        make_source_db(self.source)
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
        content_type = response.getheader("Content-Type", "") or ""
        data = json.loads(raw) if content_type.startswith("application/json") else raw
        connection.close()
        return response.status, data

    def test_external_http_flow(self):
        status, schema = self.request("POST", "/api/external/schema", {"kind": "sqlite", "path": str(self.source)})
        self.assertEqual(status, 200)
        self.assertIn("物料表", [t["name"] for t in schema["tables"]])
        status, read = self.request("POST", "/api/external/read", {"kind": "sqlite", "path": str(self.source), "table": "物料表"})
        self.assertEqual(status, 200)
        self.assertEqual(read["mapped_count"], 2)
        status, compare = self.request("POST", "/api/compare", {"records": read["records"]})
        self.assertEqual(status, 200)
        self.assertEqual(compare["changed_count"], 1)
        status, applied = self.request("POST", "/api/external/apply", {
            "records": read["records"], "selected": ["NEW-EXT"], "expected_local_version": compare["local_version"], "source_label": "HTTP 测试",
        })
        self.assertEqual(status, 200)
        self.assertEqual(applied["created"], 1)
        status, saved = self.request("POST", "/api/external/sources", {"name": "HTTP 配置", "kind": "csv", "mapping": {"code": "编码", "name": "名称"}})
        self.assertEqual(status, 201)
        status, sources = self.request("GET", "/api/external/sources")
        self.assertEqual(status, 200)
        self.assertEqual(len(sources["items"]), 1)
        status, _ = self.request("DELETE", f"/api/external/sources/{saved['id']}")
        self.assertEqual(status, 200)
        status, sources = self.request("GET", "/api/external/sources")
        self.assertEqual(sources["items"], [])
        status, csv_read = self.request("POST", "/api/external/read", {"kind": "csv", "content": "编码,名称,库存\nT-1,文本件,3\n"})
        self.assertEqual(status, 200)
        self.assertEqual(csv_read["records"][0]["name"], "文本件")


if __name__ == "__main__":
    unittest.main()
