"""仓库零部件同步服务（v4）。

仅使用 Python 标准库，便于在内网电脑或小型服务器上直接运行。
v3 新增：管理员口令保护、审计分页/筛选、盘点调整、CSV 导出/导入、
数据库备份/恢复、示例数据、二维码、更多字段、金额统计等。
v4 新增：公司本地数据库只读适配器（SQLite 文件 / JSON / CSV）、可保存的字段映射配置、
逐字段差异对比视图（页面内）、人工确认后按选中项导入（带版本冲突保护），
全程只读外部数据源，绝不修改公司原数据库。
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import uuid
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import external_db
from external_db import AppError, EXTERNAL_FIELDS, FIELD_LABELS


APP_VERSION = "4.0.0"
BASE_DIR = Path(__file__).resolve().parent
# PyInstaller 冻结后：静态资源在 _MEIPASS(临时目录)，但数据库应放在 exe 同目录，避免退出即丢数据
DATA_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BASE_DIR
DEFAULT_DB_PATH = DATA_DIR / "warehouse.db"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
ALLOWED_MOVEMENT_KINDS = {"inbound", "outbound", "loss"}
EXTRA_PART_COLUMNS = {
    "unit": "TEXT NOT NULL DEFAULT '件'",
    "unit_price": "REAL NOT NULL DEFAULT 0",
    "supplier": "TEXT NOT NULL DEFAULT ''",
    "location": "TEXT NOT NULL DEFAULT ''",
    "note": "TEXT NOT NULL DEFAULT ''",
}
AUDIT_ACTION_LABELS = {
    "create": "新增零部件",
    "update": "更新零部件",
    "delete": "删除零部件",
    "movement": "登记库存变更",
    "adjust": "盘点调整",
    "restore": "恢复备份",
    "import": "导入 CSV",
    "external_sync": "外部数据库导入",
}


class ConflictError(AppError):
    status = 409


class NotFoundError(AppError):
    status = 404


class AuthError(AppError):
    status = 401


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
        if parsed.version == 4 and not parsed.is_loopback and not parsed.is_unspecified and not parsed.is_link_local:
            addresses.append(str(parsed))

    def sort_key(value: str) -> tuple[int, tuple[int, ...]]:
        parsed = ipaddress.ip_address(value)
        return (0 if parsed.is_private else 1, tuple(int(part) for part in value.split(".")))

    return sorted(set(addresses), key=sort_key)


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


def print_startup_info(host: str, port: int, db_path: str | Path, auth_required: bool = False) -> None:
    """打印本机和局域网访问说明，避免用户需要猜测手机访问地址。"""
    print(f"Warehouse Sync v{APP_VERSION} running on {host}:{port}")
    print("可访问地址：")
    for url in reachable_urls(host, port):
        print(f"  {url}")
    print("手机访问：让手机与本机连接同一个 Wi-Fi，在手机浏览器打开上面的 LAN IPv4 地址（或扫描页面里的二维码）。")
    print("如果无法打开，请确认 Windows 防火墙允许本程序通过该端口，并确认两台设备在同一局域网。")
    print(f"管理员口令：{'已启用（修改数据需要解锁）' if auth_required else '未设置（同局域网内任何人都可以修改，建议加 --password）'}")
    print(f"SQLite database: {db_path}")


def as_int(value: Any, field: str, minimum: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{field} 必须是整数") from exc
    if number < minimum:
        raise AppError(f"{field} 不能小于 {minimum}")
    return number


def as_number(value: Any, field: str, minimum: float = 0.0) -> float:
    if value in (None, ""):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{field} 必须是数字") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise AppError(f"{field} 必须是数字")
    if number < minimum:
        raise AppError(f"{field} 不能小于 {minimum}")
    return round(number, 2)


def as_strict_int(value: Any, field: str, minimum: int = 0) -> int:
    """严格整数解析：拒绝 3.9、1e3、空白等模糊输入，避免静默截断。"""
    text = str(value if value is not None else "").strip()
    if not text or not re.fullmatch(r"[+-]?\d+", text):
        raise AppError(f"{field} 必须是非负整数")
    number = int(text)
    if number < minimum:
        raise AppError(f"{field} 不能小于 {minimum}")
    return number


def as_text(value: Any, field: str, required: bool = False) -> str:
    text = str(value if value is not None else "").strip()
    if required and not text:
        raise AppError(f"{field} 不能为空")
    return text


# ---------------------------------------------------------------------------
# 管理员口令 / 签名令牌
# ---------------------------------------------------------------------------


class AuthManager:
    """口令只用于换取 HMAC 签名令牌，之后的写请求不再携带明文口令。"""

    TOKEN_TTL_SECONDS = 12 * 3600

    def __init__(self, password: str | None = None, secret: bytes | None = None):
        self.password = password or None
        self.secret = secret or secrets.token_bytes(32)

    @property
    def required(self) -> bool:
        return bool(self.password)

    def login(self, password: Any) -> dict[str, Any]:
        candidate = str(password or "")
        if not self.required or not hmac.compare_digest(candidate.encode("utf-8"), self.password.encode("utf-8")):
            raise AuthError("管理员口令不正确")
        expires = int(time.time()) + self.TOKEN_TTL_SECONDS
        signature = hmac.new(self.secret, str(expires).encode("ascii"), hashlib.sha256).hexdigest()
        return {"token": f"{expires}.{signature}", "expires_in": self.TOKEN_TTL_SECONDS}

    def verify(self, token: str | None) -> bool:
        if not self.required:
            return True
        if not token or "." not in token:
            return False
        expires_text, signature = token.split(".", 1)
        try:
            expires = int(expires_text)
        except ValueError:
            return False
        if expires < int(time.time()):
            return False
        expected = hmac.new(self.secret, str(expires).encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)


# ---------------------------------------------------------------------------
# 纯本地二维码生成（字节模式，纠错等级 M，支持版本 1~10）
# ---------------------------------------------------------------------------

# 每个版本（1~10）的纠错等级 M 参数：(每块纠错码字数, [(块数, 每块数据码字数), ...])
QR_M_BLOCKS: dict[int, tuple[int, list[tuple[int, int]]]] = {
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
}
QR_ALIGN: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}


def _gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    value = 1
    for index in range(255):
        exp[index] = value
        log[value] = index
        value <<= 1
        if value & 0x100:
            value ^= 0x11D
    for index in range(255, 512):
        exp[index] = exp[index - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    polynomial = [1]
    for index in range(degree):
        factor = [1, _GF_EXP[index]]
        result = [0] * (len(polynomial) + 1)
        for i, coefficient in enumerate(polynomial):
            for j, factor_coefficient in enumerate(factor):
                result[i + j] ^= _gf_mul(coefficient, factor_coefficient)
        polynomial = result
    return polynomial


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    generator = _rs_generator(degree)
    remainder = list(data) + [0] * degree
    for index in range(len(data)):
        factor = remainder[index]
        if factor == 0:
            continue
        for offset, coefficient in enumerate(generator):
            remainder[index + offset] ^= _gf_mul(coefficient, factor)
    return remainder[-degree:]


def _bch_format(ec_bits: int, mask: int) -> int:
    data = (ec_bits << 3) | mask
    value = data << 10
    for bit in range(4, -1, -1):
        if value & (1 << (bit + 10)):
            value ^= 0x537 << bit
    return ((data << 10) | value) ^ 0x5412


def _bch_version(version: int) -> int:
    value = version << 12
    for bit in range(5, -1, -1):
        if value & (1 << (bit + 12)):
            value ^= 0x1F25 << bit
    return (version << 12) | value


def _qr_matrix(text: str) -> list[list[bool]]:
    payload = text.encode("utf-8")
    version = None
    total_data = 0
    for candidate in range(1, 11):
        ec_len, groups = QR_M_BLOCKS[candidate]
        capacity_cw = sum(count * data_len for count, data_len in groups)
        # 4 bit 模式 + 字符计数（版本 1~9 为 8 bit；版本 10+ 为 16 bit）
        overhead_bytes = 2 if candidate <= 9 else 3
        if capacity_cw - overhead_bytes >= len(payload):
            version = candidate
            total_data = capacity_cw
            break
    if version is None:
        raise ValueError("内容过长，无法生成二维码")
    ec_len, groups = QR_M_BLOCKS[version]

    # 1) 数据比特流
    bits: list[int] = []

    def append_bits(value: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((value >> shift) & 1)

    append_bits(0b0100, 4)
    append_bits(len(payload), 8 if version <= 9 else 16)
    for byte in payload:
        append_bits(byte, 8)
    remaining = total_data * 8 - len(bits)
    append_bits(0, min(4, remaining))
    while len(bits) % 8:
        bits.append(0)
    codewords = [int("".join(str(bit) for bit in bits[i : i + 8]), 2) for i in range(0, len(bits), 8)]
    pad_byte = 0xEC
    while len(codewords) < total_data:
        codewords.append(pad_byte)
        pad_byte = 0x11 if pad_byte == 0xEC else 0xEC

    # 2) 分块、纠错、交织
    blocks: list[list[int]] = []
    position = 0
    for count, data_len in groups:
        for _ in range(count):
            blocks.append(codewords[position : position + data_len])
            position += data_len
    ecc_blocks = [_rs_remainder(block, ec_len) for block in blocks]
    final: list[int] = []
    max_data_len = max(len(block) for block in blocks)
    for index in range(max_data_len):
        for block in blocks:
            if index < len(block):
                final.append(block[index])
    for index in range(ec_len):
        for ecc in ecc_blocks:
            final.append(ecc[index])

    data_bits: list[int] = []
    for codeword in final:
        for shift in range(7, -1, -1):
            data_bits.append((codeword >> shift) & 1)

    # 3) 构建矩阵
    size = 17 + 4 * version
    matrix: list[list[bool | None]] = [[None] * size for _ in range(size)]
    function: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_function(row: int, col: int, dark: bool) -> None:
        if 0 <= row < size and 0 <= col < size:
            matrix[row][col] = dark
            function[row][col] = True

    def draw_finder(top: int, left: int) -> None:
        for r in range(-1, 8):
            for c in range(-1, 8):
                rr, cc = top + r, left + c
                if not (0 <= rr < size and 0 <= cc < size):
                    continue
                dark = 0 <= r <= 6 and 0 <= c <= 6 and (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4))
                set_function(rr, cc, dark)

    draw_finder(0, 0)
    draw_finder(0, size - 7)
    draw_finder(size - 7, 0)

    for index in range(8, size - 8):
        set_function(6, index, index % 2 == 0)
        set_function(index, 6, index % 2 == 0)

    for row_center in QR_ALIGN[version]:
        for col_center in QR_ALIGN[version]:
            if (row_center == 6 and col_center == 6) or (row_center == 6 and col_center == size - 7) or (row_center == size - 7 and col_center == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_function(row_center + dr, col_center + dc, max(abs(dr), abs(dc)) != 1)

    set_function(size - 8, 8, True)  # dark module

    # 预留格式信息区域（先填 False，稍后写入真实值）
    for index in range(9):
        if not function[8][index]:
            set_function(8, index, False)
        if not function[index][8]:
            set_function(index, 8, False)
    for index in range(8):
        set_function(8, size - 1 - index, False)
    for index in range(7):
        set_function(size - 1 - index, 8, False)

    if version >= 7:
        version_bits = _bch_version(version)
        for index in range(18):
            bit = bool((version_bits >> index) & 1)
            set_function(index // 3, size - 11 + index % 3, bit)
            set_function(size - 11 + index % 3, index // 3, bit)

    # 4) 放置数据比特（右下向上/向下的 Z 字形，跳过第 6 列）
    bit_index = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                cc = col + dc
                if function[row][cc]:
                    continue
                if bit_index < len(data_bits):
                    matrix[row][cc] = bool(data_bits[bit_index])
                else:
                    matrix[row][cc] = False
                bit_index += 1
        upward = not upward
        col -= 2

    # 5) 掩码（固定掩码 0：(row + col) % 2 == 0），仅作用于非功能模块
    mask = 0
    for row in range(size):
        for col in range(size):
            if function[row][col]:
                continue
            if (row + col) % 2 == 0:
                matrix[row][col] = not matrix[row][col]

    # 6) 写入格式信息（纠错等级 M 的指示位为 00）
    format_bits = _bch_format(0b00, mask)
    for index in range(15):
        bit = bool((format_bits >> (14 - index)) & 1)
        if index < 6:
            matrix[8][index] = bit
        elif index == 6:
            matrix[8][7] = bit
        elif index == 7:
            matrix[8][8] = bit
        elif index == 8:
            matrix[7][8] = bit
        else:
            matrix[14 - index][8] = bit
        if index < 7:
            matrix[size - 1 - index][8] = bit
        else:
            matrix[8][size - 15 + index] = bit

    return [[bool(cell) for cell in row] for row in matrix]


def qr_svg(text: str, scale: int = 5, border: int = 3) -> str:
    matrix = _qr_matrix(text)
    size = len(matrix)
    dimension = (size + border * 2) * scale
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{dimension}" height="{dimension}" viewBox="0 0 {dimension} {dimension}" shape-rendering="crispEdges">',
        f'<rect width="{dimension}" height="{dimension}" fill="#ffffff"/>',
    ]
    for row in range(size):
        for col in range(size):
            if matrix[row][col]:
                x = (col + border) * scale
                y = (row + border) * scale
                parts.append(f'<rect x="{x}" y="{y}" width="{scale}" height="{scale}" fill="#142033"/>')
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 数据层
# ---------------------------------------------------------------------------


SAMPLE_PARTS = [
    ("BRG-6204", "深沟球轴承", "6204-2RS", "A区", "2026-A", 128, 60, 180, 48, 4, "运输破损", "个", 12.5, "华东轴承", "A-01-03", "常用备件"),
    ("BLT-M8-30", "六角螺栓", "M8 × 30mm", "A区", "2026-B", 42, 80, 120, 68, 10, "拣货损耗", "个", 0.35, "恒信紧固件", "A-02-01", ""),
    ("SNS-T01", "温度传感器", "PT100 / 3m", "B区", "2026-C", 16, 20, 30, 12, 2, "", "支", 86.0, "精测电子", "B-04-02", "易碎品，轻拿轻放"),
]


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
                    unit TEXT NOT NULL DEFAULT '件',
                    unit_price REAL NOT NULL DEFAULT 0,
                    supplier TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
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
                    note TEXT NOT NULL DEFAULT '',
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
                CREATE TABLE IF NOT EXISTS external_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('sqlite', 'json', 'csv')),
                    path TEXT NOT NULL DEFAULT '',
                    table_name TEXT NOT NULL DEFAULT '',
                    query TEXT NOT NULL DEFAULT '',
                    mapping TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # 旧库自动迁移：补齐新字段
            existing_parts = {row[1] for row in connection.execute("PRAGMA table_info(parts)")}
            for column, definition in EXTRA_PART_COLUMNS.items():
                if column not in existing_parts:
                    connection.execute(f"ALTER TABLE parts ADD COLUMN {column} {definition}")
            existing_movements = {row[1] for row in connection.execute("PRAGMA table_info(movements)")}
            if "note" not in existing_movements:
                connection.execute("ALTER TABLE movements ADD COLUMN note TEXT NOT NULL DEFAULT ''")
            connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('data_version', '0')")
            connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('database_epoch', ?)", (uuid.uuid4().hex,))
            if self.seed and connection.execute("SELECT COUNT(*) FROM parts").fetchone()[0] == 0:
                self._seed(connection)

    def _insert_sample(self, connection: sqlite3.Connection, sample: tuple) -> None:
        now = utc_now()
        connection.execute(
            """
            INSERT OR IGNORE INTO parts(
                code, name, spec, warehouse, batch, stock, safe_stock,
                inbound, outbound, loss, loss_reason, unit, unit_price, supplier, location, note,
                updated_at, updated_by, version, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'seed', 0, ?)
            """,
            sample + (now, now),
        )

    def _seed(self, connection: sqlite3.Connection) -> None:
        for sample in SAMPLE_PARTS:
            self._insert_sample(connection, sample)

    def load_demo(self, operator: str = "local-user") -> dict[str, Any]:
        """载入示例数据（已存在的编码会跳过），并写一条审计记录。"""
        with self._write_lock, self.connect() as connection:
            before = connection.execute("SELECT COUNT(*) FROM parts WHERE active=1").fetchone()[0]
            for sample in SAMPLE_PARTS:
                self._insert_sample(connection, sample)
            after = connection.execute("SELECT COUNT(*) FROM parts WHERE active=1").fetchone()[0]
            added = after - before
            if added:
                version = self._next_version(connection)
                self._audit(connection, "create", "demo", None, {"added": added}, operator, version)
            return {"added": added, "part_count": after, "version": self.current_version()}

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

    def _meta_value(self, connection: sqlite3.Connection, key: str, default: str = "") -> str:
        row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _list_parts_with_conn(
        self, connection: sqlite3.Connection, search: str = "", warehouse: str = "", status: str = ""
    ) -> list[dict[str, Any]]:
        clauses = ["active=1"]
        params: list[Any] = []
        if search:
            clauses.append("(code LIKE ? OR name LIKE ? OR spec LIKE ? OR supplier LIKE ? OR location LIKE ? OR note LIKE ? OR batch LIKE ?)")
            like = f"%{search}%"
            params.extend([like] * 7)
        if warehouse:
            clauses.append("warehouse=?")
            params.append(warehouse)
        if status == "low":
            clauses.append("stock <= safe_stock")
        query = "SELECT * FROM parts WHERE " + " AND ".join(clauses) + " ORDER BY stock ASC, id DESC"
        return [dict(row) for row in connection.execute(query, params).fetchall()]

    def list_parts(self, search: str = "", warehouse: str = "", status: str = "") -> list[dict[str, Any]]:
        with self.connect() as connection:
            return self._list_parts_with_conn(connection, search, warehouse, status)

    def _summary_with_conn(self, connection: sqlite3.Connection) -> dict[str, Any]:
        totals = connection.execute(
            """
            SELECT COUNT(*) AS part_count, COALESCE(SUM(stock), 0) AS total_stock,
                   COALESCE(SUM(loss), 0) AS total_loss,
                   COALESCE(SUM(stock * unit_price), 0) AS total_value,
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
            "total_value": round(float(totals["total_value"] or 0), 2),
            "low_count": totals["low_count"],
            "warehouses": warehouses,
            "loss_reasons": loss_reasons,
            "recent_movements": recent,
            "version": int(self._meta_value(connection, "data_version", "0")),
            "epoch": self._meta_value(connection, "database_epoch", ""),
        }

    def summary(self) -> dict[str, Any]:
        with self.connect() as connection:
            return self._summary_with_conn(connection)

    def epoch(self) -> str:
        with self.connect() as connection:
            return self._meta_value(connection, "database_epoch", "")

    def dashboard(self, audit_limit: int = 6) -> dict[str, Any]:
        """在同一个只读事务里取回概览、零部件列表和最近审计，保证彼此来自同一快照。"""
        with self.connect() as connection:
            connection.execute("BEGIN")
            try:
                summary = self._summary_with_conn(connection)
                parts = self._list_parts_with_conn(connection)
                audit = self._audit_with_conn(connection, audit_limit, 0, "")
                return {
                    "version": summary["version"],
                    "epoch": summary["epoch"],
                    "summary": summary,
                    "parts": parts,
                    "audit": audit,
                }
            finally:
                connection.rollback()

    def sync_state(self, since_version: int) -> dict[str, Any]:
        """同一快照内返回当前版本、数据代际和增量变更。"""
        with self.connect() as connection:
            connection.execute("BEGIN")
            try:
                version = int(self._meta_value(connection, "data_version", "0"))
                epoch = self._meta_value(connection, "database_epoch", "")
                rows = connection.execute(
                    "SELECT * FROM audit_logs WHERE version>? ORDER BY version ASC, id ASC", (since_version,)
                ).fetchall()
                changes = []
                for row in rows:
                    item = dict(row)
                    try:
                        item["payload"] = json.loads(item["payload"])
                    except json.JSONDecodeError:
                        pass
                    changes.append(item)
                return {"current_version": version, "epoch": epoch, "changes": changes}
            finally:
                connection.rollback()

    def _create_part_conn(self, connection: sqlite3.Connection, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        code = as_text(payload.get("code"), "零部件编码", True)
        name = as_text(payload.get("name"), "名称", True)
        spec = as_text(payload.get("spec"), "规格")
        warehouse = as_text(payload.get("warehouse"), "仓库") or "主仓"
        batch = as_text(payload.get("batch"), "批次")
        stock = as_int(payload.get("stock", 0), "库存")
        safe_stock = as_int(payload.get("safe_stock", 0), "安全库存")
        unit = as_text(payload.get("unit"), "单位") or "件"
        unit_price = as_number(payload.get("unit_price"), "单价")
        supplier = as_text(payload.get("supplier"), "供应商")
        location = as_text(payload.get("location"), "库位")
        note = as_text(payload.get("note"), "备注")
        now = utc_now()
        version = self._next_version(connection)
        try:
            cursor = connection.execute(
                """
                INSERT INTO parts(code, name, spec, warehouse, batch, stock, safe_stock,
                    inbound, outbound, loss, loss_reason, unit, unit_price, supplier, location, note,
                    updated_at, updated_by, version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, name, spec, warehouse, batch, stock, safe_stock, stock, unit, unit_price, supplier, location, note, now, operator, version, now),
            )
        except sqlite3.IntegrityError as exc:
            raise AppError("零部件编码已存在") from exc
        part_id = cursor.lastrowid
        self._audit(connection, "create", "part", part_id, {"code": code, "name": name, "stock": stock}, operator, version)
        return dict(self._get_part_row(connection, part_id))

    def create_part(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            return self._create_part_conn(connection, payload, operator)

    def _update_part_conn(self, connection: sqlite3.Connection, part_id: int, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        row = self._get_part_row(connection, part_id)
        self._check_version(row, payload.get("version"))
        if "stock" in payload and payload.get("stock") not in (None, ""):
            submitted_stock = as_int(payload.get("stock"), "库存")
            if submitted_stock != row["stock"]:
                raise AppError("库存只能通过 入库 / 出库 / 损耗 或 盘点调整 变更，不能在编辑资料里直接修改")
        fields = {
            "code": as_text(payload.get("code", row["code"]), "零部件编码", True),
            "name": as_text(payload.get("name", row["name"]), "名称", True),
            "spec": as_text(payload.get("spec", row["spec"]), "规格"),
            "warehouse": as_text(payload.get("warehouse", row["warehouse"]), "仓库") or "主仓",
            "batch": as_text(payload.get("batch", row["batch"]), "批次"),
            "safe_stock": as_int(payload.get("safe_stock", row["safe_stock"]), "安全库存"),
            "unit": as_text(payload.get("unit", row["unit"]), "单位") or "件",
            "unit_price": as_number(payload.get("unit_price", row["unit_price"]), "单价"),
            "supplier": as_text(payload.get("supplier", row["supplier"]), "供应商"),
            "location": as_text(payload.get("location", row["location"]), "库位"),
            "note": as_text(payload.get("note", row["note"]), "备注"),
        }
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

    def update_part(self, part_id: int, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            return self._update_part_conn(connection, part_id, payload, operator)

    def _delete_part_conn(
        self, connection: sqlite3.Connection, part_id: int, operator: str = "local-user", expected_version: Any = None
    ) -> dict[str, Any]:
        row = self._get_part_row(connection, part_id)
        self._check_version(row, expected_version)
        version = self._next_version(connection)
        connection.execute(
            "UPDATE parts SET active=0, updated_at=?, updated_by=?, version=? WHERE id=?",
            (utc_now(), operator, version, part_id),
        )
        self._audit(connection, "delete", "part", part_id, {"code": row["code"], "name": row["name"], "stock": row["stock"]}, operator, version)
        return {"id": part_id, "deleted": True, "version": version, "stock": row["stock"]}

    def delete_part(self, part_id: int, operator: str = "local-user", expected_version: Any = None) -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            return self._delete_part_conn(connection, part_id, operator, expected_version)

    def _apply_movement(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        kind: str,
        quantity: int,
        reason: str,
        note: str,
        request_id: str | None,
        operator: str,
        version: int,
    ) -> dict[str, Any]:
        if kind in {"outbound", "loss"} and row["stock"] < quantity:
            raise AppError(f"库存不足，当前库存为 {row['stock']}")
        delta = quantity if kind == "inbound" else -quantity
        updates: dict[str, Any] = {"stock": row["stock"] + delta}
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
            list(updates.values()) + [now, operator, version, row["id"]],
        )
        movement_cursor = connection.execute(
            """INSERT INTO movements(part_id, kind, quantity, reason, note, operator, request_id, version, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (row["id"], kind, quantity, reason, note, operator, request_id, version, now),
        )
        return dict(connection.execute("SELECT * FROM movements WHERE id=?", (movement_cursor.lastrowid,)).fetchone())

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
        note = as_text(payload.get("note"), "备注")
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
            version = self._next_version(connection)
            movement = self._apply_movement(connection, row, kind, quantity, reason, note, request_id, operator, version)
            self._audit(
                connection,
                "movement",
                "part",
                part_id,
                {"kind": kind, "quantity": quantity, "reason": reason, "note": note},
                operator,
                version,
            )
            return {"idempotent": False, "movement": movement, "part": dict(self._get_part_row(connection, part_id))}

    def _adjust_stock_conn(self, connection: sqlite3.Connection, part_id: int, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        new_stock = as_strict_int(payload.get("stock"), "盘点后的库存", 0)
        reason = as_text(payload.get("reason"), "调整原因") or "人工盘点"
        row = self._get_part_row(connection, part_id)
        self._check_version(row, payload.get("version"))
        before = row["stock"]
        delta = new_stock - before
        if delta == 0:
            raise AppError("盘点数量与当前库存一致，无需调整")
        version = self._next_version(connection)
        kind = "inbound" if delta > 0 else "outbound"
        movement = self._apply_movement(connection, row, kind, abs(delta), f"盘点调整：{reason}", "", None, operator, version)
        self._audit(
            connection,
            "adjust",
            "part",
            part_id,
            {"before": before, "after": new_stock, "delta": delta, "reason": reason},
            operator,
            version,
        )
        return {"movement": movement, "delta": delta, "part": dict(self._get_part_row(connection, part_id))}

    def adjust_stock(self, part_id: int, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            return self._adjust_stock_conn(connection, part_id, payload, operator)

    def _audit_with_conn(self, connection: sqlite3.Connection, limit: int = 50, offset: int = 0, action: str = "") -> dict[str, Any]:
        limit = min(max(int(limit), 1), 200)
        offset = max(int(offset), 0)
        action = (action or "").strip()
        where = ""
        params: list[Any] = []
        if action:
            where = " WHERE action=?"
            params.append(action)
        total = connection.execute("SELECT COUNT(*) FROM audit_logs" + where, params).fetchone()[0]
        rows = connection.execute(
            "SELECT * FROM audit_logs" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item["payload"])
            except json.JSONDecodeError:
                pass
            result.append(item)
        return {"items": result, "total": total, "offset": offset, "limit": limit, "has_more": offset + len(result) < total}

    def audit(self, limit: int = 50, offset: int = 0, action: str = "") -> dict[str, Any]:
        with self.connect() as connection:
            return self._audit_with_conn(connection, limit, offset, action)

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
                    result = self.delete_part(as_int(operation.get("part_id"), "part_id", 1), operator, operation.get("version"))
                else:
                    raise AppError("type 必须是 create、update、movement 或 delete")
                applied.append({"index": index, "result": result})
            except AppError as exc:
                conflicts.append({"index": index, "status": exc.status, "message": str(exc)})
        current = self.current_version()
        return {
            "current_version": current,
            "epoch": self.epoch(),
            "applied": applied,
            "conflicts": conflicts,
            "changes": self.changes_since(since_version),
        }

    COMPARE_FIELDS = ("name", "spec", "warehouse", "batch", "stock", "safe_stock", "unit", "unit_price", "supplier", "location", "note")
    PART_METADATA_FIELDS = ("name", "spec", "warehouse", "batch", "safe_stock", "unit", "unit_price", "supplier", "location", "note")

    @staticmethod
    def _incoming_map(records: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(records, list):
            raise AppError("records 必须是数组")
        incoming: dict[str, dict[str, Any]] = {}
        for record in records:
            if not isinstance(record, dict) or not as_text(record.get("code"), "外部记录编码"):
                raise AppError("外部记录必须包含 code")
            code = as_text(record["code"], "外部记录编码", True)
            if code in incoming:
                raise AppError(f"外部数据存在重复编码 {code}")
            incoming[code] = record
        return incoming

    @staticmethod
    def _values_equal(field: str, local_value: Any, external_value: Any) -> bool:
        """按字段类型比较本地值与外部值，避免 "12" 与 12 被误判为差异。"""
        if field in ("stock", "safe_stock"):
            try:
                return int(float(local_value)) == int(float(external_value))
            except (TypeError, ValueError):
                return str(local_value).strip() == str(external_value).strip()
        if field == "unit_price":
            try:
                return round(float(local_value), 2) == round(float(external_value), 2)
            except (TypeError, ValueError):
                return str(local_value).strip() == str(external_value).strip()
        return str(local_value if local_value is not None else "").strip() == str(external_value if external_value is not None else "").strip()

    def compare_external(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        incoming = self._incoming_map(records)
        local = {part["code"]: part for part in self.list_parts()}
        external_only_codes = sorted(set(incoming) - set(local))
        local_only_codes = sorted(set(local) - set(incoming))
        missing_locally = [incoming[code] for code in external_only_codes]
        missing_externally = [local[code] for code in local_only_codes]
        fields = self.COMPARE_FIELDS
        changed = []
        items = []
        same_count = 0
        for code in sorted(set(local) & set(incoming)):
            differences = {
                field: {"label": FIELD_LABELS.get(field, field), "local": local[code].get(field), "external": incoming[code].get(field)}
                for field in fields
                if field in incoming[code] and not self._values_equal(field, local[code].get(field), incoming[code].get(field))
            }
            if differences:
                changed.append({"code": code, "name": local[code]["name"], "differences": differences})
                items.append({
                    "code": code, "name": local[code]["name"], "local_id": local[code]["id"],
                    "version": local[code]["version"], "status": "changed", "differences": differences,
                })
            else:
                same_count += 1
                items.append({
                    "code": code, "name": local[code]["name"], "local_id": local[code]["id"],
                    "version": local[code]["version"], "status": "same", "differences": {},
                })
        for code in external_only_codes:
            record = incoming[code]
            items.append({
                "code": code, "name": as_text(record.get("name"), "名称") or code,
                "status": "external_only", "differences": {}, "external": record,
            })
        order = {"changed": 0, "external_only": 1, "same": 2}
        items.sort(key=lambda item: (order[item["status"]], item["code"]))
        local_only = [
            {"code": part["code"], "name": part["name"], "stock": part["stock"], "warehouse": part["warehouse"]}
            for part in (local[code] for code in local_only_codes)
        ]
        return {
            "external_count": len(records),
            "local_count": len(local),
            "matched_count": len(set(local) & set(incoming)),
            "changed_count": len(changed),
            "same_count": same_count,
            "external_only_count": len(external_only_codes),
            "local_only_count": len(local_only_codes),
            "missing_locally": missing_locally,
            "missing_externally": missing_externally,
            "changed": changed,
            "items": items,
            "local_only": local_only,
            "fields": [{"field": field, "label": FIELD_LABELS.get(field, field)} for field in fields],
            "local_version": self.current_version(),
        }

    def apply_external(
        self,
        records: list[dict[str, Any]],
        selected: list[str] | None = None,
        expected_version: Any = None,
        source_label: str = "外部数据库",
        operator: str = "local-user",
    ) -> dict[str, Any]:
        """人工确认后，把外部记录中选中的编码写入本系统（新增 / 更新资料 / 盘点调整库存）。"""
        incoming = self._incoming_map(records)
        if expected_version not in (None, ""):
            expected = as_int(expected_version, "expected_local_version", 0)
            if expected != self.current_version():
                raise ConflictError("本地数据在对比后已发生变化，请重新读取并对比后再确认导入")
        comparison = self.compare_external(records)
        local = {part["code"]: part for part in self.list_parts()}
        selectable = [item["code"] for item in comparison["items"] if item["status"] in ("changed", "external_only")]
        errors: list[dict[str, Any]] = []
        if selected is None:
            chosen = set(selectable)
        else:
            if not isinstance(selected, list):
                raise AppError("selected 必须是编码数组")
            chosen = {as_text(code, "编码") for code in selected if as_text(code, "编码")}
            for code in sorted(chosen - set(incoming)):
                errors.append({"code": code, "message": f"{code} 不在本次外部数据中，已忽略"})
            chosen &= set(incoming)
        created = updated = adjusted = unchanged = 0
        applied_codes: list[str] = []
        for item in comparison["items"]:
            code = item["code"]
            if code not in chosen:
                continue
            record = incoming[code]
            try:
                if item["status"] == "external_only":
                    payload = {key: record[key] for key in ("name", "spec", "warehouse", "batch", "stock", "safe_stock", "unit", "unit_price", "supplier", "location", "note") if key in record and record[key] not in (None, "")}
                    payload["code"] = code
                    self.create_part(payload, operator)
                    created += 1
                    applied_codes.append(code)
                elif item["status"] == "changed":
                    part = local[code]
                    metadata = {
                        key: record[key]
                        for key in self.PART_METADATA_FIELDS
                        if key in record and record[key] not in (None, "")
                        and not self._values_equal(key, part.get(key), record[key])
                    }
                    current = part
                    did_update = False
                    if metadata:
                        current = self.update_part(part["id"], {**metadata, "version": part["version"]}, operator)
                        updated += 1
                        did_update = True
                    if "stock" in record and record["stock"] not in (None, "") and not self._values_equal("stock", current["stock"], record["stock"]):
                        target_stock = as_int(record["stock"], "库存")
                        if target_stock != current["stock"]:
                            self.adjust_stock(current["id"], {"stock": target_stock, "reason": f"{source_label}同步", "version": current["version"]}, operator)
                            adjusted += 1
                            did_update = True
                    if did_update:
                        applied_codes.append(code)
                else:
                    unchanged += 1
            except AppError as exc:
                errors.append({"code": code, "message": str(exc)})
        skipped = len(selectable) - len([code for code in applied_codes])
        if created or updated or adjusted:
            with self._write_lock, self.connect() as connection:
                version = self._next_version(connection)
                self._audit(
                    connection, "external_sync", "external", None,
                    {"source": source_label, "created": created, "updated": updated, "adjusted": adjusted, "applied": len(applied_codes)},
                    operator, version,
                )
        return {
            "created": created, "updated": updated, "adjusted": adjusted,
            "unchanged": unchanged, "skipped": max(skipped, 0),
            "selected_count": len(chosen), "applied_codes": applied_codes,
            "errors": errors, "local_version": self.current_version(),
        }

    # ------------------------------------------------------------------
    # 外部数据库只读读取与映射配置（v4）
    # ------------------------------------------------------------------

    def external_schema(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = as_text(payload.get("kind"), "来源类型", True).lower()
        if kind == "sqlite":
            return external_db.read_sqlite_schema(as_text(payload.get("path"), "数据库文件路径", True))
        if kind not in external_db.SUPPORTED_KINDS:
            raise AppError("不支持的来源类型，仅支持 sqlite / json / csv")
        content = payload.get("content") if isinstance(payload.get("content"), str) else ""
        path = as_text(payload.get("path"), "文件路径")
        raw = external_db.read_raw(kind, path=path, content=content, limit=5)
        return {
            "kind": kind, "columns": raw["columns"], "sample": raw["rows"][:3],
            "row_count": raw["total"], "truncated": raw["truncated"],
            "auto_mapping": external_db.auto_mapping(raw["columns"]), "readonly": True,
        }

    def read_external(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = as_text(payload.get("kind"), "来源类型", True).lower()
        if kind not in external_db.SUPPORTED_KINDS:
            raise AppError("不支持的来源类型，仅支持 sqlite / json / csv")
        path = as_text(payload.get("path"), "文件路径")
        content = payload.get("content") if isinstance(payload.get("content"), str) else ""
        table = as_text(payload.get("table") or payload.get("table_name"), "数据表")
        query = as_text(payload.get("query"), "只读查询")
        raw_limit = payload.get("limit")
        limit = external_db.DEFAULT_LIMIT if raw_limit in (None, "") else as_int(raw_limit, "limit", 1)
        raw = external_db.read_raw(kind, path=path, content=content, table=table, query=query, limit=min(limit, external_db.MAX_LIMIT))
        auto = external_db.auto_mapping(raw["columns"])
        mapping = external_db.clean_mapping(raw["columns"], payload.get("mapping"), auto=True)
        normalized = external_db.normalize_records(raw["rows"], mapping)
        return {
            "kind": kind, "columns": raw["columns"], "raw_count": raw["total"], "truncated": raw["truncated"],
            "auto_mapping": auto, "mapping": mapping,
            "field_defs": [{"field": f, "label": l, "required": r, "kind": k} for f, l, r, k in EXTERNAL_FIELDS],
            "records": normalized["records"], "mapped_count": len(normalized["records"]),
            "errors": normalized["errors"], "skipped": normalized["skipped"],
        }

    @staticmethod
    def _source_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["mapping"] = json.loads(data.get("mapping") or "{}")
        except (TypeError, ValueError):
            data["mapping"] = {}
        return data

    def list_external_sources(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute("SELECT * FROM external_sources ORDER BY id DESC").fetchall()
        return [self._source_row(row) for row in rows]

    def save_external_source(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        name = as_text(payload.get("name"), "配置名称", True)[:60]
        kind = as_text(payload.get("kind"), "来源类型", True).lower()
        if kind not in external_db.SUPPORTED_KINDS:
            raise AppError("不支持的来源类型，仅支持 sqlite / json / csv")
        path = as_text(payload.get("path"), "文件路径")[:500]
        table_name = as_text(payload.get("table") or payload.get("table_name"), "数据表")[:200]
        query = as_text(payload.get("query"), "只读查询")[:2000]
        raw_mapping = payload.get("mapping") or {}
        if not isinstance(raw_mapping, dict):
            raise AppError("mapping 必须是对象")
        valid_targets = {field for field, _, _, _ in EXTERNAL_FIELDS}
        mapping = {str(key): str(value).strip() for key, value in raw_mapping.items() if key in valid_targets and str(value or "").strip()}
        if kind == "sqlite":
            if not path:
                raise AppError("SQLite 配置需要填写数据库文件路径")
            if not table_name and not query:
                raise AppError("SQLite 配置需要选择数据表或填写只读查询")
        mapping_json = json.dumps(mapping, ensure_ascii=False)
        now = utc_now()
        with self._write_lock, self.connect() as connection:
            existing = connection.execute("SELECT id FROM external_sources WHERE name=?", (name,)).fetchone()
            if existing:
                connection.execute(
                    "UPDATE external_sources SET kind=?, path=?, table_name=?, query=?, mapping=?, updated_at=? WHERE id=?",
                    (kind, path, table_name, query, mapping_json, now, existing["id"]),
                )
                source_id = existing["id"]
            else:
                cursor = connection.execute(
                    "INSERT INTO external_sources(name, kind, path, table_name, query, mapping, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (name, kind, path, table_name, query, mapping_json, now, now),
                )
                source_id = cursor.lastrowid
            row = connection.execute("SELECT * FROM external_sources WHERE id=?", (source_id,)).fetchone()
            return self._source_row(row)

    def delete_external_source(self, source_id: int) -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            cursor = connection.execute("DELETE FROM external_sources WHERE id=?", (source_id,))
            if cursor.rowcount == 0:
                raise NotFoundError("映射配置不存在")
        return {"id": source_id, "deleted": True}

    # ------------------------------------------------------------------
    # 导出 / 导入 / 备份 / 恢复
    # ------------------------------------------------------------------

    PARTS_CSV_HEADERS = ["编码", "名称", "规格", "仓库", "批次", "库存", "安全库存", "单位", "单价", "供应商", "库位", "备注", "累计入库", "累计出库", "累计损耗", "更新时间", "版本"]

    def export_parts_csv(self) -> str:
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(self.PARTS_CSV_HEADERS)
        with self.connect() as connection:
            for row in connection.execute("SELECT * FROM parts WHERE active=1 ORDER BY id ASC"):
                writer.writerow([
                    row["code"], row["name"], row["spec"], row["warehouse"], row["batch"],
                    row["stock"], row["safe_stock"], row["unit"], row["unit_price"], row["supplier"],
                    row["location"], row["note"], row["inbound"], row["outbound"], row["loss"], row["updated_at"], row["version"],
                ])
        return output.getvalue()

    def export_movements_csv(self) -> str:
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["时间", "类型", "零部件编码", "零部件名称", "数量", "原因", "备注", "操作人"])
        labels = {"inbound": "入库", "outbound": "出库", "loss": "损耗"}
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT m.created_at, m.kind, p.code, p.name, m.quantity, m.reason, m.note, m.operator
                   FROM movements m JOIN parts p ON p.id = m.part_id ORDER BY m.id DESC"""
            ).fetchall()
        for row in rows:
            writer.writerow([
                row["created_at"], labels.get(row["kind"], row["kind"]), row["code"], row["name"],
                row["quantity"], row["reason"], row["note"], row["operator"],
            ])
        return output.getvalue()

    @staticmethod
    def _parse_csv_rows(text: str) -> list[dict[str, str]]:
        cleaned = (text or "").lstrip("\ufeff")
        aliases = {
            "code": ["code", "编码", "零部件编码", "料号"],
            "name": ["name", "名称", "零部件名称"],
            "spec": ["spec", "规格", "型号"],
            "warehouse": ["warehouse", "仓库"],
            "batch": ["batch", "批次"],
            "stock": ["stock", "库存", "数量", "件数"],
            "safe_stock": ["safe_stock", "安全库存"],
            "unit": ["unit", "单位"],
            "unit_price": ["unit_price", "单价"],
            "supplier": ["supplier", "供应商"],
            "location": ["location", "库位"],
            "note": ["note", "备注"],
            "version": ["version", "版本"],
        }
        reader = csv.DictReader(io.StringIO(cleaned))
        if not reader.fieldnames:
            raise AppError("CSV 内容为空或缺少表头")
        mapping: dict[str, str] = {}
        for field_name in reader.fieldnames:
            normalized = (field_name or "").strip().lower()
            for target, names in aliases.items():
                if normalized in [name.lower() for name in names]:
                    mapping[field_name] = target
        if "code" not in mapping.values():
            raise AppError("CSV 表头必须包含 编码(code)")
        parsed = []
        for row in reader:
            if not any((value or "").strip() for value in row.values()):
                continue
            parsed.append({mapping[key]: (value or "").strip() for key, value in row.items() if key in mapping})
        if len(parsed) > 5000:
            raise AppError("单次最多导入 5000 行")
        return parsed

    def import_parts_csv(self, text: str, operator: str = "local-user", apply_stock: bool = False) -> dict[str, Any]:
        """按行导入 CSV：每行一个 SAVEPOINT，整行全部成功才提交，失败整行回滚。

        默认只更新资料、不动库存；只有 apply_stock=True 时才按 CSV 库存做盘点调整。
        若 CSV 带「版本」列，会按导出时的版本做乐观锁校验，防止旧表覆盖新变更。
        """
        rows = self._parse_csv_rows(text)
        created = updated = adjusted = 0
        errors: list[dict[str, Any]] = []
        meta_fields = ("name", "spec", "warehouse", "batch", "safe_stock", "unit", "unit_price", "supplier", "location", "note", "version")
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for index, row in enumerate(rows, start=2):
                    code = row.get("code", "")
                    if not code:
                        errors.append({"line": index, "message": "编码为空"})
                        continue
                    connection.execute("SAVEPOINT row_import")
                    try:
                        stock_value = None
                        if row.get("stock", "") != "":
                            stock_value = as_strict_int(row["stock"], "库存", 0)
                        current_row = connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (code,)).fetchone()
                        if current_row is None:
                            payload = {key: value for key, value in row.items() if value != "" and key not in ("version", "stock")}
                            payload["stock"] = stock_value or 0
                            self._create_part_conn(connection, payload, operator)
                            created += 1
                        else:
                            metadata = {key: row[key] for key in meta_fields if key in row and row[key] != ""}
                            changed = self._update_part_conn(connection, current_row["id"], metadata, operator)
                            updated += 1
                            if apply_stock and stock_value is not None and stock_value != changed["stock"]:
                                self._adjust_stock_conn(
                                    connection,
                                    current_row["id"],
                                    {"stock": stock_value, "reason": "CSV 导入", "version": changed["version"]},
                                    operator,
                                )
                                adjusted += 1
                        connection.execute("RELEASE SAVEPOINT row_import")
                    except AppError as exc:
                        connection.execute("ROLLBACK TO SAVEPOINT row_import")
                        connection.execute("RELEASE SAVEPOINT row_import")
                        errors.append({"line": index, "code": code, "message": str(exc)})
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {"created": created, "updated": updated, "adjusted": adjusted, "errors": errors, "total": len(rows), "apply_stock": bool(apply_stock)}

    def backup_bytes(self) -> bytes:
        with self.connect() as connection:
            if hasattr(connection, "serialize"):
                return bytes(connection.serialize())
        # 回退方案：直接复制文件（确保所有事务已提交）
        with self._write_lock:
            return Path(self.db_path).read_bytes()

    def restore_from_bytes(self, data: bytes, operator: str = "local-user") -> dict[str, Any]:
        if not data.startswith(b"SQLite format 3\x00"):
            raise AppError("不是有效的 SQLite 数据库备份文件")
        db_file = Path(self.db_path)
        token = uuid.uuid4().hex
        temp_path = db_file.parent / f".restore-{token}.db"
        backup_path = db_file.parent / f".pre-restore-{token}.db"
        try:
            temp_path.write_bytes(data)
            probe = sqlite3.connect(str(temp_path))
            try:
                tables = {row[0] for row in probe.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                required = {"parts", "movements", "audit_logs", "meta"}
                if not required.issubset(tables):
                    raise AppError("备份文件缺少必要的数据表，无法恢复")
                check = probe.execute("PRAGMA integrity_check").fetchone()[0]
                if check != "ok":
                    raise AppError("备份文件校验失败，可能已损坏")
                # 先在临时副本上完成迁移与查询验证，确认兼容后再替换正式库
                part_columns = {row[1] for row in probe.execute("PRAGMA table_info(parts)")}
                for column, definition in EXTRA_PART_COLUMNS.items():
                    if column not in part_columns:
                        probe.execute(f"ALTER TABLE parts ADD COLUMN {column} {definition}")
                movement_columns = {row[1] for row in probe.execute("PRAGMA table_info(movements)")}
                if "note" not in movement_columns:
                    probe.execute("ALTER TABLE movements ADD COLUMN note TEXT NOT NULL DEFAULT ''")
                probe.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('data_version', '0')")
                probe.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('database_epoch', ?)", (uuid.uuid4().hex,))
                probe.execute("SELECT COUNT(*) FROM parts").fetchone()
                probe.execute("SELECT COUNT(*) FROM movements").fetchone()
                probe.execute("SELECT COUNT(*) FROM audit_logs").fetchone()
                probe.commit()
            finally:
                probe.close()

            with self._write_lock:
                if db_file.exists():
                    shutil.copyfile(db_file, backup_path)
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(str(db_file) + suffix)
                    if sidecar.exists():
                        sidecar.unlink()
                try:
                    os.replace(temp_path, db_file)
                    previous_seed = self.seed
                    self.seed = False
                    try:
                        self.initialize()
                    finally:
                        self.seed = previous_seed
                    new_epoch = uuid.uuid4().hex
                    with self.connect() as connection:
                        version = self._next_version(connection)
                        connection.execute("UPDATE meta SET value=? WHERE key='database_epoch'", (new_epoch,))
                        self._audit(connection, "restore", "database", None, {"size": len(data)}, operator, version)
                    return {"restored": True, "version": self.current_version(), "epoch": new_epoch}
                except Exception:
                    # 任何失败都恢复替换前的原数据库
                    if backup_path.exists():
                        try:
                            os.replace(backup_path, db_file)
                            previous_seed = self.seed
                            self.seed = False
                            try:
                                self.initialize()
                            finally:
                                self.seed = previous_seed
                        except Exception:
                            pass
                    raise
                finally:
                    if backup_path.exists():
                        try:
                            backup_path.unlink()
                        except OSError:
                            pass
        finally:
            for leftover in (temp_path, backup_path):
                if leftover.exists():
                    try:
                        leftover.unlink()
                    except OSError:
                        pass


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


class WarehouseHandler(BaseHTTPRequestHandler):
    store: WarehouseStore
    auth: AuthManager

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {format % args}")

    # -- helpers --------------------------------------------------------
    def send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body: bytes, content_type: str, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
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
        self.send_bytes(body, content_type)

    def read_json(self, max_bytes: int = 2 * 1024 * 1024) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > max_bytes:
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

    def token(self) -> str | None:
        token = self.headers.get("X-Auth-Token")
        if token:
            return token.strip()
        authorization = self.headers.get("authorization") or ""
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return None

    def require_auth(self) -> None:
        if not self.auth.verify(self.token()):
            raise AuthError("需要管理员口令：请点击右上角“解锁管理”输入口令")

    def authenticated(self) -> bool:
        return self.auth.verify(self.token())

    def route(self) -> tuple[str, list[str], dict[str, list[str]]]:
        parsed = urlparse(self.path)
        return parsed.path, [part for part in parsed.path.strip("/").split("/") if part], parse_qs(parsed.query)

    def handle_error(self, error: Exception) -> None:
        if isinstance(error, AppError):
            self.send_json({"error": str(error)}, error.status)
        else:
            print("Unhandled error:", repr(error))
            self.send_json({"error": "服务器内部错误"}, 500)

    # -- GET ------------------------------------------------------------
    def do_GET(self) -> None:
        path, segments, query = self.route()
        try:
            if path == "/" or path == "/index.html":
                self.send_text_file(BASE_DIR / "index.html")
                return
            if path in {"/styles.css", "/app.js"}:
                self.send_text_file(BASE_DIR / path.lstrip("/"))
                return
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if path == "/api/health":
                self.send_json({"ok": True, "service": "warehouse-sync", "version": self.store.current_version(), "epoch": self.store.epoch(), "app_version": APP_VERSION})
                return
            if path == "/api/dashboard":
                limit = int((query.get("audit_limit") or [6])[0] or 6)
                self.send_json(self.store.dashboard(limit))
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
            if path == "/api/audit":
                limit = int((query.get("limit") or [50])[0] or 50)
                offset = int((query.get("offset") or [0])[0] or 0)
                action = (query.get("action") or [""])[0]
                self.send_json(self.store.audit(limit, offset, action))
                return
            if path == "/api/sync":
                since = as_int((query.get("since_version") or [0])[0], "since_version")
                self.send_json(self.store.sync_state(since))
                return
            if path == "/api/auth/status":
                self.send_json({"required": self.auth.required, "authenticated": self.authenticated()})
                return
            if path == "/api/about":
                bind_host, bind_port = self.server.server_address[:2]
                self.send_json({
                    "name": "仓库同步系统",
                    "version": APP_VERSION,
                    "db_path": str(Path(self.store.db_path).resolve()),
                    "urls": reachable_urls(str(bind_host), int(bind_port)),
                    "auth_required": self.auth.required,
                    "data_version": self.store.current_version(),
                    "data_epoch": self.store.epoch(),
                    "license": "交付后由购买方用于自身业务；二次销售需获得作者同意。",
                })
                return
            if path == "/api/qr.svg":
                text = (query.get("text") or [""])[0].strip()
                if not text:
                    raise AppError("缺少 text 参数")
                if len(text.encode("utf-8")) > 250:
                    raise AppError("内容过长，无法生成二维码")
                try:
                    svg = qr_svg(text)
                except ValueError as exc:
                    raise AppError(str(exc)) from exc
                self.send_bytes(svg.encode("utf-8"), "image/svg+xml; charset=utf-8")
                return
            if path == "/api/export/parts.csv":
                text = self.store.export_parts_csv()
                self.send_bytes(text.encode("utf-8-sig"), "text/csv; charset=utf-8", extra_headers={
                    "Content-Disposition": "attachment; filename=\"parts.csv\"",
                })
                return
            if path == "/api/export/movements.csv":
                text = self.store.export_movements_csv()
                self.send_bytes(text.encode("utf-8-sig"), "text/csv; charset=utf-8", extra_headers={
                    "Content-Disposition": "attachment; filename=\"movements.csv\"",
                })
                return
            if path == "/api/backup.db":
                self.require_auth()
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                self.send_bytes(self.store.backup_bytes(), "application/octet-stream", extra_headers={
                    "Content-Disposition": f"attachment; filename=\"warehouse-backup-{stamp}.db\"",
                })
                return
            if path == "/api/external/sources":
                self.require_auth()
                self.send_json({"items": self.store.list_external_sources()})
                return
            self.send_json({"error": "接口不存在"}, 404)
        except AppError as exc:
            self.handle_error(exc)
        except Exception as exc:
            self.handle_error(exc)

    # -- POST -----------------------------------------------------------
    def do_POST(self) -> None:
        path, segments, _ = self.route()
        try:
            if path == "/api/auth/login":
                payload = self.read_json()
                self.send_json(self.auth.login(payload.get("password")))
                return
            max_bytes = 40 * 1024 * 1024 if path == "/api/restore" else (30 * 1024 * 1024 if path == "/api/external/read" else 2 * 1024 * 1024)
            payload = self.read_json(max_bytes=max_bytes)
            operator = self.operator(payload)
            if path == "/api/parts":
                self.require_auth()
                self.send_json(self.store.create_part(payload, operator), 201)
                return
            if len(segments) == 4 and segments[0] == "api" and segments[1] == "parts" and segments[3] == "movements":
                self.require_auth()
                self.send_json(self.store.add_movement(as_int(segments[2], "part_id", 1), payload, operator), 201)
                return
            if len(segments) == 4 and segments[0] == "api" and segments[1] == "parts" and segments[3] == "adjust":
                self.require_auth()
                self.send_json(self.store.adjust_stock(as_int(segments[2], "part_id", 1), payload, operator))
                return
            if path == "/api/sync":
                self.require_auth()
                self.send_json(self.store.sync(payload))
                return
            if path == "/api/compare":
                records = payload.get("records")
                if not isinstance(records, list):
                    raise AppError("records 必须是数组")
                self.send_json(self.store.compare_external(records))
                return
            if path == "/api/demo":
                self.require_auth()
                self.send_json(self.store.load_demo(operator))
                return
            if path == "/api/import/parts":
                self.require_auth()
                text = payload.get("csv")
                if not isinstance(text, str):
                    raise AppError("csv 字段必须是文本")
                self.send_json(self.store.import_parts_csv(text, operator, bool(payload.get("apply_stock", False))))
                return
            if path == "/api/restore":
                self.require_auth()
                content = payload.get("content_base64")
                if not isinstance(content, str) or not content:
                    raise AppError("缺少备份文件内容")
                try:
                    data = base64.b64decode(content, validate=True)
                except Exception as exc:
                    raise AppError("备份文件内容不是有效的 Base64") from exc
                self.send_json(self.store.restore_from_bytes(data, operator))
                return
            if path == "/api/external/schema":
                self.require_auth()
                self.send_json(self.store.external_schema(payload))
                return
            if path == "/api/external/read":
                self.require_auth()
                self.send_json(self.store.read_external(payload))
                return
            if path == "/api/external/apply":
                self.require_auth()
                self.send_json(self.store.apply_external(
                    payload.get("records"),
                    payload.get("selected"),
                    payload.get("expected_local_version"),
                    as_text(payload.get("source_label"), "来源名称") or "外部数据库",
                    operator,
                ))
                return
            if path == "/api/external/sources":
                self.require_auth()
                self.send_json(self.store.save_external_source(payload, operator), 201)
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)

    # -- PUT ------------------------------------------------------------
    def do_PUT(self) -> None:
        path, segments, _ = self.route()
        try:
            payload = self.read_json()
            if len(segments) == 3 and segments[0] == "api" and segments[1] == "parts":
                self.require_auth()
                self.send_json(self.store.update_part(as_int(segments[2], "part_id", 1), payload, self.operator(payload)))
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)

    # -- DELETE ---------------------------------------------------------
    def do_DELETE(self) -> None:
        path, segments, _ = self.route()
        try:
            if len(segments) == 3 and segments[0] == "api" and segments[1] == "parts":
                self.require_auth()
                _, _, query = self.route()
                expected_version = (query.get("version") or [None])[0]
                if expected_version in (None, ""):
                    if_match = (self.headers.get("If-Match") or "").strip().strip('"')
                    expected_version = if_match or None
                self.send_json(self.store.delete_part(as_int(segments[2], "part_id", 1), self.operator(), expected_version))
                return
            if len(segments) == 4 and segments[0] == "api" and segments[1] == "external" and segments[2] == "sources":
                self.require_auth()
                self.send_json(self.store.delete_external_source(as_int(segments[3], "source_id", 1)))
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)


def build_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    db_path: str | Path | None = None,
    password: str | None = None,
) -> ThreadingHTTPServer:
    store = WarehouseStore(db_path or os.environ.get("WAREHOUSE_DB", DEFAULT_DB_PATH))
    if password is None:
        password = os.environ.get("WAREHOUSE_PASSWORD") or None
    auth = AuthManager(password)

    class BoundHandler(WarehouseHandler):
        pass

    BoundHandler.store = store
    BoundHandler.auth = auth
    server = ThreadingHTTPServer((host, port), BoundHandler)
    server.warehouse_store = store  # type: ignore[attr-defined]
    server.warehouse_auth = auth  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="仓库零部件同步服务")
    parser.add_argument("--host", default=os.environ.get("WAREHOUSE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WAREHOUSE_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--db", default=os.environ.get("WAREHOUSE_DB", str(DEFAULT_DB_PATH)))
    parser.add_argument("--password", default=None, help="管理员口令；设置后修改数据需要先解锁（也可用环境变量 WAREHOUSE_PASSWORD）")
    args = parser.parse_args()
    server = build_server(args.host, args.port, args.db, args.password)
    print_startup_info(args.host, server.server_address[1], args.db, bool(server.warehouse_auth.required))  # type: ignore[attr-defined]
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
