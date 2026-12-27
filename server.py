"""仓库零部件同步服务。

仅使用 Python 标准库，便于在内网电脑或小型服务器上直接运行。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import os
import socket
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "warehouse.db"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
ALLOWED_MOVEMENT_KINDS = {"inbound", "outbound", "loss"}


class AppError(Exception):
    """可安全返回给客户端的业务错误。"""

    status = 400

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        if status is not None:
            self.status = status


class ConflictError(AppError):
    status = 409


class NotFoundError(AppError):
    status = 404


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_ipv4_addresses() -> list[str]:
    """返回本机可用于局域网访问的 IPv4 地址。"""
    candidates: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            candidates.add(info[4][0])
    except OSError:
        pass

    # UDP connect 不会发送业务数据，用于补充 Windows 上主机名解析不到的网卡地址。
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 80))
        candidates.add(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()

    addresses = []
    for address in candidates:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.version == 4 and not parsed.is_loopback and not parsed.is_unspecified:
            addresses.append(str(parsed))
    return sorted(set(addresses), key=lambda value: tuple(int(part) for part in value.split(".")))


def reachable_urls(host: str, port: int) -> list[str]:
    """根据监听地址生成启动时应展示给用户的访问地址。"""
    urls = [f"http://localhost:{port}/", f"http://127.0.0.1:{port}/"]
    normalized_host = host.strip().lower()
    if normalized_host in {"0.0.0.0", "", "localhost"}:
        addresses = local_ipv4_addresses()
    else:
        try:
            parsed = ipaddress.ip_address(normalized_host)
        except ValueError:
            addresses = []
        else:
            addresses = [] if parsed.is_loopback or parsed.is_unspecified else [str(parsed)]
    return urls + [f"http://{address}:{port}/" for address in addresses if address not in {"127.0.0.1"}]


def print_startup_info(host: str, port: int, db_path: str | Path) -> None:
    """打印本机和局域网访问说明，避免用户需要猜测手机访问地址。"""
    print(f"Warehouse Sync v2 running on {host}:{port}")
    print("可访问地址：")
    for url in reachable_urls(host, port):
        print(f"  {url}")
    print("手机访问：让手机与本机连接同一个 Wi-Fi，在手机浏览器打开上面的 LAN IPv4 地址。")
    print("如果无法打开，请确认 Windows 防火墙允许 Python 通过该端口，并确认两台设备在同一局域网。")
    print(f"SQLite database: {db_path}")


def as_int(value: Any, field: str, minimum: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{field} 必须是整数") from exc
    if number < minimum:
        raise AppError(f"{field} 不能小于 {minimum}")
    return number


def as_text(value: Any, field: str, required: bool = False) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise AppError(f"{field} 不能为空")
    return text


class WarehouseStore:
    """SQLite 数据访问层，所有写入都会增加全局版本并记录审计日志。"""

    def __init__(self, db_path: str | Path, seed: bool = True):
        self.db_path = str(db_path)
        self.seed = seed
        self._write_lock = threading.Lock()
        self.initialize()

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS parts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    spec TEXT NOT NULL DEFAULT '',
                    warehouse TEXT NOT NULL DEFAULT '主仓',
                    batch TEXT NOT NULL DEFAULT '',
                    stock INTEGER NOT NULL DEFAULT 0 CHECK(stock >= 0),
                    safe_stock INTEGER NOT NULL DEFAULT 0 CHECK(safe_stock >= 0),
                    inbound INTEGER NOT NULL DEFAULT 0 CHECK(inbound >= 0),
                    outbound INTEGER NOT NULL DEFAULT 0 CHECK(outbound >= 0),
                    loss INTEGER NOT NULL DEFAULT 0 CHECK(loss >= 0),
                    loss_reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS movements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER NOT NULL REFERENCES parts(id),
                    kind TEXT NOT NULL CHECK(kind IN ('inbound', 'outbound', 'loss')),
                    quantity INTEGER NOT NULL CHECK(quantity > 0),
                    reason TEXT NOT NULL DEFAULT '',
                    operator TEXT NOT NULL,
                    request_id TEXT UNIQUE,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id INTEGER,
                    payload TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_parts_active ON parts(active);
                CREATE INDEX IF NOT EXISTS idx_audit_version ON audit_logs(version);
                CREATE INDEX IF NOT EXISTS idx_movements_part ON movements(part_id);
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('data_version', '0')"
            )
            if self.seed and connection.execute("SELECT COUNT(*) FROM parts").fetchone()[0] == 0:
                self._seed(connection)

    def _seed(self, connection: sqlite3.Connection) -> None:
        now = utc_now()
        samples = [
            ("BRG-6204", "深沟球轴承", "6204-2RS", "A区", "2026-A", 128, 60, 180, 48, 4, "运输破损"),
            ("BLT-M8-30", "六角螺栓", "M8 × 30mm", "A区", "2026-B", 42, 80, 120, 68, 10, "拣货损耗"),
            ("SNS-T01", "温度传感器", "PT100 / 3m", "B区", "2026-C", 16, 20, 30, 12, 2, ""),
        ]
        connection.executemany(
            """
            INSERT INTO parts(
                code, name, spec, warehouse, batch, stock, safe_stock,
                inbound, outbound, loss, loss_reason, updated_at, updated_by, version, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            [sample + (now, "seed", now) for sample in samples],
        )

    def _next_version(self, connection: sqlite3.Connection) -> int:
        current = int(connection.execute("SELECT value FROM meta WHERE key='data_version'").fetchone()[0])
        version = current + 1
        connection.execute("UPDATE meta SET value=? WHERE key='data_version'", (str(version),))
        return version

    def current_version(self) -> int:
        with self.connect() as connection:
            return int(connection.execute("SELECT value FROM meta WHERE key='data_version'").fetchone()[0])

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row else None

    def _get_part_row(self, connection: sqlite3.Connection, part_id: int) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM parts WHERE id=? AND active=1", (part_id,)).fetchone()
        if not row:
            raise NotFoundError("零部件不存在")
        return row

    def _check_version(self, row: sqlite3.Row, expected_version: Any) -> None:
        if expected_version is None or expected_version == "":
            return
        expected = as_int(expected_version, "version", 0)
        if row["version"] != expected:
            raise ConflictError(
                f"数据已被其他设备更新，当前版本为 {row['version']}，提交版本为 {expected}"
            )

    def _audit(
        self,
        connection: sqlite3.Connection,
        action: str,
        entity_type: str,
        entity_id: int | None,
        payload: dict[str, Any],
        operator: str,
        version: int,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_logs(action, entity_type, entity_id, payload, operator, version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (action, entity_type, entity_id, json.dumps(payload, ensure_ascii=False), operator, version, utc_now()),
        )

    def list_parts(self, search: str = "", warehouse: str = "", status: str = "") -> list[dict[str, Any]]:
        clauses = ["active=1"]
        params: list[Any] = []
        if search:
            clauses.append("(code LIKE ? OR name LIKE ? OR spec LIKE ?)")
            like = f"%{search}%"
            params.extend([like, like, like])
        if warehouse:
            clauses.append("warehouse=?")
            params.append(warehouse)
        if status == "low":
            clauses.append("stock <= safe_stock")
        query = "SELECT * FROM parts WHERE " + " AND ".join(clauses) + " ORDER BY stock ASC, id DESC"
        with self.connect() as connection:
            return [dict(row) for row in connection.execute(query, params).fetchall()]

    def summary(self) -> dict[str, Any]:
        with self.connect() as connection:
            totals = connection.execute(
                """
                SELECT COUNT(*) AS part_count, COALESCE(SUM(stock), 0) AS total_stock,
                       COALESCE(SUM(loss), 0) AS total_loss,
                       COALESCE(SUM(CASE WHEN stock <= safe_stock THEN 1 ELSE 0 END), 0) AS low_count
                FROM parts WHERE active=1
                """
            ).fetchone()
            warehouses = [dict(row) for row in connection.execute(
                "SELECT warehouse, SUM(stock) AS stock FROM parts WHERE active=1 GROUP BY warehouse ORDER BY stock DESC"
            ).fetchall()]
            loss_reasons = [dict(row) for row in connection.execute(
                """SELECT COALESCE(NULLIF(loss_reason, ''), '未分类') AS reason, SUM(loss) AS quantity
                   FROM parts WHERE active=1 GROUP BY reason ORDER BY quantity DESC LIMIT 5"""
            ).fetchall()]
            recent = [dict(row) for row in connection.execute(
                """SELECT substr(created_at, 1, 10) AS day, kind, SUM(quantity) AS quantity
                   FROM movements GROUP BY day, kind ORDER BY day DESC LIMIT 21"""
            ).fetchall()]
        return {
            "part_count": totals["part_count"],
            "total_stock": totals["total_stock"],
            "total_loss": totals["total_loss"],
            "low_count": totals["low_count"],
            "warehouses": warehouses,
            "loss_reasons": loss_reasons,
            "recent_movements": recent,
            "version": self.current_version(),
        }

    def create_part(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        code = as_text(payload.get("code"), "零部件编码", True)
        name = as_text(payload.get("name"), "名称", True)
        spec = as_text(payload.get("spec"), "规格")
        warehouse = as_text(payload.get("warehouse"), "仓库") or "主仓"
        batch = as_text(payload.get("batch"), "批次")
        stock = as_int(payload.get("stock", 0), "库存")
        safe_stock = as_int(payload.get("safe_stock", 0), "安全库存")
        now = utc_now()
        with self._write_lock, self.connect() as connection:
            version = self._next_version(connection)
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO parts(code, name, spec, warehouse, batch, stock, safe_stock,
                        inbound, outbound, loss, loss_reason, updated_at, updated_by, version, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '', ?, ?, ?, ?)
                    """,
                    (code, name, spec, warehouse, batch, stock, safe_stock, stock, now, operator, version, now),
                )
            except sqlite3.IntegrityError as exc:
                raise AppError("零部件编码已存在") from exc
            part_id = cursor.lastrowid
            self._audit(connection, "create", "part", part_id, {"code": code, "name": name}, operator, version)
            return dict(self._get_part_row(connection, part_id))

    def update_part(self, part_id: int, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            row = self._get_part_row(connection, part_id)
            self._check_version(row, payload.get("version"))
            fields = {
                "code": as_text(payload.get("code", row["code"]), "零部件编码", True),
                "name": as_text(payload.get("name", row["name"]), "名称", True),
                "spec": as_text(payload.get("spec", row["spec"]), "规格"),
                "warehouse": as_text(payload.get("warehouse", row["warehouse"]), "仓库") or "主仓",
                "batch": as_text(payload.get("batch", row["batch"]), "批次"),
                "safe_stock": as_int(payload.get("safe_stock", row["safe_stock"]), "安全库存"),
            }
            if "stock" in payload:
                fields["stock"] = as_int(payload["stock"], "库存")
            now = utc_now()
            version = self._next_version(connection)
            assignments = ", ".join(f"{key}=?" for key in fields)
            values = list(fields.values()) + [now, operator, version, part_id]
            try:
                connection.execute(
                    f"UPDATE parts SET {assignments}, updated_at=?, updated_by=?, version=? WHERE id=?",
                    values,
                )
            except sqlite3.IntegrityError as exc:
                raise AppError("零部件编码已存在") from exc
            self._audit(connection, "update", "part", part_id, fields, operator, version)
            return dict(self._get_part_row(connection, part_id))

    def delete_part(self, part_id: int, operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            row = self._get_part_row(connection, part_id)
            version = self._next_version(connection)
            connection.execute(
                "UPDATE parts SET active=0, updated_at=?, updated_by=?, version=? WHERE id=?",
                (utc_now(), operator, version, part_id),
            )
            self._audit(connection, "delete", "part", part_id, {"code": row["code"]}, operator, version)
            return {"id": part_id, "deleted": True, "version": version}

    def add_movement(
        self,
        part_id: int,
        payload: dict[str, Any],
        operator: str = "local-user",
    ) -> dict[str, Any]:
        kind = as_text(payload.get("kind"), "变更类型", True)
        if kind not in ALLOWED_MOVEMENT_KINDS:
            raise AppError("变更类型必须是 inbound、outbound 或 loss")
        quantity = as_int(payload.get("quantity"), "数量", 1)
        reason = as_text(payload.get("reason"), "原因")
        request_id = as_text(payload.get("request_id"), "request_id") or None
        with self._write_lock, self.connect() as connection:
            if request_id:
                existing = connection.execute(
                    "SELECT * FROM movements WHERE request_id=?", (request_id,)
                ).fetchone()
                if existing:
                    return {"idempotent": True, "movement": dict(existing), "part": dict(self._get_part_row(connection, part_id))}
            row = self._get_part_row(connection, part_id)
            self._check_version(row, payload.get("version"))
            if kind in {"outbound", "loss"} and row["stock"] < quantity:
                raise AppError(f"库存不足，当前库存为 {row['stock']}")
            version = self._next_version(connection)
            delta = quantity if kind == "inbound" else -quantity
            updates = {"stock": row["stock"] + delta}
            if kind == "inbound":
                updates["inbound"] = row["inbound"] + quantity
            elif kind == "outbound":
                updates["outbound"] = row["outbound"] + quantity
            else:
                updates["loss"] = row["loss"] + quantity
                updates["loss_reason"] = reason or row["loss_reason"]
            now = utc_now()
            assignments = ", ".join(f"{key}=?" for key in updates)
            connection.execute(
                f"UPDATE parts SET {assignments}, updated_at=?, updated_by=?, version=? WHERE id=?",
                list(updates.values()) + [now, operator, version, part_id],
            )
            movement_cursor = connection.execute(
                """INSERT INTO movements(part_id, kind, quantity, reason, operator, request_id, version, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (part_id, kind, quantity, reason, operator, request_id, version, now),
            )
            self._audit(
                connection,
                "movement",
                "part",
                part_id,
                {"kind": kind, "quantity": quantity, "reason": reason},
                operator,
                version,
            )
            return {
                "idempotent": False,
                "movement": dict(connection.execute("SELECT * FROM movements WHERE id=?", (movement_cursor.lastrowid,)).fetchone()),
                "part": dict(self._get_part_row(connection, part_id)),
            }

    def audit(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = min(max(limit, 1), 200)
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item["payload"])
            except json.JSONDecodeError:
                pass
            result.append(item)
        return result

    def changes_since(self, since_version: int) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_logs WHERE version>? ORDER BY version ASC, id ASC", (since_version,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            result.append(item)
        return result

    def sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        since_version = as_int(payload.get("since_version", 0), "since_version")
        operator = as_text(payload.get("operator"), "operator") or "sync-client"
        applied: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        for index, operation in enumerate(payload.get("operations") or []):
            if not isinstance(operation, dict):
                conflicts.append({"index": index, "message": "操作格式无效"})
                continue
            try:
                operation_type = operation.get("type")
                if operation_type == "create":
                    result = self.create_part(operation.get("payload") or {}, operator)
                elif operation_type == "update":
                    result = self.update_part(as_int(operation.get("part_id"), "part_id", 1), operation.get("payload") or {}, operator)
                elif operation_type == "movement":
                    result = self.add_movement(as_int(operation.get("part_id"), "part_id", 1), operation.get("payload") or {}, operator)
                elif operation_type == "delete":
                    result = self.delete_part(as_int(operation.get("part_id"), "part_id", 1), operator)
                else:
                    raise AppError("type 必须是 create、update、movement 或 delete")
                applied.append({"index": index, "result": result})
            except AppError as exc:
                conflicts.append({"index": index, "status": exc.status, "message": str(exc)})
        current = self.current_version()
        return {
            "current_version": current,
            "applied": applied,
            "conflicts": conflicts,
            "changes": self.changes_since(since_version),
        }

    def compare_external(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        incoming = {}
        for record in records:
            if not isinstance(record, dict) or not as_text(record.get("code"), "外部记录编码"):
                raise AppError("外部记录必须包含 code")
            code = as_text(record["code"], "外部记录编码", True)
            if code in incoming:
                raise AppError(f"外部数据存在重复编码 {code}")
            incoming[code] = record
        local = {part["code"]: part for part in self.list_parts()}
        missing_locally = [incoming[code] for code in sorted(set(incoming) - set(local))]
        missing_externally = [local[code] for code in sorted(set(local) - set(incoming))]
        changed = []
        fields = ("name", "spec", "warehouse", "stock", "safe_stock")
        for code in sorted(set(local) & set(incoming)):
            differences = {
                field: {"local": local[code].get(field), "external": incoming[code].get(field)}
                for field in fields
                if field in incoming[code] and str(local[code].get(field)) != str(incoming[code].get(field))
            }
            if differences:
                changed.append({"code": code, "name": local[code]["name"], "differences": differences})
        return {
            "external_count": len(records),
            "local_count": len(local),
            "matched_count": len(set(local) & set(incoming)),
            "missing_locally": missing_locally,
            "missing_externally": missing_externally,
            "changed": changed,
        }


class WarehouseHandler(BaseHTTPRequestHandler):
    store: WarehouseStore

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {format % args}")

    def send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_text_file(self, path: Path) -> None:
        if not path.is_file() or path.parent != BASE_DIR:
            self.send_error(404)
            return
        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix in {".html", ".css", ".js"}:
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 2 * 1024 * 1024:
            raise AppError("请求体过大", 413)
        try:
            value = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            raise AppError("请求体不是有效 JSON") from exc
        if not isinstance(value, dict):
            raise AppError("请求体必须是 JSON 对象")
        return value

    def operator(self, payload: dict[str, Any] | None = None) -> str:
        return as_text((payload or {}).get("operator") or self.headers.get("X-Operator"), "operator") or "local-user"

    def route(self) -> tuple[str, list[str], dict[str, list[str]]]:
        parsed = urlparse(self.path)
        return parsed.path, [part for part in parsed.path.strip("/").split("/") if part], parse_qs(parsed.query)

    def handle_error(self, error: Exception) -> None:
        if isinstance(error, AppError):
            self.send_json({"error": str(error)}, error.status)
        else:
            print("Unhandled error:", repr(error))
            self.send_json({"error": "服务器内部错误"}, 500)

    def do_GET(self) -> None:
        path, segments, query = self.route()
        try:
            if path == "/" or path == "/index.html":
                self.send_text_file(BASE_DIR / "index.html")
                return
            if path in {"/styles.css", "/app.js"}:
                self.send_text_file(BASE_DIR / path.lstrip("/"))
                return
            if path == "/api/health":
                self.send_json({"ok": True, "service": "warehouse-sync", "version": self.store.current_version()})
                return
            if path == "/api/summary":
                self.send_json(self.store.summary())
                return
            if path == "/api/parts":
                self.send_json({"items": self.store.list_parts(
                    (query.get("search") or [""])[0],
                    (query.get("warehouse") or [""])[0],
                    (query.get("status") or [""])[0],
                ), "version": self.store.current_version()})
                return
            if len(segments) == 2 and segments[0] == "api" and segments[1] == "audit":
                self.send_json({"items": self.store.audit(int((query.get("limit") or [50])[0]))})
                return
            if len(segments) == 2 and segments[0] == "api" and segments[1] == "sync":
                since = as_int((query.get("since_version") or [0])[0], "since_version")
                self.send_json({"current_version": self.store.current_version(), "changes": self.store.changes_since(since)})
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)

    def do_POST(self) -> None:
        path, segments, _ = self.route()
        try:
            payload = self.read_json()
            operator = self.operator(payload)
            if path == "/api/parts":
                self.send_json(self.store.create_part(payload, operator), 201)
                return
            if len(segments) == 4 and segments[0] == "api" and segments[1] == "parts" and segments[3] == "movements":
                self.send_json(self.store.add_movement(as_int(segments[2], "part_id", 1), payload, operator), 201)
                return
            if path == "/api/sync":
                self.send_json(self.store.sync(payload))
                return
            if path == "/api/compare":
                records = payload.get("records")
                if not isinstance(records, list):
                    raise AppError("records 必须是数组")
                self.send_json(self.store.compare_external(records))
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)

    def do_PUT(self) -> None:
        path, segments, _ = self.route()
        try:
            payload = self.read_json()
            if len(segments) == 3 and segments[0] == "api" and segments[1] == "parts":
                self.send_json(self.store.update_part(as_int(segments[2], "part_id", 1), payload, self.operator(payload)))
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)

    def do_DELETE(self) -> None:
        path, segments, _ = self.route()
        try:
            if len(segments) == 3 and segments[0] == "api" and segments[1] == "parts":
                self.send_json(self.store.delete_part(as_int(segments[2], "part_id", 1), self.operator()))
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)


def build_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, db_path: str | Path | None = None) -> ThreadingHTTPServer:
    store = WarehouseStore(db_path or os.environ.get("WAREHOUSE_DB", DEFAULT_DB_PATH))

    class BoundHandler(WarehouseHandler):
        pass

    BoundHandler.store = store
    server = ThreadingHTTPServer((host, port), BoundHandler)
    server.warehouse_store = store  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="仓库零部件同步服务")
    parser.add_argument("--host", default=os.environ.get("WAREHOUSE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WAREHOUSE_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--db", default=os.environ.get("WAREHOUSE_DB", str(DEFAULT_DB_PATH)))
    args = parser.parse_args()
    server = build_server(args.host, args.port, args.db)
    print_startup_info(args.host, server.server_address[1], args.db)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
