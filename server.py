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
import math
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
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import external_db
from external_db import AppError, EXTERNAL_FIELDS, FIELD_LABELS


APP_VERSION = "5.14.0"
BUSINESS_TZ = timezone(timedelta(hours=8))
MAX_STOCK_QUANTITY = 1000000000
SCHEMA_VERSION = 5
SCHEMA_REVISION = "5.1"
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
    "avg_cost": "REAL NOT NULL DEFAULT 0",
    "min_stock": "INTEGER NOT NULL DEFAULT 0 CHECK(min_stock >= 0)",
    "custom_fields": "TEXT NOT NULL DEFAULT '{}'",
}
# 备份预检与实际回填复用相同条件，均价为 0 的合法零成本不参与回填。
PART_BACKFILLS = (
    ("min_stock=safe_stock", "min_stock=0 AND safe_stock>0"),
    ("avg_cost=unit_price", "avg_cost IS NULL"),
)
AUDIT_ACTION_LABELS = {
    "create": "新增零部件",
    "update": "更新零部件",
    "delete": "删除零部件",
    "movement": "登记库存变更",
    "adjust": "盘点调整",
    "restore": "恢复备份",
    "import": "导入 CSV",
    "external_sync": "外部数据库导入",
    "transfer": "库存调拨",
    "reverse": "盘点冲销",
    "inbound": "批量入库",
    "loan": "借出登记",
    "return": "归还登记",
    "adjustment": "生成盘点调整单",
    "template": "更新属性模板",
    "expire": "效期状态刷新",
    "reconcile": "库存对账修复",
    "release": "库存状态转换",
}
MOVEMENT_KINDS = ("inbound", "outbound", "loss", "transfer", "adjustment", "reversal", "loan", "return")
MOVEMENTS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
            kind TEXT NOT NULL CHECK(kind IN ('inbound','outbound','loss','transfer','adjustment','reversal','loan','return')),
            quantity INTEGER NOT NULL CHECK(quantity > 0), reason TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
            operator TEXT NOT NULL, request_id TEXT UNIQUE, version INTEGER NOT NULL, created_at TEXT NOT NULL,
            location_id INTEGER REFERENCES locations(id), target_location_id INTEGER REFERENCES locations(id),
            batch TEXT NOT NULL DEFAULT '', serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
            unit_cost REAL NOT NULL DEFAULT 0, amount REAL NOT NULL DEFAULT 0, ref_no TEXT NOT NULL DEFAULT '',
            line_freight REAL NOT NULL DEFAULT 0, line_cost REAL NOT NULL DEFAULT 0)"""
STOCK_ITEMS_TABLE_SQL = """CREATE TABLE stock_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
            location_id INTEGER NOT NULL REFERENCES locations(id), batch TEXT NOT NULL DEFAULT '',
            serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available','quarantine','expired')),
            quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0), updated_at TEXT NOT NULL,
            received_at TEXT NOT NULL DEFAULT '', unit_cost REAL, receipt_layers TEXT NOT NULL DEFAULT '[]',
            UNIQUE(part_id, location_id, batch, serial_no, expiry_date, status))"""
COUNT_LINES_TABLE_SQL = """CREATE TABLE count_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sheet_id INTEGER NOT NULL REFERENCES count_sheets(id),
            part_id INTEGER NOT NULL REFERENCES parts(id), location_id INTEGER NOT NULL REFERENCES locations(id),
            batch TEXT NOT NULL DEFAULT '', serial_no TEXT NOT NULL DEFAULT '',
            expiry_date TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'available',
            part_version INTEGER NOT NULL DEFAULT 0,
            book_quantity INTEGER NOT NULL DEFAULT 0,
            counted_quantity INTEGER, difference INTEGER, posted_quantity INTEGER NOT NULL DEFAULT 0,
            unit_cost REAL, amount REAL, movement_id INTEGER,
            UNIQUE(sheet_id, part_id, location_id, batch, serial_no, expiry_date, status))"""
ATTR_TYPES = ("text", "number", "integer", "date", "boolean", "enum")
ATTR_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fa5-]{1,40}$")
LABEL_PRESETS: dict[str, dict[str, Any]] = {
    "40x30": {"key": "40x30", "label": "40 × 30 mm", "width_mm": 40, "height_mm": 30, "qr_mm": 13, "bar_mm": 24},
    "50x30": {"key": "50x30", "label": "50 × 30 mm", "width_mm": 50, "height_mm": 30, "qr_mm": 15, "bar_mm": 28},
    "60x40": {"key": "60x40", "label": "60 × 40 mm", "width_mm": 60, "height_mm": 40, "qr_mm": 18, "bar_mm": 34},
    "70x40": {"key": "70x40", "label": "70 × 40 mm", "width_mm": 70, "height_mm": 40, "qr_mm": 20, "bar_mm": 40},
    "70x50": {"key": "70x50", "label": "70 × 50 mm", "width_mm": 70, "height_mm": 50, "qr_mm": 24, "bar_mm": 44},
}
REPLENISH_FORMULA = "建议采购量 = max(0, minimum_stock + ceil(近N天出库总量 / N × 覆盖天数) − 当前可用库存)"
OVERDUE_PATHS = {"/api/loans/overdue", "/api/export/loans-overdue.csv"}
OVERDUE_FORMULA = (
    "逾期天数 = 基准日 − 预计归还日，达到最少天数才列入。0 天含当日到期。"
    "仅统计当前未还量，按借出明细逐项减去已还量，每单只计一次。无明细的旧单按单据余额列示。"
)
ANALYTICS_BUCKETS = (("0-30", 0, 30), ("31-90", 31, 90), ("91-180", 91, 180), ("180+", 181, None))
EXPIRY_PATHS = {"/api/expiry/alerts", "/api/export/expiry-alerts.csv"}
MAX_SAFE_INTEGER = 2**53 - 1
MAX_FEFO_QUANTITY = MAX_SAFE_INTEGER
PLANNING_DEFAULTS = {
    "demand-forecast": {"days": 90, "horizon": 14, "alpha": "0.30", "min_history": 7, "location_id": None},
    "stockout-risk": {"days": 90, "alpha": "0.30", "min_history": 7, "lead_days": 7,
                      "review_days": 14, "safety_days": 3, "location_id": None},
    "supplier-scorecard": {"days": 90, "top_n": None, "min_sku": 1},
    "cycle-count-plan": {"as_of": None, "a_days": 7, "b_days": 14, "c_days": 30, "lookback_days": 180,
                         "horizon_days": 30, "include_never_counted": True, "location_id": None},
}
PLANNING_PATHS = {path for kind in PLANNING_DEFAULTS
                  for path in (f"/api/analytics/{kind}", f"/api/export/{kind}.csv")}
PLANNING_COLUMNS = {
    "demand-forecast": ("product_id", "code", "name", "unit", "history_days", "nonzero_days", "total_outbound",
                        "avg_daily", "last_outbound_date", "level", "forecast_daily", "forecast_total", "mae",
                        "rmse", "mape_pct", "bias", "status", "reason"),
    "stockout-risk": ("product_id", "code", "name", "unit", "stock", "level", "forecast_daily",
                      "safety_stock_units", "reorder_point_units", "target_units", "suggested_order_units",
                      "days_covered", "status", "reason"),
    "supplier-scorecard": ("supplier", "sku_count", "stock_sku_count", "stock_qty", "stock_value_cents",
                            "missing_cost_sku_count", "outbound_qty", "outbound_sku_count", "no_outbound_sku_count",
                            "stockout_sku_count", "last_inbound_date", "sku_share_pct", "value_share_pct"),
    "cycle-count-plan": ("product_id", "code", "name", "abc_class", "stock", "amount_cents", "interval_days",
                         "last_count_date", "next_due_date", "overdue_days", "status", "in_window", "priority_score"),
}
RISK_STATUSES = ("out_of_stock", "critical", "warning", "ok", "insufficient_history")
AVAILABLE_STOCK_SQL = "status='available' AND (expiry_date='' OR expiry_date>=?)"
VALID_MOVEMENT_SQL = """m.id NOT IN (
    SELECT l.movement_id FROM count_lines l JOIN count_sheets s ON s.id=l.sheet_id
    WHERE l.movement_id IS NOT NULL AND (s.status<>'posted' OR s.reversed_at<>''))"""
UTILIZATION_PATHS = {"/api/analytics/location-utilization", "/api/export/location-utilization.csv"}
STOCK_ANALYSIS_PATHS = {"/api/analytics/slow-moving", "/api/export/slow-moving.csv",
                        "/api/analytics/stock-flow", "/api/export/stock-flow.csv",
                        "/api/analytics/aging", "/api/export/aging.csv",
                        "/api/analytics/loans-outstanding", "/api/export/loans-outstanding.csv",
                        "/api/analytics/count-variance", "/api/export/count-variance.csv",
                        "/api/analytics/inventory-provision", "/api/export/inventory-provision.csv",
                        "/api/analytics/replenishment", "/api/export/replenishment.csv",
                        "/api/analytics/transfer-suggestions", "/api/export/transfer-suggestions.csv"} | PLANNING_PATHS
EXPIRY_BUCKETS = ("expired", "d0_30", "d31_60", "d61_90", "ok")
EXPIRY_FORMULA = (
    "剩余天数 = 效期 − 基准日。只统计当前可用状态且效期有效的库存明细。"
    "预警含已过期及窗口内到期的明细。窗口外或超过 90 天归入其他，超过 90 天仍按窗口判断是否预警。"
)
# 借出时已从库存单元扣除实物。这里不能调用会刷新过期状态的库存分布查询。
AVAILABLE_BATCHES_SQL = """
    FROM stock_items s JOIN parts p ON p.id=s.part_id JOIN locations l ON l.id=s.location_id
    WHERE p.active=1 AND l.active=1 AND s.status='available' AND s.quantity>0
"""


class ConflictError(AppError):
    status = 409


class NotFoundError(AppError):
    status = 404


class CapacityError(ConflictError):
    """容量冲突必须回滚整单，包括 CSV 中已成功处理的其他行。"""


class AuthError(AppError):
    status = 401


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def business_date(value: Any) -> date | None:
    """纯日期保持原义，旧无偏移时间按 UTC 兼容，所有时间戳转东八区。"""
    text = str(value or "").strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(BUSINESS_TZ).date()
    except (ValueError, OverflowError):
        return None


def business_day_sql(value: Any) -> str | None:
    day = business_date(value)
    return day.isoformat() if day else None


class ExactSum:
    """使用 Python 整数累计，超过 SQLite 返回整数范围时保留十进制文本。"""
    def __init__(self):
        self.total = None

    def step(self, value):
        if value is not None:
            self.total = (self.total or 0) + value

    def finalize(self):
        if isinstance(self.total, int) and not -(2**63) <= self.total < 2**63:
            return str(self.total)
        return self.total


def configure_queries(connection: sqlite3.Connection) -> None:
    connection.create_function("business_day", 1, business_day_sql, deterministic=True)
    connection.create_aggregate("SUM", 1, ExactSum)


def json_safe_numbers(value: Any) -> Any:
    """旧库超大整数以十进制字符串传输，避免浏览器再次舍入。"""
    if type(value) is int and abs(value) > MAX_SAFE_INTEGER:
        return str(value)
    if isinstance(value, dict):
        return {key: json_safe_numbers(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe_numbers(item) for item in value]
    return value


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
    if isinstance(value, bool):
        raise AppError(f"{field} 必须是整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", value.strip()):
        number = int(value.strip())
    else:
        raise AppError(f"{field} 必须是整数")
    if number > 2**63 - 1:
        raise AppError(f"{field} 超出整数范围")
    if number < minimum:
        raise AppError(f"{field} 不能小于 {minimum}")
    if field in {"库存", "安全库存", "最低库存", "数量", "盘点后的库存", "转换数量", "借出数量", "归还数量", "实盘数量"} and number > MAX_STOCK_QUANTITY:
        raise AppError(f"{field} 不能超过 {MAX_STOCK_QUANTITY}")
    return number


def as_number(value: Any, field: str, minimum: float = 0.0) -> float:
    if value in (None, ""):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AppError(f"{field} 必须是数字") from exc
    if isinstance(value, bool) or number != number or number in (float("inf"), float("-inf")):
        raise AppError(f"{field} 必须是数字")
    if number < minimum:
        raise AppError(f"{field} 不能小于 {minimum}")
    return round(number, 2)


def as_cost(value: Any, field: str = "单价") -> Decimal:
    """解析有限的非负金额，保留入库使用的六位小数精度。"""
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
        return amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    except (ValueError, InvalidOperation) as exc:
        raise AppError(f"{field}必须是有限的非负金额") from exc


def as_price(value: Any, field: str = "单价") -> float:
    """两位小数价格（元）：按十进制四舍五入（ROUND_HALF_UP），2.675 → 2.68，避免二进制浮点半偶数误差。"""
    if value in (None, ""):
        return 0.0
    if isinstance(value, bool):
        raise AppError(f"{field} 必须是数字")
    try:
        amount = Decimal(str(value).strip() if isinstance(value, str) else str(value))
    except (InvalidOperation, ValueError) as exc:
        raise AppError(f"{field} 必须是数字") from exc
    if not amount.is_finite():
        raise AppError(f"{field} 必须是数字")
    if amount < 0:
        raise AppError(f"{field} 不能小于 0")
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def stock_status(value: Any) -> str:
    status = as_text(value, "库存状态") or "available"
    if status not in {"available", "quarantine", "expired"}:
        raise AppError("库存状态必须是 available、quarantine 或 expired")
    return status


def as_strict_int(value: Any, field: str, minimum: int = 0) -> int:
    return as_int(value, field, minimum)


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
# 纯本地一维码 Code128（字符集 B，ASCII 32~126）+ 标签打印（v5.1）
# ---------------------------------------------------------------------------

# 107 个码字条空宽度序列：0~102 为数据码字，103=StartA，104=StartB，105=StartC，106=Stop
CODE128_PATTERNS = (
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312", "132212", "221213",
    "221312", "231212", "112232", "122132", "122231", "113222", "123122", "123221", "223211", "221132",
    "221231", "213212", "223112", "312131", "311222", "321122", "321221", "312212", "322112", "322211",
    "212123", "212321", "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121", "313121", "211331",
    "231131", "213113", "213311", "213131", "311123", "311321", "331121", "312113", "312311", "332111",
    "314111", "221411", "431111", "111224", "111422", "121124", "121421", "141122", "141221", "112214",
    "112412", "122114", "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112", "421211", "212141",
    "214121", "412121", "111143", "111341", "131141", "114113", "114311", "411113", "411311", "113141",
    "114131", "311141", "411131", "211412", "211214", "211232", "2331112",
)


def code128_pattern(text: str) -> list[int]:
    """返回 Code128B 的条空宽度序列（以条开始，条空交替）。"""
    if not isinstance(text, str) or not text:
        raise AppError("一维码内容不能为空")
    values: list[int] = []
    for char in text:
        code = ord(char)
        if code < 32 or code > 126:
            raise AppError("一维码（Code128B）仅支持 ASCII 32~126 字符，中文请使用二维码")
        values.append(code - 32)
    symbols = [104] + values  # StartB = 104
    checksum = symbols[0]
    for position, value in enumerate(values, start=1):
        checksum += value * position
    symbols.append(checksum % 103)
    symbols.append(106)
    widths: list[int] = []
    for symbol in symbols:
        widths.extend(int(digit) for digit in CODE128_PATTERNS[symbol])
    return widths


def code128_svg(text: str, height: int = 44, module: int = 2, quiet: int = 8) -> str:
    """生成带人眼可读文字与 data-value 属性的 Code128B SVG（纯本地，无外网）。"""
    widths = code128_pattern(text)
    total_modules = sum(widths) + quiet * 2
    width = total_modules * module
    bars: list[str] = []
    x = quiet
    for index, bar_width in enumerate(widths):
        if index % 2 == 0:
            bars.append(f'<rect x="{x * module}" y="0" width="{bar_width * module}" height="{height}" fill="#111827"/>')
        x += bar_width
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    total_height = height + 18
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {total_height}" width="{width}" height="{total_height}" '
        f'role="img" aria-label="Code128 {escaped}" data-symbology="Code128" data-value="{escaped}" preserveAspectRatio="xMidYMid meet">'
        f'<rect width="{width}" height="{total_height}" fill="#ffffff"/>'
        + "".join(bars)
        + f'<text x="{width / 2:.1f}" y="{height + 14}" text-anchor="middle" font-family="Consolas, Menlo, monospace" '
        f'font-size="13" fill="#111827">{escaped}</text></svg>'
    )


def _attr_field_label(field: dict[str, Any]) -> str:
    return str(field.get("label") or field.get("key") or "")


def normalize_attr_fields(fields: Any) -> list[dict[str, Any]]:
    """校验并规范化自定义属性模板字段：[{key,label,type,required,options}]。"""
    if isinstance(fields, str):
        try:
            fields = json.loads(fields or "[]")
        except json.JSONDecodeError as exc:
            raise AppError("属性模板不是有效的 JSON") from exc
    if not isinstance(fields, list):
        raise AppError("属性模板必须是字段数组")
    if len(fields) > 50:
        raise AppError("属性模板最多 50 个字段")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in fields:
        if not isinstance(raw, dict):
            raise AppError("属性字段必须是对象")
        key = as_text(raw.get("key"), "字段名", True)
        if not ATTR_KEY_PATTERN.match(key):
            raise AppError(f"字段名「{key}」只能包含中英文、数字、下划线和短横线，长度 1~40")
        if key in seen:
            raise AppError(f"字段名「{key}」重复")
        seen.add(key)
        field_type = as_text(raw.get("type"), "字段类型") or "text"
        if field_type not in ATTR_TYPES:
            raise AppError(f"字段「{key}」类型必须是 {'/'.join(ATTR_TYPES)}")
        label = as_text(raw.get("label"), "字段显示名") or key
        required = raw.get("required", False)
        if isinstance(required, str):
            required = required.strip().lower() in {"1", "true", "yes", "是"}
        options: list[str] = []
        if field_type == "enum":
            raw_options = raw.get("options")
            if isinstance(raw_options, str):
                raw_options = [part.strip() for part in re.split(r"[,，\n]", raw_options)]
            if not isinstance(raw_options, list):
                raise AppError(f"枚举字段「{key}」必须提供 options 选项列表")
            for option in raw_options:
                text = as_text(option, "枚举选项")
                if text and text not in options:
                    options.append(text)
            if not options:
                raise AppError(f"枚举字段「{key}」至少需要一个选项")
        normalized.append({"key": key, "label": label, "type": field_type, "required": bool(required), "options": options})
    return normalized


def validate_attr_values(fields: list[dict[str, Any]], raw: Any, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """按模板校验零件自定义字段值，并返回规范化后的存储对象。"""
    if raw in (None, ""):
        raw = {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AppError("custom_fields 必须是有效的 JSON 对象") from exc
    if not isinstance(raw, dict):
        raise AppError("custom_fields 必须是 JSON 对象")
    merged: dict[str, Any] = dict(existing or {})
    merged.update(raw)
    known = {field["key"] for field in fields}
    unknown = [str(key) for key in merged if key not in known]
    if unknown:
        raise AppError("以下自定义字段未在属性模板中定义：" + "、".join(unknown[:5]))
    result: dict[str, Any] = {}
    for field in fields:
        key, label, field_type = field["key"], _attr_field_label(field), field["type"]
        value = merged.get(key, "")
        if isinstance(value, str):
            value = value.strip()
        missing = value in (None, "")
        if missing:
            if field.get("required"):
                raise AppError(f"自定义字段「{label}」为必填")
            continue
        try:
            if field_type == "text":
                result[key] = str(value)
            elif field_type == "number":
                number_value = float(value)
                if number_value != number_value or number_value in (float("inf"), float("-inf")):
                    raise ValueError
                result[key] = number_value
            elif field_type == "integer":
                if isinstance(value, bool):
                    raise ValueError
                if isinstance(value, float):
                    if not value.is_integer():
                        raise ValueError
                    result[key] = int(value)
                else:
                    text = str(value).strip()
                    if not re.fullmatch(r"[+-]?\d+", text):
                        raise ValueError
                    result[key] = int(text)
            elif field_type == "date":
                text = str(value)
                parsed = date.fromisoformat(text)
                if parsed.isoformat() != text:
                    raise ValueError
                result[key] = text
            elif field_type == "boolean":
                if isinstance(value, bool):
                    result[key] = value
                elif str(value).strip().lower() in {"true", "1", "是", "yes"}:
                    result[key] = True
                elif str(value).strip().lower() in {"false", "0", "否", "no"}:
                    result[key] = False
                else:
                    raise ValueError
            elif field_type == "enum":
                text = str(value)
                if text not in field.get("options", []):
                    raise AppError(f"自定义字段「{label}」的值必须是：{'、'.join(field.get('options', []))}")
                result[key] = text
        except AppError:
            raise
        except (TypeError, ValueError) as exc:
            type_labels = {"number": "数字", "integer": "整数", "date": "日期（YYYY-MM-DD）", "boolean": "布尔值（是/否）"}
            raise AppError(f"自定义字段「{label}」必须是{type_labels.get(field_type, field_type)}") from exc
    return result


def render_label_card(part: dict[str, Any], preset: dict[str, Any], warnings: list[str] | None = None) -> str:
    """生成单张零件标签 HTML：文字 + 二维码（纯 stdlib）+ Code128 一维码 SVG。"""
    code = str(part.get("code") or "")
    name = str(part.get("name") or "")
    spec = str(part.get("spec") or "")
    location = str(part.get("location") or "")
    unit = str(part.get("unit") or "")
    esc = lambda value: str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    qr_markup = ""
    qr_error = ""
    try:
        qr_markup = qr_svg(code, scale=3, border=2)
    except ValueError as exc:
        qr_error = str(exc)
    bar_markup = ""
    bar_error = ""
    try:
        bar_markup = code128_svg(code, height=36, module=2, quiet=6)
    except AppError as exc:
        bar_error = str(exc)
    if not qr_markup and not bar_markup:
        raise AppError(f"零件 {name} 的二维码和一维码均无法生成，请缩短或更换编码后再打印")
    if warnings is not None and (not qr_markup or not bar_markup):
        warnings.append(f"{name} 仅可扫描{'二维码' if qr_markup else '一维码'}")
    if not qr_markup:
        qr_error = "仅可扫描一维码。" + qr_error
    if not bar_markup:
        bar_error = "仅可扫描二维码。" + bar_error
    meta_parts = [part.get("spec") or "", part.get("location") or "", part.get("warehouse") or ""]
    meta = " · ".join(str(item) for item in meta_parts if item)
    return (
        f'<div class="label" style="width:{preset["width_mm"]}mm;height:{preset["height_mm"]}mm" data-code="{esc(code)}">'
        f'<div class="label-head"><div class="label-name">{esc(name)}</div><div class="label-field">库位：{esc(location or "—")}</div></div>'
        f'<div class="label-body">'
        f'<div class="label-text"><div class="label-code">{esc(code)}</div><div class="label-meta">{esc(meta or spec)}</div>'
        f'<div class="label-qty">单位：{esc(unit or "件")}</div></div>'
        f'<div class="label-qr" data-qr-text="{esc(code)}">{qr_markup or esc(qr_error)}</div>'
        f'</div>'
        f'<div class="label-barcode" data-code128-text="{esc(code)}">{bar_markup or esc(bar_error)}</div>'
        f'</div>'
    )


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
        configure_queries(connection)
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

    @contextmanager
    def _read_snapshot(self):
        with self.connect() as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            yield connection

    @staticmethod
    def _has_v50_movement_fk(connection: sqlite3.Connection) -> bool:
        # 空子表不会产生 foreign_key_check 记录，必须检查外键定义本身。
        return connection.execute("""SELECT 1 FROM sqlite_master AS t, pragma_foreign_key_list(t.name) AS fk
                                     WHERE t.type='table' AND fk."table"='movements_v50' COLLATE NOCASE
                                     LIMIT 1""").fetchone() is not None

    @classmethod
    def _v51_migration_plan(cls, connection: sqlite3.Connection) -> set[str]:
        """备份和实际重建共用同一份升级计划，检查建表前的原始结构。"""
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def columns(table: str) -> set[str]:
            return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}

        def has_unique(table: str, expected: list[str]) -> bool:
            for idx in connection.execute(f"PRAGMA index_list({table})"):
                if idx[2] and not idx[4]:
                    keys = connection.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (idx[1],))
                    if [key[0] for key in keys] == expected:
                        return True
            return False

        plan: set[str] = set()
        required = {"loans", "loan_items", "count_adjustments", "movement_items", "idempotency_requests",
                    "attr_template", "stock_items", "count_lines", "count_sheets", "movements", "watch_list"}
        if (not required.issubset(tables) or "custom_fields" not in columns("parts")
                or "batch" not in columns("count_sheets") or not {"line_freight", "line_cost"} <= columns("movements")):
            plan.add("schema")
        if "book_unit_cost" not in columns("loan_items") or "loan_item_id" not in columns("movement_items"):
            plan.add("loan_tracking")
        part_filter = " OR ".join(f"({condition})" for _, condition in PART_BACKFILLS)
        if "parts" in tables and connection.execute(f"SELECT 1 FROM parts WHERE {part_filter} LIMIT 1").fetchone():
            plan.add("part_defaults")
        movement_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='movements'").fetchone()
        if "movements_v50" in tables or (movement_sql and any(kind not in movement_sql[0] for kind in ("'loan'", "'return'"))):
            plan.add("rebuild_movements")
        if cls._has_v50_movement_fk(connection):
            plan.add("repair_movement_fks")
        dims = ["part_id", "location_id", "batch", "serial_no", "expiry_date", "status"]
        if "stock_items" in tables:
            stock_cols = columns("stock_items")
            if not has_unique("stock_items", dims) or "unit_cost" not in stock_cols:
                plan.add("rebuild_stock")
            elif "receipt_layers" not in stock_cols:
                plan.add("receipt_layers")
            if "unit_cost" in stock_cols and connection.execute(
                "SELECT 1 FROM stock_items WHERE quantity>0 AND unit_cost IS NULL LIMIT 1"
            ).fetchone():
                plan.add("costs")
            if any(not cls._valid_expiry(r[0]) for r in connection.execute(
                "SELECT DISTINCT expiry_date FROM stock_items WHERE quantity>0 AND status<>'quarantine' AND expiry_date<>''"
            )):
                plan.add("invalid_expiry")
        if {"parts", "stock_items"} <= tables and connection.execute(
            """SELECT 1 FROM parts p WHERE p.active=1 AND p.stock>0 AND NOT EXISTS
               (SELECT 1 FROM stock_items s WHERE s.part_id=p.id) LIMIT 1"""
        ).fetchone():
            plan.add("missing_stock_items")
        if "count_lines" in tables:
            line_cols = columns("count_lines")
            if "part_version" not in line_cols or not has_unique("count_lines", ["sheet_id", *dims]):
                plan.add("rebuild_counts")
            if not {"unit_cost", "amount", "movement_id"} <= line_cols:
                plan.add("snapshots")
        if "locations" in tables and connection.execute("SELECT 1 FROM locations WHERE parent_id IS NULL AND code<>'DEFAULT' LIMIT 1").fetchone():
            plan.add("parents")
        return plan

    def initialize(self) -> None:
        db_file = Path(self.db_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        existing = db_file.exists() and db_file.stat().st_size > 0
        connection = sqlite3.connect(self.db_path, timeout=30)
        configure_queries(connection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = OFF")
        # 重建父表时保持子表外键指向正式表名。
        connection.execute("PRAGMA legacy_alter_table = ON")
        try:
            connection.execute("BEGIN IMMEDIATE")
            old_schema = False
            plan: set[str] = set()
            if existing:
                row = connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
                ).fetchone()
                old_schema = not row or int(connection.execute("SELECT version FROM schema_version LIMIT 1").fetchone()[0]) < SCHEMA_VERSION
                if old_schema:
                    self._backup_before_v5(db_file)
                elif (plan := self._v51_migration_plan(connection)):
                    self._backup_before(db_file, "v5.1")
            self._create_v5_schema(connection)
            current = connection.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
            version = int(current[0]) if current else 0
            if version < SCHEMA_VERSION:
                self._migrate_to_v5(connection, version)
                plan = self._v51_migration_plan(connection)
            self._ensure_v51_schema(connection, plan)
            connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_business_date ON movements(date(created_at,'+8 hours'),part_id,id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_part_origin ON audit_logs(entity_type,action,entity_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_count_business_date ON count_sheets(date(snapshot_at,'+8 hours'),id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_outbound_analysis ON movements(kind,date(created_at,'+8 hours'),id)")
            connection.execute(
                "INSERT INTO schema_version(id, version, updated_at) VALUES(1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET version=excluded.version, updated_at=excluded.updated_at",
                (SCHEMA_VERSION, utc_now()),
            )
            connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('data_version', '0')")
            epoch_row = connection.execute("SELECT value FROM meta WHERE key='database_epoch'").fetchone()
            if not epoch_row:
                connection.execute("INSERT INTO meta(key, value) VALUES('database_epoch', '1')")
            elif old_schema or plan:
                try:
                    next_epoch = int(epoch_row[0]) + 1
                except (TypeError, ValueError):
                    next_epoch = 2
                connection.execute("UPDATE meta SET value=? WHERE key='database_epoch'", (str(next_epoch),))
            seed_parts = self.seed and connection.execute("SELECT COUNT(*) FROM parts").fetchone()[0] == 0
            if seed_parts:
                self._seed(connection)
            if seed_parts or "part_defaults" in plan:
                for assignment, condition in PART_BACKFILLS:
                    connection.execute(f"UPDATE parts SET {assignment} WHERE {condition}")
            self._backfill_stock_items(connection)
            self._backfill_stock_item_costs(connection)
            if "invalid_expiry" in plan:
                self._quarantine_invalid_expiry_conn(connection)
            # P0-3：启动对账先刷新过期状态（同维度已有 expired 行时合并数量，不触发唯一冲突）并做一致性修复
            today = date.fromisoformat(WarehouseStore._today()).isoformat()
            self._refresh_expired_conn(connection)
            repaired: list[dict[str, Any]] = []
            for row in connection.execute("SELECT id,stock FROM parts WHERE active=1").fetchall():
                total = connection.execute(
                    "SELECT COALESCE(SUM(quantity),0) FROM stock_items WHERE part_id=? AND status='available' AND (expiry_date='' OR expiry_date>=?)",
                    (row[0], today),
                ).fetchone()[0]
                new_stock = int(total or 0)
                if 0 <= new_stock < 2**63 and new_stock != int(row[1] or 0):
                    repaired.append({"part_id": row[0], "old_stock": int(row[1] or 0), "new_stock": new_stock})
                    connection.execute("UPDATE parts SET stock=? WHERE id=?", (new_stock, row[0]))
            if repaired:
                version = self._next_version(connection)
                connection.execute(
                    f"UPDATE parts SET version=? WHERE id IN ({','.join('?' * len(repaired))})",
                    [version] + [item["part_id"] for item in repaired],
                )
                self._audit(connection, "reconcile", "database", None, {"repaired": repaired}, "system", version)
            if plan & {"rebuild_movements", "repair_movement_fks"}:
                violation = connection.execute("PRAGMA foreign_key_check").fetchone()
                if violation:
                    raise sqlite3.IntegrityError(f"流水迁移后外键检查失败：{tuple(violation)}")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _backup_before(db_file: Path, tag: str) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = db_file.with_name(f"{db_file.name}.bak-{tag}-{stamp}")
        # 用单独的读取连接获取已提交快照，包含 WAL 中尚未写回主文件的数据。
        with closing(sqlite3.connect(db_file)) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        return backup

    @staticmethod
    def _backup_before_v5(db_file: Path) -> Path:
        return WarehouseStore._backup_before(db_file, "v5")

    @staticmethod
    def _rebuild_movements(connection: sqlite3.Connection) -> None:
        """在启动事务内先复制再切换，正式表名始终留给子表引用。"""
        objects = connection.execute("""SELECT sql FROM sqlite_master WHERE tbl_name='movements'
                                        AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
        connection.execute(MOVEMENTS_TABLE_SQL.replace("IF NOT EXISTS movements", "movements_new", 1))
        columns = [r[1] for r in connection.execute("PRAGMA table_info(movements_new)")]
        for source in ("movements", "movements_v50"):
            old = {r[1] for r in connection.execute(f"PRAGMA table_info({source})")}
            if not old:
                continue
            if "id" not in old:
                raise sqlite3.IntegrityError(f"{source} 缺少流水 ID，无法安全迁移")
            shared = ", ".join(name for name in columns if name in old)
            select = f"SELECT {shared} FROM {source}"
            if source == "movements_v50":
                # 中断的复制可能只完成了一部分。仅去掉共有列完全相同的行，同 ID 异值由唯一约束阻止并回滚。
                select += f" EXCEPT SELECT {shared} FROM movements_new"
            connection.execute(f"INSERT INTO movements_new({shared}) {select}")

        # 已删除流水的 ID 也不能再次分配。
        connection.execute("""UPDATE sqlite_sequence SET seq=(SELECT MAX(seq) FROM sqlite_sequence
                              WHERE name IN ('movements','movements_v50','movements_new'))
                              WHERE name='movements_new'""")
        connection.execute("DROP TABLE IF EXISTS movements_v50")
        connection.execute("DROP TABLE movements")
        connection.execute("ALTER TABLE movements_new RENAME TO movements")
        for (sql,) in objects:
            connection.execute(sql)

    @classmethod
    def _repair_movement_fks(cls, connection: sqlite3.Connection) -> None:
        # 此时残表已合并，正式表结构完整。连续改名再改回，期间不删表、不复制数据。
        # SQLite 同步改写所有子表、视图和触发器，第二次改名将新旧两组引用一起指回正式表。
        connection.execute("PRAGMA legacy_alter_table = OFF")
        try:
            connection.execute("ALTER TABLE movements RENAME TO movements_v50")
            connection.execute("ALTER TABLE movements_v50 RENAME TO movements")
        finally:
            connection.execute("PRAGMA legacy_alter_table = ON")
        if cls._has_v50_movement_fk(connection):
            raise sqlite3.IntegrityError("流水迁移后仍有外键指向 movements_v50")

    def _ensure_v51_schema(self, connection: sqlite3.Connection, plan: set[str]) -> None:
        """v5.0 → v5.1 就地升级（幂等）：自定义属性列、盘点批次列、借出/归还流水类型、新表与库位根迁移。"""
        part_columns = {row[1] for row in connection.execute("PRAGMA table_info(parts)")}
        if "custom_fields" not in part_columns:
            connection.execute("ALTER TABLE parts ADD COLUMN custom_fields TEXT NOT NULL DEFAULT '{}'")
        sheet_columns = {row[1] for row in connection.execute("PRAGMA table_info(count_sheets)")}
        if "batch" not in sheet_columns:
            connection.execute("ALTER TABLE count_sheets ADD COLUMN batch TEXT NOT NULL DEFAULT ''")
        if "rebuild_movements" in plan:
            self._rebuild_movements(connection)
        if "repair_movement_fks" in plan:
            self._repair_movement_fks(connection)
        # 旧借单按原实物成本计价。保留空快照以区分旧单和零成本新单，不推测历史流水关联。
        if "loan_tracking" in plan:
            if "book_unit_cost" not in {r[1] for r in connection.execute("PRAGMA table_info(loan_items)")}:
                connection.execute("ALTER TABLE loan_items ADD COLUMN book_unit_cost REAL")
            if "loan_item_id" not in {r[1] for r in connection.execute("PRAGMA table_info(movement_items)")}:
                connection.execute("ALTER TABLE movement_items ADD COLUMN loan_item_id INTEGER REFERENCES loan_items(id) ON DELETE SET NULL")
        movement_columns = {row[1] for row in connection.execute("PRAGMA table_info(movements)")}
        for column, definition in (("line_freight", "REAL NOT NULL DEFAULT 0"), ("line_cost", "REAL NOT NULL DEFAULT 0")):
            if column not in movement_columns:
                connection.execute(f"ALTER TABLE movements ADD COLUMN {column} {definition}")
        # P0-2：stock_items 唯一键纳入 status 并补充 unit_cost（建新表迁移，保留旧数据，幂等）
        stock_columns = {row[1] for row in connection.execute("PRAGMA table_info(stock_items)")}
        if "rebuild_stock" in plan:
            connection.execute("ALTER TABLE stock_items RENAME TO stock_items_legacy")
            connection.execute(STOCK_ITEMS_TABLE_SQL)
            unit_cost_expr = (
                "unit_cost" if "unit_cost" in stock_columns
                else "COALESCE((SELECT COALESCE(p.avg_cost, p.unit_price, 0) FROM parts p WHERE p.id=stock_items_legacy.part_id), 0)"
            )
            layers_expr = "receipt_layers" if "receipt_layers" in stock_columns else "'[]'"
            # 显式保留原明细 id（正常一对一迁移 MIN(id) 即原 id；仅历史极端重复时才合并数量并取最小 id）
            connection.execute(f"""
                INSERT INTO stock_items(id,part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost,receipt_layers)
                SELECT MIN(id) AS id,part_id,location_id,batch,serial_no,expiry_date,status,SUM(quantity),MAX(updated_at),MIN(received_at),MAX({unit_cost_expr}),CASE WHEN COUNT(*)=1 THEN MAX({layers_expr}) ELSE '[]' END
                FROM stock_items_legacy
                GROUP BY part_id,location_id,batch,serial_no,expiry_date,status
            """)
            connection.execute("DROP TABLE stock_items_legacy")
            connection.execute("DELETE FROM sqlite_sequence WHERE name='stock_items'")
            connection.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('stock_items',(SELECT COALESCE(MAX(id),0) FROM stock_items))")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_stock_items_part ON stock_items(part_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_stock_items_location ON stock_items(location_id)")
        elif "receipt_layers" in plan:
            connection.execute("ALTER TABLE stock_items ADD COLUMN receipt_layers TEXT NOT NULL DEFAULT '[]'")
        if "rebuild_counts" in plan:
            connection.execute("ALTER TABLE count_lines RENAME TO count_lines_legacy")
            connection.execute(COUNT_LINES_TABLE_SQL)
            old_cols = {row[1] for row in connection.execute("PRAGMA table_info(count_lines_legacy)")}
            serial_expr = "serial_no" if "serial_no" in old_cols else "''"
            expiry_expr = "expiry_date" if "expiry_date" in old_cols else "''"
            status_expr = "status" if "status" in old_cols else "'available'"
            unit_cost_expr = "unit_cost" if "unit_cost" in old_cols else "NULL"
            amount_expr = "amount" if "amount" in old_cols else "NULL"
            movement_id_expr = "movement_id" if "movement_id" in old_cols else "NULL"
            # 旧数据没有有效版本快照，置 -1 作废旧绑定；新金额字段仅保留历史中确实存在的值。
            connection.execute(f"""
                INSERT INTO count_lines(id,sheet_id,part_id,location_id,batch,serial_no,expiry_date,status,part_version,book_quantity,counted_quantity,difference,posted_quantity,unit_cost,amount,movement_id)
                SELECT c.id,c.sheet_id,c.part_id,c.location_id,c.batch,{serial_expr},{expiry_expr},{status_expr},
                       -1,c.book_quantity,c.counted_quantity,c.difference,c.posted_quantity,{unit_cost_expr},{amount_expr},{movement_id_expr}
                FROM count_lines_legacy c
            """)
            connection.execute("DROP TABLE count_lines_legacy")
            # 旧草稿按真实库存重算账面量，并把单据标记为 needs_recount（需重新盘点），过账明确拒绝
            connection.execute("""
                UPDATE count_lines SET book_quantity=COALESCE((
                    SELECT SUM(s.quantity) FROM stock_items s
                    WHERE s.part_id=count_lines.part_id AND s.location_id=count_lines.location_id
                      AND s.batch=count_lines.batch AND s.serial_no=count_lines.serial_no
                      AND s.expiry_date=count_lines.expiry_date AND s.status=count_lines.status
                ),0)
                WHERE sheet_id IN (SELECT id FROM count_sheets WHERE status='draft')
            """)
            connection.execute("UPDATE count_sheets SET status='needs_recount' WHERE status='draft'")
        elif "snapshots" in plan:
            # 仅补充金额字段，无需作废已经具备完整版本快照的有效草稿。
            columns = {row[1] for row in connection.execute("PRAGMA table_info(count_lines)")}
            for column, typ in (("unit_cost", "REAL"), ("amount", "REAL"), ("movement_id", "INTEGER")):
                if column not in columns:
                    connection.execute(f"ALTER TABLE count_lines ADD COLUMN {column} {typ}")
        if plan & {"snapshots", "rebuild_counts"}:
            self._backfill_count_snapshots_conn(connection)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_part ON movements(part_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_part_date ON movements(part_id,created_at,id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_date ON movements(created_at,id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_loans_part ON loans(part_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_count_adjustments_sheet ON count_adjustments(sheet_id)")
        # 现有数据迁移：非 DEFAULT 的根库位统一挂到根库位 DEFAULT 之下
        default_row = connection.execute("SELECT id FROM locations WHERE code='DEFAULT'").fetchone()
        if default_row:
            connection.execute(
                "UPDATE locations SET parent_id=? WHERE parent_id IS NULL AND code<>'DEFAULT' AND id<>?",
                (default_row[0], default_row[0]),
            )
        connection.execute(
            "INSERT INTO meta(key, value) VALUES('schema_revision', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SCHEMA_REVISION,),
        )

    @staticmethod
    def _backfill_count_snapshots_conn(connection: sqlite3.Connection) -> None:
        # 旧流水没有库存状态，按原过账的明细 id 顺序配对，拒绝有歧义的匹配。
        for sheet in connection.execute("SELECT id,ref_no FROM count_sheets WHERE status IN ('posted','reversed')"):
            lines = connection.execute("SELECT * FROM count_lines WHERE sheet_id=? AND posted_quantity<>0 ORDER BY id", (sheet["id"],)).fetchall()
            moves = connection.execute("""SELECT * FROM movements WHERE kind='adjustment' AND reason='盘点差异'
                                          AND ref_no=? ORDER BY id""", (sheet["ref_no"],)).fetchall()
            dims = ("part_id", "location_id", "batch", "serial_no", "expiry_date")
            if len(lines) != len(moves) or any(
                abs(line["posted_quantity"]) != move["quantity"] or any(line[k] != move[k] for k in dims)
                for line, move in zip(lines, moves)
            ):
                continue
            for line, move in zip(lines, moves):
                connection.execute("""UPDATE count_lines SET unit_cost=?,amount=?,movement_id=?
                                      WHERE id=? AND movement_id IS NULL""",
                                   (move["unit_cost"], move["amount"], move["id"], line["id"]))

    @staticmethod
    def _create_v5_schema(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE IF NOT EXISTS schema_version (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, updated_at TEXT NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("""CREATE TABLE IF NOT EXISTS parts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            spec TEXT NOT NULL DEFAULT '', warehouse TEXT NOT NULL DEFAULT '主仓', batch TEXT NOT NULL DEFAULT '',
            stock INTEGER NOT NULL DEFAULT 0 CHECK(stock >= 0), safe_stock INTEGER NOT NULL DEFAULT 0 CHECK(safe_stock >= 0),
            inbound INTEGER NOT NULL DEFAULT 0 CHECK(inbound >= 0), outbound INTEGER NOT NULL DEFAULT 0 CHECK(outbound >= 0),
            loss INTEGER NOT NULL DEFAULT 0 CHECK(loss >= 0), loss_reason TEXT NOT NULL DEFAULT '',
            unit TEXT NOT NULL DEFAULT '件', unit_price REAL NOT NULL DEFAULT 0, avg_cost REAL NOT NULL DEFAULT 0,
            min_stock INTEGER NOT NULL DEFAULT 0 CHECK(min_stock >= 0), supplier TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', custom_fields TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, code TEXT NOT NULL UNIQUE,
            parent_id INTEGER REFERENCES locations(id), location_type TEXT NOT NULL DEFAULT 'bin',
            note TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)))""")
        if "capacity" not in {row[1] for row in connection.execute("PRAGMA table_info(locations)")}:
            connection.execute("ALTER TABLE locations ADD COLUMN capacity INTEGER")
        connection.execute(STOCK_ITEMS_TABLE_SQL.replace("CREATE TABLE stock_items", "CREATE TABLE IF NOT EXISTS stock_items"))
        connection.execute("""CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, entity_type TEXT NOT NULL,
            entity_id INTEGER, payload TEXT NOT NULL, operator TEXT NOT NULL, version INTEGER NOT NULL,
            created_at TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS external_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('sqlite', 'json', 'csv')),
            path TEXT NOT NULL DEFAULT '', table_name TEXT NOT NULL DEFAULT '', query TEXT NOT NULL DEFAULT '',
            mapping TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS watch_list (
            part_id INTEGER PRIMARY KEY REFERENCES parts(id), created_at TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS count_sheets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ref_no TEXT NOT NULL UNIQUE, scope TEXT NOT NULL DEFAULT 'all',
            location_id INTEGER REFERENCES locations(id), batch TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'draft',
            snapshot_version INTEGER NOT NULL, snapshot_at TEXT NOT NULL, posted_at TEXT NOT NULL DEFAULT '',
            reversed_at TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL, note TEXT NOT NULL DEFAULT '')""")
        connection.execute(COUNT_LINES_TABLE_SQL.replace("CREATE TABLE count_lines", "CREATE TABLE IF NOT EXISTS count_lines"))
        connection.execute(MOVEMENTS_TABLE_SQL)
        connection.execute("""CREATE TABLE IF NOT EXISTS movement_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, movement_id INTEGER NOT NULL REFERENCES movements(id),
            direction TEXT NOT NULL CHECK(direction IN ('out','in')), stock_item_id INTEGER,
            location_id INTEGER REFERENCES locations(id), target_location_id INTEGER REFERENCES locations(id),
            batch TEXT NOT NULL DEFAULT '', serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'available', quantity INTEGER NOT NULL CHECK(quantity>0),
            unit_cost REAL NOT NULL DEFAULT 0, received_at TEXT NOT NULL DEFAULT '',
            loan_item_id INTEGER REFERENCES loan_items(id) ON DELETE SET NULL)""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movement_items_movement ON movement_items(movement_id)")
        connection.execute("""CREATE TABLE IF NOT EXISTS idempotency_requests (
            request_id TEXT PRIMARY KEY, operation TEXT NOT NULL, request_hash TEXT NOT NULL,
            response_json TEXT NOT NULL, created_at TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS attr_template (
            id INTEGER PRIMARY KEY CHECK(id=1), fields TEXT NOT NULL DEFAULT '[]', updated_at TEXT NOT NULL DEFAULT '')""")
        connection.execute("""CREATE TABLE IF NOT EXISTS loans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ref_no TEXT NOT NULL UNIQUE,
            part_id INTEGER NOT NULL REFERENCES parts(id), quantity INTEGER NOT NULL CHECK(quantity > 0),
            returned_quantity INTEGER NOT NULL DEFAULT 0 CHECK(returned_quantity >= 0),
            location_id INTEGER REFERENCES locations(id), borrower TEXT NOT NULL, loan_date TEXT NOT NULL,
            due_date TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','partial','returned')),
            note TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT '')""")
        connection.execute("""CREATE TABLE IF NOT EXISTS loan_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, loan_id INTEGER NOT NULL REFERENCES loans(id),
            location_id INTEGER NOT NULL REFERENCES locations(id), batch TEXT NOT NULL DEFAULT '',
            serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'available', quantity INTEGER NOT NULL CHECK(quantity>0),
            returned_quantity INTEGER NOT NULL DEFAULT 0 CHECK(returned_quantity>=0),
            unit_cost REAL NOT NULL DEFAULT 0, received_at TEXT NOT NULL DEFAULT '', book_unit_cost REAL)""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_loan_items_loan ON loan_items(loan_id,id)")
        connection.execute("""CREATE TABLE IF NOT EXISTS count_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ref_no TEXT NOT NULL UNIQUE,
            sheet_id INTEGER NOT NULL REFERENCES count_sheets(id), status TEXT NOT NULL DEFAULT 'posted' CHECK(status IN ('posted','reversed')),
            total_gain_qty INTEGER NOT NULL DEFAULT 0, total_loss_qty INTEGER NOT NULL DEFAULT 0,
            gain_amount REAL NOT NULL DEFAULT 0, loss_amount REAL NOT NULL DEFAULT 0,
            lines TEXT NOT NULL DEFAULT '[]', operator TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, reversed_at TEXT NOT NULL DEFAULT '')""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_parts_active ON parts(active)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_version ON audit_logs(version)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_part ON movements(part_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_stock_items_part ON stock_items(part_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_part_date ON movements(part_id,created_at,id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_date ON movements(created_at,id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_stock_items_location ON stock_items(location_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_loans_part ON loans(part_id)")

    def _migrate_to_v5(self, connection: sqlite3.Connection, from_version: int) -> None:
        part_columns = {row[1] for row in connection.execute("PRAGMA table_info(parts)")}
        avg_cost_just_added = "avg_cost" not in part_columns
        for column, definition in EXTRA_PART_COLUMNS.items():
            if column not in part_columns:
                connection.execute(f"ALTER TABLE parts ADD COLUMN {column} {definition}")
        connection.execute("UPDATE parts SET min_stock=safe_stock WHERE min_stock=0 AND safe_stock>0")
        movement_columns = {row[1] for row in connection.execute("PRAGMA table_info(movements)")}
        movement_sql = (connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='movements'").fetchone() or [""])[0] or ""
        if "transfer" not in movement_sql:
            connection.execute("ALTER TABLE movements RENAME TO movements_v4")
            connection.execute("""CREATE TABLE movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT, part_id INTEGER NOT NULL REFERENCES parts(id),
                kind TEXT NOT NULL CHECK(kind IN ('inbound','outbound','loss','transfer','adjustment','reversal')),
                quantity INTEGER NOT NULL CHECK(quantity > 0), reason TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
                operator TEXT NOT NULL, request_id TEXT UNIQUE, version INTEGER NOT NULL, created_at TEXT NOT NULL,
                location_id INTEGER REFERENCES locations(id), target_location_id INTEGER REFERENCES locations(id),
                batch TEXT NOT NULL DEFAULT '', serial_no TEXT NOT NULL DEFAULT '', expiry_date TEXT NOT NULL DEFAULT '',
                unit_cost REAL NOT NULL DEFAULT 0, amount REAL NOT NULL DEFAULT 0, ref_no TEXT NOT NULL DEFAULT '')""")
            old_note = "note" if "note" in movement_columns else "''"
            connection.execute(f"""INSERT INTO movements(id,part_id,kind,quantity,reason,note,operator,request_id,version,created_at)
                SELECT id,part_id,kind,quantity,reason,{old_note},operator,request_id,version,created_at FROM movements_v4""")
            connection.execute("DROP TABLE movements_v4")
        else:
            for column, definition in {
                "location_id": "INTEGER REFERENCES locations(id)", "target_location_id": "INTEGER REFERENCES locations(id)",
                "batch": "TEXT NOT NULL DEFAULT ''", "serial_no": "TEXT NOT NULL DEFAULT ''", "expiry_date": "TEXT NOT NULL DEFAULT ''",
                "unit_cost": "REAL NOT NULL DEFAULT 0", "amount": "REAL NOT NULL DEFAULT 0", "ref_no": "TEXT NOT NULL DEFAULT ''",
            }.items():
                if column not in movement_columns:
                    connection.execute(f"ALTER TABLE movements ADD COLUMN {column} {definition}")
        connection.execute("INSERT OR IGNORE INTO locations(name, code, location_type, note) VALUES('默认库位', 'DEFAULT', 'default', 'v5 升级回填库位')")
        default_id = connection.execute("SELECT id FROM locations WHERE code='DEFAULT'").fetchone()[0]
        for row in connection.execute("SELECT id, stock, batch FROM parts WHERE active=1").fetchall():
            exists = connection.execute("SELECT 1 FROM stock_items WHERE part_id=? LIMIT 1", (row[0],)).fetchone()
            if not exists and row[1] > 0:
                now = utc_now()
                connection.execute("""INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at)
                    VALUES(?,?,?,?,?,'available',?,?,?)""", (row[0], default_id, row[2] or '', '', '', row[1], now, ''))
        if avg_cost_just_added:
            connection.execute("UPDATE parts SET avg_cost=unit_price WHERE avg_cost=0 AND unit_price>0")

    @staticmethod
    def _backfill_stock_items(connection: sqlite3.Connection) -> None:
        backfilled_locations = set()
        connection.execute("INSERT OR IGNORE INTO locations(name, code, location_type, note) VALUES('默认库位', 'DEFAULT', 'default', '系统默认库位')")
        default_id = connection.execute("SELECT id FROM locations WHERE code='DEFAULT'").fetchone()[0]
        for row in connection.execute("SELECT id, stock, batch, location FROM parts WHERE active=1").fetchall():
            if connection.execute("SELECT 1 FROM stock_items WHERE part_id=? LIMIT 1", (row[0],)).fetchone():
                continue
            if row[1] <= 0:
                continue
            location_code = (row[3] or "").strip() or "DEFAULT"
            connection.execute(
                "INSERT OR IGNORE INTO locations(name, code, parent_id, location_type, note) VALUES(?,?,?, 'bin', '')",
                (location_code, location_code, None if location_code == "DEFAULT" else default_id),
            )
            location_id = connection.execute("SELECT id FROM locations WHERE code=?", (location_code,)).fetchone()[0]
            now = utc_now()
            connection.execute("""INSERT OR IGNORE INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost)
                VALUES(?,?,?,?,?,'available',?,?,?,COALESCE((SELECT COALESCE(avg_cost, unit_price, 0) FROM parts WHERE id=?), 0))""",
                (row[0], location_id, row[2] or '', '', '', row[1], now, '', row[0]))
            backfilled_locations.add(location_id)
        warnings = []
        # 旧 schema 迁移也可能已创建实物行，统一纳入历史容量例外告警。
        backfilled_locations.update(row[0] for row in connection.execute(
            "SELECT DISTINCT location_id FROM stock_items WHERE quantity>0"))
        for location_id in backfilled_locations:
            state = WarehouseStore._location_capacity_conn(connection, location_id)
            if state["over_capacity"]:
                warnings.append(state)
        if warnings:
            connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('legacy_capacity_warnings',?)", (json.dumps(warnings, ensure_ascii=False),))

    def _backfill_stock_item_costs(self, connection: sqlite3.Connection) -> None:
        """迁移/启动兜底：按零件以残值法回填 quantity>0 且 unit_cost 为 NULL 的在库明细成本。

        将剩余金额按累计数量分摊到行，金额以百万分之一元计，单价保留与合并库存相同的精度。
        已填为非 NULL 的行不再改动（幂等）；若残值为负（异常数据），回退非负均价并写审计日志，不填负成本。
        """
        part_ids = [
            row[0] for row in connection.execute(
                "SELECT DISTINCT part_id FROM stock_items WHERE unit_cost IS NULL AND quantity>0 ORDER BY part_id"
            ).fetchall()
        ]
        for part_id in part_ids:
            part = connection.execute(
                "SELECT id, avg_cost, unit_price FROM parts WHERE id=?", (part_id,)
            ).fetchone()
            avg_cost = part["avg_cost"] if part is not None and part["avg_cost"] is not None else (part["unit_price"] if part is not None else 0)
            known_value = Decimal("0")
            known_qty = 0
            missing_rows: list[tuple[int, int]] = []
            for row in connection.execute(
                "SELECT id, quantity, unit_cost FROM stock_items WHERE part_id=? AND quantity>0 ORDER BY id",
                (part_id,),
            ).fetchall():
                qty = int(row["quantity"])
                if row["unit_cost"] is None:
                    missing_rows.append((int(row["id"]), qty))
                else:
                    known_value += Decimal(qty) * Decimal(str(row["unit_cost"]))
                    known_qty += qty
            missing_qty = sum(qty for _, qty in missing_rows)
            if missing_qty <= 0:
                continue
            physical_qty = known_qty + missing_qty
            book_value = Decimal(str(avg_cost or 0)) * physical_qty
            scale = 1_000_000
            book_units = int((book_value * scale).to_integral_value(rounding=ROUND_HALF_UP))
            known_units = int((known_value * scale).to_integral_value(rounding=ROUND_HALF_UP))
            remaining = book_units - known_units
            unit_costs: dict[int, float] = {}
            if remaining >= 0:
                # 相邻累计份额之差一定非负，最后一行累计值恰为全部残值。不能再把单价截成六位。
                allocated = cumulative_qty = 0
                for item_id, qty in missing_rows:
                    cumulative_qty += qty
                    cumulative = (remaining * cumulative_qty + missing_qty // 2) // missing_qty
                    unit_costs[item_id] = (cumulative - allocated) / (scale * qty)
                    allocated = cumulative
            else:
                # 已知实物成本本身超过账面，无法仅填空值同时守恒。保留历史值和原有异常审计。
                fallback = max(Decimal("0"), book_value / Decimal(physical_qty))
                fallback_cost = float(fallback.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
                for item_id, _ in missing_rows:
                    unit_costs[item_id] = fallback_cost
                version = self._next_version(connection)
                self._audit(
                    connection, "backfill_cost", "part", part_id,
                    {"reason": "known_cost_exceeds_book_value", "book_value": float(book_value), "known_value": float(known_value),
                     "missing_qty": missing_qty, "fallback_cost": fallback_cost, "needs_review": True},
                    "system", version,
                )
            connection.executemany(
                "UPDATE stock_items SET unit_cost=? WHERE id=? AND unit_cost IS NULL",
                [(unit_cost, item_id) for item_id, unit_cost in unit_costs.items()],
            )
            actual = Decimal(0)
            for item in connection.execute("SELECT id,quantity,unit_cost FROM stock_items WHERE part_id=? AND quantity>0", (part_id,)):
                if item["unit_cost"] is None or (item["id"] in unit_costs and item["unit_cost"] < 0):
                    raise ConflictError(f"零件 {part_id} 回填单价异常，请人工核对")
                actual += Decimal(str(item["unit_cost"])) * item["quantity"]
            if remaining >= 0 and (actual * scale).to_integral_value(rounding=ROUND_HALF_UP) != book_units:
                raise ConflictError(f"零件 {part_id} 成本回填后金额不符，请人工核对")

    def _insert_sample(self, connection: sqlite3.Connection, sample: tuple) -> None:
        if connection.execute("SELECT 1 FROM parts WHERE code=?", (sample[0],)).fetchone():
            return
        keys = ("code", "name", "spec", "warehouse", "batch", "stock", "safe_stock", "inbound", "outbound", "loss", "loss_reason", "unit", "unit_price", "supplier", "location", "note")
        payload = dict(zip(keys, sample))
        part = self._create_part_conn(connection, payload, "seed")
        connection.execute("UPDATE parts SET inbound=?,outbound=?,loss=?,loss_reason=? WHERE id=?",
                           (sample[7], sample[8], sample[9], sample[10], part["id"]))

    def _seed(self, connection: sqlite3.Connection) -> None:
        for sample in SAMPLE_PARTS:
            self._insert_sample(connection, sample)

    def load_demo(self, operator: str = "local-user") -> dict[str, Any]:
        """载入示例数据（已存在的编码会跳过），并写一条审计记录。"""
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            before = connection.execute("SELECT COUNT(*) FROM parts WHERE active=1").fetchone()[0]
            for sample in SAMPLE_PARTS:
                self._insert_sample(connection, sample)
            after = connection.execute("SELECT COUNT(*) FROM parts WHERE active=1").fetchone()[0]
            added = after - before
            if added:
                version = self._next_version(connection)
                self._audit(connection, "create", "demo", None, {"added": added}, operator, version)
            return {"added": added, "part_count": after, "version": int(self._meta_value(connection, "data_version", "0"))}

    @staticmethod
    def _request_hash(payload: dict[str, Any]) -> str:
        # 版本用于首次乐观锁校验。重试时只比对业务内容，忽略字段顺序。
        data = {key: value for key, value in payload.items() if key not in ("version", "request_id")}
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @classmethod
    def _idempotent_response_conn(cls,
        connection: sqlite3.Connection, request_id: str | None, operation: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        if not request_id:
            return None
        row = connection.execute("SELECT operation,request_hash,response_json FROM idempotency_requests WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            legacy = connection.execute("SELECT 1 FROM movements WHERE request_id=? LIMIT 1", (request_id,)).fetchone()
            if legacy:
                raise ConflictError("该请求编号已被旧业务使用，无法核实原请求内容，请使用新的请求编号")
            return None
        if row["operation"] != operation:
            raise ConflictError("该请求编号已用于其他业务类型")
        result = json.loads(row["response_json"])
        if operation == "transfer" and "ref_no" not in payload:
            # 兼容已有客户端重试时省略单号，显式换单号仍冲突。
            payload = {**payload, "ref_no": result["movement"]["ref_no"]}
        if cls._request_hash(payload) != row["request_hash"]:
            raise ConflictError("该请求编号已绑定不同的业务内容")
        result["idempotent"] = True
        return result

    @classmethod
    def _save_idempotency_conn(cls,
        connection: sqlite3.Connection, request_id: str | None, operation: str, payload: dict[str, Any], response: dict[str, Any]
    ) -> None:
        if not request_id:
            return
        if operation == "transfer":
            payload = {**payload, "ref_no": response["movement"]["ref_no"]}
        response_json = json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        connection.execute(
            "INSERT INTO idempotency_requests(request_id,operation,request_hash,response_json,created_at) VALUES(?,?,?,?,?)",
            (request_id, operation, cls._request_hash(payload), response_json, utc_now()),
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
        row = connection.execute("SELECT * FROM parts WHERE id=? AND active=1", (as_int(part_id, "part_id", 1),)).fetchone()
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

    @staticmethod
    def _attr_fields_conn(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        row = connection.execute("SELECT fields FROM attr_template WHERE id=1").fetchone()
        if not row:
            return []
        try:
            fields = json.loads(row["fields"] or "[]")
        except (TypeError, ValueError):
            return []
        return fields if isinstance(fields, list) else []

    @staticmethod
    def _part_custom_dict(row: Any) -> dict[str, Any]:
        try:
            value = json.loads((row["custom_fields"] if row is not None else "") or "{}")
        except (TypeError, ValueError, IndexError, KeyError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _money4(value: Any) -> float:
        return float(Decimal(str(value or 0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))

    @staticmethod
    def _money6(value: Any) -> float:
        return float(Decimal(str(value or 0)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))

    @staticmethod
    def _part_cost(row: Any) -> float:
        """P1-7：优先用移动加权均价（含合法 0.0），仅当均价未初始化（None）时才回退参考单价。"""
        avg = row["avg_cost"]
        if avg is not None:
            return float(avg)
        unit_price = row["unit_price"]
        return float(unit_price) if unit_price is not None else 0.0

    @classmethod
    def _issue_cost(cls, part: sqlite3.Row, quantity: int) -> tuple[float, float]:
        """普通出库、损耗、盘亏和借出共用移动均价，实物明细另存原成本。"""
        unit = cls._money6(cls._part_cost(part))
        return unit, cls._money6(Decimal(str(unit)) * quantity)

    @staticmethod
    def _weighted_unit_cost(q_a: int, c_a: Any, q_b: int, c_b: Any, fallback_cost: Any = None) -> float:
        """按数量加权合并单价；某方明细单价为 NULL 时取零件当前有效均价 fallback_cost 参与加权，不直接套用另一方单价。"""
        default_c = fallback_cost if fallback_cost is not None else 0
        if c_a is None:
            c_a = default_c
        if c_b is None:
            c_b = default_c
        total_q = int(q_a) + int(q_b)
        if total_q <= 0:
            return float(c_a if c_a is not None else (c_b or 0))
        ca = Decimal(str(c_a))
        cb = Decimal(str(c_b))
        return float((Decimal(int(q_a)) * ca + Decimal(int(q_b)) * cb) / Decimal(total_q))

    @classmethod
    def _part_fallback_cost_conn(cls, connection: sqlite3.Connection, part_id: int) -> float:
        row = connection.execute("SELECT avg_cost, unit_price FROM parts WHERE id=?", (part_id,)).fetchone()
        return cls._part_cost(row) if row else 0.0

    @staticmethod
    def _explicit_location_value(payload: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in payload and payload[key] not in (None, ""):
                return payload[key]
        return None

    @staticmethod
    def _today() -> str:
        return business_date(utc_now()).isoformat()

    def _ensure_location_conn(
        self, connection: sqlite3.Connection, code: str = "DEFAULT", name: str = "", parent_id: Any = None,
        location_type: str = "bin", note: str = ""
    ) -> sqlite3.Row:
        code = as_text(code, "库位编码") or "DEFAULT"
        row = connection.execute("SELECT * FROM locations WHERE code=? AND active=1", (code,)).fetchone()
        if row:
            return row
        name = as_text(name, "库位名称") or code
        if parent_id in (None, ""):
            parent = None
            if code != "DEFAULT":
                default = connection.execute("SELECT id FROM locations WHERE code='DEFAULT'").fetchone()
                parent = default["id"] if default else None
        else:
            parent = as_int(parent_id, "parent_id", 1)
        try:
            cursor = connection.execute(
                "INSERT INTO locations(name,code,parent_id,location_type,note) VALUES(?,?,?,?,?)",
                (name, code, parent, as_text(location_type, "库位类型") or "bin", as_text(note, "备注")),
            )
        except sqlite3.IntegrityError as exc:
            raise AppError("库位编码已存在") from exc
        return connection.execute("SELECT * FROM locations WHERE id=?", (cursor.lastrowid,)).fetchone()

    @staticmethod
    def _valid_expiry(value: str) -> bool:
        if not value:
            return True
        try:
            return date.fromisoformat(value).isoformat() == value
        except (TypeError, ValueError):
            return False

    def _change_row_status_conn(self, connection: sqlite3.Connection, row: sqlite3.Row, status: str) -> bool:
        target = connection.execute(
            """SELECT id FROM stock_items WHERE part_id=? AND location_id=? AND batch=? AND serial_no=?
               AND expiry_date=? AND status=?""",
            (row["part_id"], row["location_id"], row["batch"], row["serial_no"], row["expiry_date"], status),
        ).fetchone()
        if not target:
            connection.execute("UPDATE stock_items SET status=?,updated_at=? WHERE id=?", (status, utc_now(), row["id"]))
            return False
        for received, qty in self._receipt_layers(row):
            self._add_stock_item_conn(connection, row["part_id"], row["location_id"], qty, row["batch"], row["serial_no"],
                                      row["expiry_date"], status, received_at=received, unit_cost=row["unit_cost"], check_capacity=False)
        connection.execute("DELETE FROM stock_items WHERE id=?", (row["id"],))
        return True

    @staticmethod
    def _status_trace_item(row: Any, quantity: int, to_status: str) -> dict[str, Any]:
        return {"part_id": row["part_id"], "location_id": row["location_id"], "batch": row["batch"],
                "serial_no": row["serial_no"], "expiry_date": row["expiry_date"], "quantity": quantity, "unit_cost": row["unit_cost"],
                "from_status": row["status"], "to_status": to_status}

    def _quarantine_invalid_expiry_conn(self, connection: sqlite3.Connection) -> None:
        rows = connection.execute("""SELECT * FROM stock_items WHERE quantity>0 AND expiry_date<>''
                                     AND status<>'quarantine' ORDER BY id""").fetchall()
        version = self._next_version(connection)
        for row in rows:
            if self._valid_expiry(row["expiry_date"]):
                continue
            self._change_row_status_conn(connection, row, "quarantine")
            self._sync_part_stock_only_conn(connection, row["part_id"])
            connection.execute("UPDATE parts SET version=? WHERE id=?", (version, row["part_id"]))
            self._audit(connection, "quarantine", "part", row["part_id"], {
                "reason": "invalid_expiry", "expiry_date": row["expiry_date"], "quantity": row["quantity"],
                "items": [self._status_trace_item(row, row["quantity"], "quarantine")],
            }, "system", version)

    def _expire_available_rows_conn(self, connection: sqlite3.Connection) -> tuple[list[int], int]:
        rows = connection.execute(
            "SELECT * FROM stock_items WHERE quantity>0 AND status='available' AND expiry_date<>'' AND expiry_date<? ORDER BY id",
            (self._today(),),
        ).fetchall()
        physical = self._physical_totals_conn(connection)
        rows = [row for row in rows if physical.get(row["part_id"], 0) < 2**63]
        merged = sum(self._change_row_status_conn(connection, row, "expired") for row in rows)
        return sorted({row["part_id"] for row in rows}), merged

    def _refresh_expired_conn(self, connection: sqlite3.Connection) -> int:
        """P0-3：过期状态（含目标已存在 expired 行的合并）、parts.stock 合计、version 与审计在同一事务内完成。"""
        trace_items = [self._status_trace_item(row, row["quantity"], "expired") for row in connection.execute(
            "SELECT * FROM stock_items WHERE quantity>0 AND status='available' AND expiry_date<>'' AND expiry_date<? ORDER BY id",
            (self._today(),)).fetchall()]
        affected, merged_count = self._expire_available_rows_conn(connection)
        if not affected:
            return 0
        trace_items = [item for item in trace_items if item["part_id"] in affected]
        version = self._next_version(connection)
        now = utc_now()
        for part_id in affected:
            self._sync_part_stock_only_conn(connection, part_id)
            connection.execute("UPDATE parts SET updated_at=?, version=? WHERE id=?", (now, version, part_id))
        self._audit(connection, "expire", "stock", None, {"part_ids": affected, "merged_rows": merged_count, "items": trace_items}, "system", version)
        return len(affected)

    def _sync_part_stock_only_conn(self, connection: sqlite3.Connection, part_id: int) -> int:
        row = connection.execute(
            """SELECT COALESCE(SUM(quantity),0) FROM stock_items
               WHERE part_id=? AND status='available' AND (expiry_date='' OR expiry_date>=?)""",
            (part_id, self._today()),
        ).fetchone()
        stock = int(row[0] or 0)
        # 异常历史保留原缓存；展示按明细精确求和，禁止截断或写成 REAL。
        if 0 <= stock < 2**63:
            connection.execute("UPDATE parts SET stock=? WHERE id=?", (stock, part_id))
        return stock

    def _sync_part_stock_conn(self, connection: sqlite3.Connection, part_id: int) -> int:
        self._refresh_expired_conn(connection)
        return self._sync_part_stock_only_conn(connection, part_id)

    def _sync_all_stock_conn(self, connection: sqlite3.Connection) -> None:
        self._refresh_expired_conn(connection)
        for row in connection.execute("SELECT id FROM parts WHERE active=1").fetchall():
            self._sync_part_stock_only_conn(connection, row[0])

    def _resolve_location_conn(self, connection: sqlite3.Connection, value: Any, field: str = "库位", by: str = "auto") -> sqlite3.Row | None:
        """P1-8：显式库位不存在/停用返回 400；严格区分 by='id' / by='code' / auto（仅 int 按 ID，字符串按 code）。"""
        if value in (None, "") or isinstance(value, bool):
            if isinstance(value, bool):
                raise AppError(f"{field}参数无效：{value}")
            return None
        if by == "id" or (by == "auto" and isinstance(value, int)):
            try:
                loc_id = as_int(value, field, 1)
            except AppError as exc:
                raise AppError(f"{field}无效：{value}") from exc
            row = connection.execute("SELECT * FROM locations WHERE id=?", (loc_id,)).fetchone()
        else:
            row = connection.execute("SELECT * FROM locations WHERE code=?", (str(value).strip(),)).fetchone()
        if not row or not row["active"]:
            raise AppError(f"{field}不存在或已停用：{value}")
        return row

    def _resolve_location_payload_conn(self, connection: sqlite3.Connection, payload: dict[str, Any], keys: tuple[str, ...] = ("location_id", "location_code", "location"), field: str = "库位") -> sqlite3.Row | None:
        """按入参字段名严格解析库位：location_id 只按 id，location_code 只按 code，location 字符串按 code、int 按 id。"""
        if "location_id" in keys and payload.get("location_id") not in (None, ""):
            return self._resolve_location_conn(connection, payload.get("location_id"), field, by="id")
        if "location_code" in keys and payload.get("location_code") not in (None, ""):
            return self._resolve_location_conn(connection, payload.get("location_code"), field, by="code")
        raw = self._explicit_location_value(payload, "location")
        return self._resolve_location_conn(connection, raw, field, by="auto") if raw is not None else None

    def _get_location(self, connection: sqlite3.Connection, value: Any, required: bool = True) -> sqlite3.Row | None:
        if value in (None, ""):
            if required:
                raise NotFoundError("库位不存在")
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            row = connection.execute("SELECT * FROM locations WHERE id=? AND active=1", (int(value),)).fetchone()
        else:
            code = as_text(value, "库位编码") or "DEFAULT"
            row = connection.execute("SELECT * FROM locations WHERE code=? AND active=1", (code,)).fetchone()
        if not row and required:
            raise NotFoundError("库位不存在")
        return row

    def _location_rows_conn(self, connection: sqlite3.Connection) -> list[dict[str, Any]]:
        return [dict(row) for row in connection.execute("SELECT * FROM locations WHERE active=1 ORDER BY code").fetchall()]

    def _location_subtree_ids(self, connection: sqlite3.Connection, root_id: int | None) -> list[int]:
        """返回库位及其全部子孙库位 id；root_id 为空时返回全部启用库位。"""
        rows = self._location_rows_conn(connection)
        if root_id is None:
            return [row["id"] for row in rows]
        children: dict[int | None, list[int]] = {}
        for row in rows:
            children.setdefault(row["parent_id"], []).append(row["id"])
        result: list[int] = []
        stack = [root_id]
        seen: set[int] = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            result.append(current)
            stack.extend(children.get(current, []))
        return result

    @staticmethod
    def _location_path_map(rows: list[dict[str, Any]]) -> dict[int, str]:
        by_id = {row["id"]: row for row in rows}
        paths: dict[int, str] = {}

        def resolve(location_id: int, guard: set[int]) -> str:
            if location_id in paths:
                return paths[location_id]
            row = by_id.get(location_id)
            if not row:
                return ""
            parent_id = row.get("parent_id")
            if parent_id in by_id and parent_id not in guard:
                guard.add(location_id)
                parent_path = resolve(parent_id, guard)
                path = f"{parent_path} / {row['code']}" if parent_path else row["code"]
            else:
                path = row["code"]
            paths[location_id] = path
            return path

        for row in rows:
            resolve(row["id"], set())
        return paths

    def _location_tree_conn(self, connection: sqlite3.Connection) -> dict[str, Any]:
        rows = self._location_rows_conn(connection)
        paths = self._location_path_map(rows)
        by_parent: dict[int | None, list[dict[str, Any]]] = {}
        for row in rows:
            parent_id = row.get("parent_id") if row.get("parent_id") in {r["id"] for r in rows} else None
            by_parent.setdefault(parent_id, []).append(row)

        def build(parent_id: int | None, depth: int) -> list[dict[str, Any]]:
            nodes = []
            for row in sorted(by_parent.get(parent_id, []), key=lambda item: (item["code"] or "", item["id"])):
                node = dict(row)
                node["path"] = paths.get(row["id"], row["code"])
                node["depth"] = depth
                node["children"] = build(row["id"], depth + 1)
                nodes.append(node)
            return nodes

        items = []
        for row in rows:
            item = dict(row)
            item["path"] = paths.get(row["id"], row["code"])
            items.append(item)
        return {"items": items, "tree": build(None, 0)}

    def _stock_distribution_conn(
        self, connection: sqlite3.Connection, part_id: int | None = None, location_id: int | None = None,
        location_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        self._refresh_expired_conn(connection)
        clauses = ["s.quantity>0", "p.active=1"]
        params: list[Any] = []
        if part_id is not None:
            clauses.append("s.part_id=?")
            params.append(part_id)
        if location_ids is not None:
            if not location_ids:
                return []
            clauses.append("s.location_id IN (" + ",".join("?" * len(location_ids)) + ")")
            params.extend(location_ids)
        elif location_id is not None:
            clauses.append("s.location_id=?")
            params.append(location_id)
        rows = connection.execute(
            """SELECT s.*, l.code AS location_code, l.name AS location_name, p.code AS part_code, p.name AS part_name
               FROM stock_items s JOIN locations l ON l.id=s.location_id JOIN parts p ON p.id=s.part_id
               WHERE """ + " AND ".join(clauses) + " ORDER BY s.expiry_date, s.id", params).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _single_dimension(items: list[dict[str, Any]], key: str) -> str:
        """汇总流水仅标出所有实物明细共有的维度。"""
        values = {item[key] or "" for item in items}
        return next(iter(values)) if len(values) == 1 else ""

    @staticmethod
    def _receipt_layers(row: sqlite3.Row) -> list[tuple[str, int]]:
        """单层沿用原入库时间。仅同维度多次补货时保存剩余的入库时间和数量。"""
        if not row["quantity"]:
            return []
        layers = json.loads(row["receipt_layers"])
        if not layers:
            return [(row["received_at"], row["quantity"])]
        if sum(q for _, q in layers) != row["quantity"]:
            raise ConflictError("入库分层数量与库存不一致，请先核对库存")
        return [(stamp, q) for stamp, q in layers]

    def _take_layers_conn(self, connection: sqlite3.Connection, row: sqlite3.Row, quantity: int) -> list[tuple[str, int]]:
        remaining = []
        taken = []
        left = quantity
        for stamp, qty in self._receipt_layers(row):
            take = min(left, qty)
            if take:
                taken.append((stamp, take))
                left -= take
            if qty > take:
                remaining.append((stamp, qty - take))
        if left:
            raise ConflictError("入库分层数量不足")
        connection.execute(
            "UPDATE stock_items SET quantity=quantity-?, updated_at=?, received_at=?, receipt_layers=? WHERE id=?",
            (quantity, utc_now(), remaining[0][0] if remaining else row["received_at"],
             json.dumps(remaining) if len(remaining) > 1 else "[]", row["id"]),
        )
        return taken

    def _add_stock_item_conn(
        self, connection: sqlite3.Connection, part_id: int, location_id: int, quantity: int, batch: str = "",
        serial_no: str = "", expiry_date: str = "", status: str = "available", received_at: str | None = None,
        unit_cost: float | None = None, check_capacity: bool = True,
    ) -> sqlite3.Row:
        if status not in {"available", "quarantine", "expired"}:
            raise AppError("库存状态必须是 available、quarantine 或 expired")
        if check_capacity:
            self._assert_stock_writable_conn(connection, part_id)
            as_int(quantity, "数量", 1)
            physical = sum(int(row[0]) for row in connection.execute("SELECT quantity FROM stock_items WHERE part_id=?", (part_id,)))
            if physical + quantity > MAX_STOCK_QUANTITY:
                raise ConflictError(f"零件实物总量不能超过 {MAX_STOCK_QUANTITY}")
            self._check_location_capacity_conn(connection, location_id, quantity)
        now = utc_now()
        b, s, e = batch or "", serial_no or "", expiry_date or ""
        existing = connection.execute(
            "SELECT * FROM stock_items WHERE part_id=? AND location_id=? AND batch=? AND serial_no=? AND expiry_date=? AND status=?",
            (part_id, location_id, b, s, e, status),
        ).fetchone()
        fallback_cost = (
            self._part_fallback_cost_conn(connection, part_id)
            if (existing is not None and (existing["unit_cost"] is None or unit_cost is None)) or (existing is None and unit_cost is None)
            else None
        )
        if existing is not None:
            old_q, new_q = int(existing["quantity"]), int(quantity)
            merged_cost = self._weighted_unit_cost(old_q, existing["unit_cost"], new_q, unit_cost, fallback_cost)
            # 合并时按数量加权单价，保留原行 id，保证合并前后 quantity*unit_cost 总价值守恒
            layers = dict(self._receipt_layers(existing))
            stamp = now if received_at is None else received_at
            layers[stamp] = layers.get(stamp, 0) + new_q
            ordered = sorted(layers.items())
            connection.execute(
                "UPDATE stock_items SET quantity=quantity+?, updated_at=?, received_at=?, unit_cost=?,receipt_layers=? WHERE id=?",
                (new_q, now, ordered[0][0], merged_cost, json.dumps(ordered) if len(ordered) > 1 else "[]", existing["id"]),
            )
        else:
            insert_cost = unit_cost if unit_cost is not None else fallback_cost
            connection.execute("""INSERT INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (part_id, location_id, b, s, e, status, quantity, now, now if received_at is None else received_at, insert_cost),
            )
        return connection.execute(
            "SELECT * FROM stock_items WHERE part_id=? AND location_id=? AND batch=? AND serial_no=? AND expiry_date=? AND status=?",
            (part_id, location_id, b, s, e, status),
        ).fetchone()

    def _consume_stock_items_conn(
        self, connection: sqlite3.Connection, part_id: int, quantity: int, location_id: int | None = None, batch: str = "",
        serial_no: str = "", allow_partial: bool = False, statuses: tuple[str, ...] = ("available",),
        expiry_date_filter: str | None = None, stock_item_ids: list[int] | None = None,
        exact_dimensions: bool = False,
    ) -> list[dict[str, Any]]:
        # 写入口在校验快照、分配业务版本前刷新效期。扣减阶段不再产生新版本。
        self._assert_stock_writable_conn(connection, part_id)
        placeholders = ",".join("?" * len(statuses))
        clauses = ["part_id=?", f"status IN ({placeholders})", "quantity>0"]
        params: list[Any] = [part_id, *statuses]
        if "available" in statuses:
            clauses.append("(expiry_date='' OR expiry_date>=?)")
            params.append(self._today())
        if location_id is not None:
            clauses.append("location_id=?")
            params.append(location_id)
        # 精确模式下空批次/空序列号也是精确等值条件，绝不当通配符
        if batch or exact_dimensions:
            clauses.append("COALESCE(batch,'')=?")
            params.append(batch or "")
        if serial_no or exact_dimensions:
            clauses.append("COALESCE(serial_no,'')=?")
            params.append(serial_no or "")
        if expiry_date_filter is not None:
            clauses.append("expiry_date=?")
            params.append(expiry_date_filter)
        if stock_item_ids is not None:
            if not stock_item_ids:
                raise AppError("未选择可调拨的库存明细")
            id_placeholders = ",".join("?" * len(stock_item_ids))
            clauses.append(f"id IN ({id_placeholders})")
            params.extend(stock_item_ids)
        rows = connection.execute(
            "SELECT * FROM stock_items WHERE " + " AND ".join(clauses) + " ORDER BY expiry_date, id", params
        ).fetchall()
        if stock_item_ids is not None and len(rows) != len(set(stock_item_ids)):
            raise AppError("部分指定库存明细不存在、不属于该源库位或数量已为 0")
        if sum(int(row["quantity"]) for row in rows) < quantity and not allow_partial:
            raise AppError("库存不足，指定库位或批次的可用库存不足")
        remaining = quantity
        consumed: list[dict[str, Any]] = []
        for row in rows:
            if remaining <= 0:
                break
            take = min(remaining, int(row["quantity"]))
            layers = self._take_layers_conn(connection, row, take)
            item_cost = row["unit_cost"]
            if item_cost is None:
                part_row = connection.execute("SELECT avg_cost FROM parts WHERE id=?", (part_id,)).fetchone()
                item_cost = float(part_row["avg_cost"] or 0) if part_row else 0.0
            consumed.extend({
                "stock_item_id": row["id"], "quantity": qty, "location_id": row["location_id"],
                "batch": row["batch"], "serial_no": row["serial_no"], "expiry_date": row["expiry_date"],
                "status": row["status"], "unit_cost": float(item_cost or 0), "received_at": stamp,
            } for stamp, qty in layers)
            remaining -= take
        if remaining:
            raise AppError("库存不足，无法完成扣减")
        return consumed

    @staticmethod
    def _parse_capacity(value: Any) -> int | None:
        if value is None:
            return None
        if type(value) is not int or not 1 <= value <= 1000000000:
            raise AppError("库位容量必须为空或 1 至 1000000000 的整数")
        return value

    @staticmethod
    def _check_location_capacity_conn(connection: sqlite3.Connection, location_id: int, added: int) -> None:
        state = WarehouseStore._location_capacity_conn(connection, location_id, added)
        if added > 0 and state["over_capacity"]:
            raise CapacityError(f"库位 {state['code']} 容量不足（容量 {state['capacity']}，在库 {state['quantity']}，新增 {added}）")

    @staticmethod
    def _location_capacity_conn(connection: sqlite3.Connection, location_id: int, added: int = 0) -> dict[str, Any]:
        location = connection.execute("SELECT code,capacity FROM locations WHERE id=?", (location_id,)).fetchone()
        quantity = sum(int(r[0]) for r in connection.execute(
            "SELECT quantity FROM stock_items WHERE location_id=? AND quantity>0", (location_id,)))
        capacity = location["capacity"] if location else None
        return {"location_id": location_id, "code": location["code"] if location else "",
                "capacity": capacity, "quantity": quantity,
                "over_capacity": capacity is not None and quantity + added > capacity}

    def location_utilization(self) -> dict[str, Any]:
        """按本库位全部状态实物量统计，不含子库位，不刷新效期。"""
        with self.connect() as connection:
            connection.execute("BEGIN")
            quantities = Counter()
            for row in connection.execute("SELECT location_id,quantity FROM stock_items WHERE quantity>0"):
                quantities[row[0]] += int(row[1])
            rows = connection.execute("SELECT * FROM locations ORDER BY code,id").fetchall()
            legacy = {i["location_id"] for i in json.loads(self._meta_value(connection, "legacy_capacity_warnings", "[]"))}
            items = []
            for row in rows:
                item = dict(row)
                capacity, quantity = item["capacity"], quantities[item["id"]]
                item["quantity"] = quantity
                item["legacy_over_capacity"] = item["id"] in legacy and capacity is not None and quantity > capacity
                item.update(utilization=quantity / capacity if capacity else None,
                            utilization_pct=round(100 * quantity / capacity, 2) if capacity else None,
                            over_capacity=capacity is not None and quantity > capacity,
                            near_capacity=capacity is not None and quantity * 10 >= capacity * 9)
                items.append(item)
            unlimited = [item["code"] for item in items if item["capacity"] is None]
            return {"items": items, "unlimited_locations": unlimited,
                    "totals": {"location_count": len(items), "quantity": sum(i["quantity"] for i in items),
                               "over_capacity_count": sum(i["over_capacity"] for i in items),
                               "near_capacity_count": sum(i["near_capacity"] for i in items),
                               "unlimited_count": len(unlimited)}}

    def export_location_utilization_csv(self) -> str:
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["库位编码", "库位名称", "容量", "当前在库量", "利用率(%)", "超容", "接近满载"])
        for item in self.location_utilization()["items"]:
            writer.writerow(map(self._csv_safe_cell, [item["code"], item["name"], item["capacity"], item["quantity"],
                item["utilization_pct"], "是" if item["over_capacity"] else "否", "是" if item["near_capacity"] else "否"]))
        return output.getvalue()

    def part_trace(self, part_id: int, batch: str | None = None, serial: str | None = None) -> dict[str, Any]:
        if (batch is None) == (serial is None):
            raise AppError("批次与序列号必须且只能指定一项")
        field, value = ("batch", batch) if batch is not None else ("serial_no", serial)
        value = as_text(value, "批次或序列号", True)
        with self.connect() as connection:
            connection.execute("BEGIN")
            part = connection.execute("SELECT * FROM parts WHERE id=?", (as_int(part_id, "part_id", 1),)).fetchone()
            if not part:
                raise NotFoundError("零部件不存在")
            locations = {r["id"]: dict(r) for r in connection.execute("SELECT id,code,name FROM locations")}
            stock = [dict(r) for r in connection.execute(
                f"SELECT * FROM stock_items WHERE part_id=? AND {field}=? AND quantity>0 ORDER BY location_id,id", (part_id, value))]
            current = sum(item["quantity"] for item in stock)
            events = []
            incomplete = False
            def location(location_id):
                return locations.get(location_id)
            joined = connection.execute("""SELECT m.*,i.id AS detail_id,i.direction AS detail_direction,
                i.location_id AS detail_location,i.batch AS detail_batch,i.serial_no AS detail_serial,
                i.expiry_date AS detail_expiry,i.status AS detail_status,i.quantity AS detail_quantity,i.unit_cost AS detail_cost
                FROM movements m LEFT JOIN movement_items i ON i.movement_id=m.id
                WHERE m.part_id=? ORDER BY m.created_at,m.id,i.id""", (part_id,))
            grouped = {}
            for row in joined:
                movement, slices = grouped.setdefault(row["id"], (dict(row), []))
                if row["detail_id"] is not None:
                    slices.append({"direction": row["detail_direction"], "location_id": row["detail_location"],
                        "batch": row["detail_batch"], "serial_no": row["detail_serial"], "expiry_date": row["detail_expiry"],
                        "status": row["detail_status"], "quantity": row["detail_quantity"], "unit_cost": row["detail_cost"]})
            unresolved = 0
            for movement, slices in grouped.values():
                if not slices:
                    # 旧流水仅在其自身维度精确匹配时使用，不能把汇总批次分摊成明细。
                    if movement[field] != value:
                        if not movement[field]:
                            unresolved += movement["quantity"]
                            incomplete = True
                        continue
                    direction = {"inbound": "in", "return": "in", "outbound": "out", "loss": "out", "loan": "out"}.get(movement["kind"])
                    if movement["kind"] == "transfer":
                        slices = [dict(movement, direction="out"), dict(movement, direction="in", location_id=movement["target_location_id"])]
                    elif direction:
                        slices = [dict(movement, direction=direction)]
                    else:
                        incomplete = True
                        slices = [dict(movement, direction="unknown")]
                for index, item in enumerate(slices):
                    if item[field] != value:
                        continue
                    delta = item["quantity"] * ({"in": 1, "out": -1}.get(item["direction"], 0))
                    events.append({"created_at": movement["created_at"], "movement_id": movement["id"],
                        "ref_no": movement["ref_no"] or f"MOV-{movement['id']}", "kind": movement["kind"],
                        "direction": item["direction"], "quantity": item["quantity"], "delta": delta,
                        "location": location(item["location_id"]), "source_location": location(movement["location_id"]) if movement["kind"] == "transfer" else None,
                        "target_location": location(movement["target_location_id"]) if movement["kind"] == "transfer" else None,
                        "batch": item["batch"], "serial_no": item["serial_no"], "unit_cost": item["unit_cost"],
                        "status": dict(item).get("status"), "expiry_date": item["expiry_date"],
                        "version": movement["version"], "sequence": index})
            audits = connection.execute("SELECT * FROM audit_logs WHERE action IN ('create','release','expire','quarantine') ORDER BY created_at,id").fetchall()
            for audit in audits:
                payload = json.loads(audit["payload"])
                initial = audit["action"] == "create"
                if initial and audit["entity_type"] != "part":
                    continue
                affects_part = ((audit["entity_type"] == "part" and audit["entity_id"] == part_id)
                                or part_id in payload.get("part_ids", []))
                if not payload.get("items") and affects_part and (not initial or payload.get("stock")):
                    incomplete = True
                for index, item in enumerate(payload.get("items", [])):
                    if item.get("part_id") != part_id or item.get(field) != value:
                        continue
                    events.append({"created_at": audit["created_at"], "movement_id": None,
                        "audit_id": audit["id"], "ref_no": f"AUDIT-{audit['id']}", "kind": "initial_stock" if initial else audit["action"],
                        "direction": "in" if initial else "status", "delta": item["quantity"] if initial else 0, "quantity": item["quantity"],
                        "location": location(item["location_id"]), "source_location": None, "target_location": None,
                        "batch": item["batch"], "serial_no": item["serial_no"], "unit_cost": item.get("unit_cost"),
                        "expiry_date": item.get("expiry_date", ""),
                        "from_status": item["from_status"], "status": item["to_status"],
                        "version": audit["version"], "sequence": index})
            movement_positions: dict[str, list[tuple[int, int]]] = defaultdict(list)
            for event in events:
                if event["movement_id"] is not None:
                    movement_positions[event["created_at"]].append((event["version"], event["movement_id"]))

            def trace_order(event):
                if event["movement_id"] is not None:
                    return (event["created_at"], event["movement_id"], 0, 0, event["sequence"])
                # 流水严格按时间和 ID 排序，审计用版本定位到同秒已发生流水之后。
                anchor = max((movement_id for version, movement_id in movement_positions[event["created_at"]]
                              if version <= event["version"]), default=0)
                return (event["created_at"], anchor, 1, event["audit_id"], event["sequence"])

            events.sort(key=trace_order)
            opening = current - sum(item["delta"] for item in events)
            unresolved = max(unresolved, -opening)
            if opening > 0:
                events.insert(0, {"created_at": part["created_at"], "movement_id": None, "ref_no": "",
                    "kind": "opening_balance", "direction": "in" if opening > 0 else "out", "quantity": abs(opening),
                    "delta": opening, "location": None, "source_location": None, "target_location": None,
                    "batch": value if field == "batch" else "", "serial_no": value if field == "serial_no" else "",
                    "unit_cost": None, "inferred": True})
            balance = 0
            for event in events:
                balance += event["delta"]
                event["balance"] = balance
                event.pop("sequence", None)
            return {"part_id": part_id, "code": part["code"], "name": part["name"], "unit": part["unit"],
                    "query": {"batch" if field == "batch" else "serial": value}, "items": events,
                    "current_quantity": current, "opening_quantity": max(0, opening),
                    "balance_discrepancy": opening, "unresolved_quantity": unresolved,
                    "history_complete": not incomplete and not opening, "stock_items": stock}

    def list_locations(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            return self._location_tree_conn(connection)["items"]

    def location_tree(self) -> dict[str, Any]:
        with self.connect() as connection:
            return self._location_tree_conn(connection)

    def create_location(self, payload: dict[str, Any]) -> dict[str, Any]:
        capacity = self._parse_capacity(payload.get("capacity"))
        with self._write_lock, self.connect() as connection:
            code = as_text(payload.get("code"), "库位编码", True)
            if connection.execute("SELECT 1 FROM locations WHERE code=?", (code,)).fetchone():
                raise AppError("库位编码已存在")
            parent_id = payload.get("parent_id")
            if parent_id in (None, ""):
                # v5.1：未指定父库位时统一挂到根库位 DEFAULT 之下（货架-层-位 → 根）
                default = connection.execute("SELECT id FROM locations WHERE code='DEFAULT' AND active=1").fetchone()
                parent_id = default["id"] if default and code != "DEFAULT" else None
            else:
                parent_id = as_int(parent_id, "parent_id", 1)
                if not connection.execute("SELECT 1 FROM locations WHERE id=? AND active=1", (parent_id,)).fetchone():
                    raise NotFoundError("父库位不存在")
            row = self._ensure_location_conn(
                connection, code, payload.get("name"), parent_id,
                as_text(payload.get("location_type"), "库位类型") or "bin", as_text(payload.get("note"), "备注"),
            )
            connection.execute("UPDATE locations SET capacity=? WHERE id=?", (capacity, row["id"]))
            row = connection.execute("SELECT * FROM locations WHERE id=?", (row["id"],)).fetchone()
            tree = self._location_tree_conn(connection)
            result = dict(row)
            result["path"] = self._location_path_map(tree["items"]).get(row["id"], row["code"])
            return result

    def update_location(self, location_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """重命名或移动库位；禁止把库位挂到自己或自己的子孙下面。"""
        with self._write_lock, self.connect() as connection:
            row = connection.execute("SELECT * FROM locations WHERE id=? AND active=1", (as_int(location_id, "location_id", 1),)).fetchone()
            if not row:
                raise NotFoundError("库位不存在")
            name = as_text(payload.get("name", row["name"]), "库位名称", True)
            location_type = as_text(payload.get("location_type", row["location_type"]), "库位类型") or row["location_type"]
            note = as_text(payload.get("note", row["note"]), "备注")
            capacity = self._parse_capacity(payload["capacity"]) if "capacity" in payload else row["capacity"]
            parent_id = row["parent_id"]
            if "parent_id" in payload:
                raw_parent = payload.get("parent_id")
                if raw_parent in (None, ""):
                    parent_id = None if row["code"] == "DEFAULT" else connection.execute("SELECT id FROM locations WHERE code='DEFAULT' AND active=1").fetchone()[0]
                else:
                    parent_id = as_int(raw_parent, "parent_id", 1)
                    if parent_id == location_id:
                        raise AppError("库位不能作为自己的父库位")
                    if not connection.execute("SELECT 1 FROM locations WHERE id=? AND active=1", (parent_id,)).fetchone():
                        raise NotFoundError("父库位不存在")
                    if parent_id in self._location_subtree_ids(connection, location_id):
                        raise AppError("不能把库位移动到自己或自己的下级库位下面")
            connection.execute(
                "UPDATE locations SET name=?, parent_id=?, location_type=?, note=?, capacity=? WHERE id=?",
                (name, parent_id, location_type, note, capacity, location_id),
            )
            tree = self._location_tree_conn(connection)
            result = dict(connection.execute("SELECT * FROM locations WHERE id=?", (location_id,)).fetchone())
            result["path"] = self._location_path_map(tree["items"]).get(location_id, result["code"])
            return result

    def stock_distribution(self, part_id: int | None = None, location: Any = None, include_children: bool = True) -> list[dict[str, Any]]:
        with self._write_lock, self.connect() as connection:
            location_ids = None
            if location not in (None, ""):
                location_row = self._get_location(connection, location, False)
                if not location_row:
                    return []
                location_ids = self._location_subtree_ids(connection, location_row["id"]) if include_children else [location_row["id"]]
            return self._stock_distribution_conn(connection, part_id, location_ids=location_ids)

    @staticmethod
    def _physical_totals_conn(connection: sqlite3.Connection, location_id=None) -> dict[int, int]:
        totals = Counter()
        sql = "SELECT part_id,quantity FROM stock_items WHERE quantity>0"
        if location_id is not None:
            sql += " AND location_id=?"
        for row in connection.execute(sql, () if location_id is None else (location_id,)):
            totals[row[0]] += int(row[1])
        return dict(totals)

    def _assert_stock_writable_conn(self, connection: sqlite3.Connection, part_id: int) -> None:
        quantity = sum(int(r[0]) for r in connection.execute(
            "SELECT quantity FROM stock_items WHERE part_id=?", (part_id,)))
        if quantity >= 2**63:
            raise ConflictError("历史零件库存合计超出 int64，当前仅可只读核对，需先修复原始明细")

    @classmethod
    def _exact_parts_conn(cls, connection: sqlite3.Connection, rows, today=None, location_id=None) -> list[dict[str, Any]]:
        parts = [dict(row) for row in rows]
        sql = f"SELECT part_id,SUM(quantity) FROM stock_items WHERE {AVAILABLE_STOCK_SQL}"
        args = [today or cls._today()]
        if location_id is not None:
            sql += " AND location_id=?"
            args.append(location_id)
        available = {r[0]: int(r[1]) for r in connection.execute(sql + " GROUP BY part_id", args)}
        physical = cls._physical_totals_conn(connection, location_id)
        for part in parts:
            part["stock"] = available.get(part["id"], 0)
            part["inventory_read_only"] = physical.get(part["id"], 0) >= 2**63
            part["stock_exception"] = "aggregate_out_of_int64" if part["inventory_read_only"] else None
            part["physical_quantity"] = physical.get(part["id"], 0)
        return parts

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
        query = "SELECT * FROM parts WHERE " + " AND ".join(clauses) + " ORDER BY stock ASC, id DESC"
        parts = self._exact_parts_conn(connection, connection.execute(query, params))
        return sorted((p for p in parts if status != "low" or p["stock"] < p["min_stock"]), key=lambda p: (p["stock"], -p["id"]))

    def list_parts(self, search: str = "", warehouse: str = "", status: str = "") -> list[dict[str, Any]]:
        with self._write_lock, self.connect() as connection:
            self._sync_all_stock_conn(connection)
            return self._list_parts_with_conn(connection, search, warehouse, status)

    def _summary_with_conn(self, connection: sqlite3.Connection) -> dict[str, Any]:
        self._sync_all_stock_conn(connection)
        loss_reasons = [dict(row) for row in connection.execute(
            """SELECT COALESCE(NULLIF(loss_reason, ''), '未分类') AS reason, SUM(loss) AS quantity
               FROM parts WHERE active=1 GROUP BY reason ORDER BY quantity DESC LIMIT 5"""
        ).fetchall()]
        recent = [dict(row) for row in connection.execute(
            "SELECT date(created_at,'+8 hours') AS day, kind, SUM(quantity) AS quantity\n               FROM movements GROUP BY day, kind ORDER BY day DESC LIMIT 21"
        ).fetchall()]
        exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts WHERE active=1"))
        exact_warehouses = Counter()
        for part in exact_parts:
            exact_warehouses[part["warehouse"]] += part["stock"]
        return {
            "inventory_exceptions": [{"part_id": p["id"], "quantity": p["physical_quantity"], "status": p["stock_exception"], "read_only": True} for p in exact_parts if p["inventory_read_only"]],
            "part_count": len(exact_parts),
            "total_stock": sum(p["stock"] for p in exact_parts),
            "total_loss": sum(p['loss'] for p in exact_parts),
            "total_value": self._money4(sum((Decimal(p["stock"]) * Decimal(str(p["avg_cost"] or 0)) for p in exact_parts), Decimal(0))),
            "low_count": sum(p["stock"] < p["min_stock"] for p in exact_parts),
            "warehouses": [{"warehouse": k, "stock": v} for k, v in sorted(exact_warehouses.items(), key=lambda kv: (-kv[1], kv[0]))],
            "loss_reasons": loss_reasons,
            "recent_movements": recent,
            "version": int(self._meta_value(connection, "data_version", "0")),
            "epoch": self._meta_value(connection, "database_epoch", ""),
        }

    def summary(self) -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            self._sync_all_stock_conn(connection)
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
        min_stock = as_int(payload.get("min_stock", safe_stock), "最低库存")
        unit = as_text(payload.get("unit"), "单位") or "件"
        unit_price = as_price(payload.get("unit_price"), "单价")
        avg_cost = self._money4(as_cost(payload.get("avg_cost", unit_price), "平均成本"))
        expiry_date = self._as_date(payload.get("expiry_date"), "效期")
        status = stock_status(payload.get("status"))
        if status == "available" and expiry_date and expiry_date < self._today():
            status = "expired"
        supplier = as_text(payload.get("supplier"), "供应商")
        location = as_text(payload.get("location"), "库位")
        note = as_text(payload.get("note"), "备注")
        custom = validate_attr_values(self._attr_fields_conn(connection), payload.get("custom_fields"))
        now = utc_now()
        version = self._next_version(connection)
        try:
            cursor = connection.execute(
                """
                INSERT INTO parts(code, name, spec, warehouse, batch, stock, safe_stock,
                    inbound, outbound, loss, loss_reason, unit, unit_price, avg_cost, min_stock, supplier, location, note,
                    custom_fields, updated_at, updated_by, version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, name, spec, warehouse, batch, stock, safe_stock, stock, unit, unit_price, avg_cost, min_stock, supplier, location, note,
                 json.dumps(custom, ensure_ascii=False), now, operator, version, now),
            )
        except sqlite3.IntegrityError as exc:
            raise AppError("零部件编码已存在") from exc
        part_id = cursor.lastrowid
        if payload.get("location_id") not in (None, "") or payload.get("location_code") not in (None, ""):
            location_row = self._resolve_location_payload_conn(connection, payload)
            connection.execute("UPDATE parts SET location=? WHERE id=?", (location_row["code"], part_id))
        else:
            location_row = self._ensure_location_conn(connection, location or "DEFAULT", location)
        opening_item = None
        if stock:
            opening_item = self._add_stock_item_conn(
                connection, part_id, location_row["id"], stock, batch,
                as_text(payload.get("serial_no"), "序列号"), expiry_date, status,
                unit_cost=avg_cost,
            )
        self._sync_part_stock_only_conn(connection, part_id)
        self._audit(connection, "create", "part", part_id, {"code": code, "name": name, "stock": stock,
            "items": [self._status_trace_item(opening_item, stock, status)] if opening_item is not None else []}, operator, version)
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
            "min_stock": as_int(payload.get("min_stock", row["min_stock"]), "最低库存"),
            "avg_cost": self._money4(as_cost(payload["avg_cost"], "平均成本")) if "avg_cost" in payload else row["avg_cost"],
            "unit": as_text(payload.get("unit", row["unit"]), "单位") or "件",
            "unit_price": as_price(payload.get("unit_price", row["unit_price"]), "单价"),
            "supplier": as_text(payload.get("supplier", row["supplier"]), "供应商"),
            "location": as_text(payload.get("location", row["location"]), "库位"),
            "note": as_text(payload.get("note", row["note"]), "备注"),
        }
        custom_fields_def = self._attr_fields_conn(connection)
        existing_custom = self._part_custom_dict(row)
        if "custom_fields" in payload:
            raw_custom = payload.get("custom_fields")
            if raw_custom in (None, ""):
                raw_custom = {}
            if isinstance(raw_custom, str):
                try:
                    raw_custom = json.loads(raw_custom)
                except json.JSONDecodeError as exc:
                    raise AppError("custom_fields 必须是有效的 JSON 对象") from exc
            if not isinstance(raw_custom, dict):
                raise AppError("custom_fields 必须是 JSON 对象")
            known_keys = {field["key"] for field in custom_fields_def}
            # 模板中已删除的旧字段静默丢弃；本次显式提交的未知字段仍会报错
            stale = {key: value for key, value in existing_custom.items() if key not in known_keys and key not in raw_custom}
            incoming = {key: value for key, value in raw_custom.items() if not (key in known_keys and value in (None, ""))}
            merged_custom = {**existing_custom, **incoming}
            for key in stale:
                merged_custom.pop(key, None)
            for key in raw_custom:
                if key in known_keys and raw_custom[key] in (None, ""):
                    merged_custom.pop(key, None)
            custom = validate_attr_values(custom_fields_def, {key: value for key, value in merged_custom.items() if key in known_keys or key in raw_custom})
        else:
            custom = existing_custom
        fields["custom_fields"] = json.dumps(custom, ensure_ascii=False)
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
        self, connection: sqlite3.Connection, part_id: int, operator: str = "local-user", expected_version: Any = None,
    ) -> dict[str, Any]:
        row = self._get_part_row(connection, part_id)
        self._check_version(row, expected_version)
        if connection.execute("SELECT 1 FROM loans WHERE part_id=? AND status<>'returned' LIMIT 1", (part_id,)).fetchone():
            raise ConflictError("该零件尚有未归还借单，不能停用")
        # 旧库可能已有冲突后遗留的草稿。任何一行快照失效，整单都无法再过账。
        stale = connection.execute("""
            SELECT DISTINCT h.id FROM count_sheets h JOIN count_lines c ON c.sheet_id=h.id
            WHERE c.part_id=? AND h.status='draft' AND EXISTS (
                SELECT 1 FROM count_lines l JOIN parts p ON p.id=l.part_id
                WHERE l.sheet_id=h.id AND (p.active=0 OR l.part_version IS NULL OR l.part_version<>p.version)
            )""", (part_id,)).fetchall()
        for sheet in stale:
            self._invalidate_count_sheet_conn(connection, sheet["id"], "停用前检查发现盘点快照失效", operator)
        if connection.execute("""SELECT 1 FROM count_lines c JOIN count_sheets h ON c.sheet_id=h.id
                                 WHERE c.part_id=? AND h.status='draft' LIMIT 1""", (part_id,)).fetchone():
            raise ConflictError("该零件仍在盘点中，不能停用")
        physical = connection.execute("SELECT COALESCE(SUM(quantity),0) FROM stock_items WHERE part_id=? AND quantity>0", (part_id,)).fetchone()[0]
        if physical:
            raise ConflictError(f"该零件仍有 {physical} 件实物库存（含隔离和过期库存），请先处理库存")
        version = self._next_version(connection)
        connection.execute(
            "UPDATE parts SET active=0, updated_at=?, updated_by=?, version=? WHERE id=?",
            (utc_now(), operator, version, part_id),
        )
        self._audit(connection, "delete", "part", part_id, {"code": row["code"], "name": row["name"], "stock": row["stock"], "inactive_quantity": physical}, operator, version)
        return {"id": part_id, "deleted": True, "inactive_quantity": physical, "version": version, "stock": row["stock"]}

    def delete_part(self, part_id: int, operator: str = "local-user", expected_version: Any = None, *, require_empty: bool = True) -> dict[str, Any]:
        # 保留旧关键字以兼容既有调用，任何取值都不能绕过实物检查。
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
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
        *,
        location: Any = None,
        batch: str = "",
        serial_no: str = "",
        expiry_date: str = "",
        status: str = "available",
        unit_cost: Any = None,
        ref_no: str = "",
        movement_kind: str | None = None,
        line_freight: Decimal | float | None = None,
        line_amount: Decimal | float | None = None,
        expiry_date_filter: str | None = None,
        exact_dimensions: bool = False,
        allow_non_available: bool = False,
    ) -> dict[str, Any]:
        consumed: list[dict[str, Any]] = []
        added_item: sqlite3.Row | None = None
        if kind == "inbound":
            if unit_cost not in (None, ""):
                unit_cost = as_cost(unit_cost)
            if line_freight not in (None, ""):
                line_freight = as_cost(line_freight, "运费")
            if line_amount not in (None, ""):
                line_amount = as_cost(line_amount, "入库金额")
            status = stock_status(status)
            if not (exact_dimensions and status == "quarantine"):
                expiry_date = self._as_date(expiry_date, "效期")
            if status == "available" and expiry_date and expiry_date < self._today():
                status = "expired"
        before_phys_qty = int(connection.execute(
            "SELECT COALESCE(SUM(quantity),0) FROM stock_items WHERE part_id=?", (row["id"],)
        ).fetchone()[0] or 0)
        # P1-8：显式库位必须存在且启用（400），只有未传时才走默认库位逻辑
        location_row = self._resolve_location_conn(connection, location) if location not in (None, "") else None
        # 普通出库/损耗只能扣减 available；非可用明细仅允许内部盘点/审计流程显式开启后按快照状态处理
        if kind in {"outbound", "loss"}:
            if status not in (None, "", "available") and not allow_non_available:
                raise AppError("普通出库/损耗只能扣减可用（available）库存，隔离或过期库存请使用专门状态转换接口")
            statuses = (status,) if (allow_non_available and status in {"quarantine", "expired"}) else ("available",)
            # 预检与实际扣减共用一次库存查询，精确盘点包括空效期。
            if expiry_date_filter is None:
                expiry_date_filter = expiry_date if exact_dimensions else expiry_date or None
            consumed = self._consume_stock_items_conn(
                connection, row["id"], quantity, location_row["id"] if location_row else None, batch, serial_no,
                statuses=statuses, expiry_date_filter=expiry_date_filter, exact_dimensions=exact_dimensions,
            )
        else:
            location_row = location_row or self._get_location(connection, row["location"] or "DEFAULT", False) or self._get_location(connection, "DEFAULT")
            base_cost_tmp = self._part_cost(row) if unit_cost in (None, "") else float(unit_cost)
            landed_tmp = Decimal(str(line_amount)) if line_amount is not None else (Decimal(quantity) * Decimal(str(base_cost_tmp)) + Decimal(str(line_freight or 0)))
            inbound_unit_cost = float(landed_tmp / Decimal(quantity))
            received_at = utc_now()
            added_item = self._add_stock_item_conn(connection, row["id"], location_row["id"], quantity, row["batch"] if (not exact_dimensions and not batch) else batch, serial_no, expiry_date, status, received_at=received_at, unit_cost=inbound_unit_cost)
        after_stock = self._sync_part_stock_only_conn(connection, row["id"])
        updates: dict[str, Any] = {"stock": after_stock}
        if kind == "inbound":
            updates["inbound"] = row["inbound"] + quantity
        elif kind == "outbound":
            updates["outbound"] = row["outbound"] + quantity
        else:
            updates["loss"] = row["loss"] + quantity
            updates["loss_reason"] = reason or row["loss_reason"]
        if kind == "inbound":
            base_cost = self._part_cost(row) if unit_cost in (None, "") else float(unit_cost)
            freight_part = Decimal(str(line_freight or 0))
            if line_amount is not None:
                landed = Decimal(str(line_amount))
            else:
                landed = (Decimal(quantity) * Decimal(str(base_cost)) + freight_part).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            # 统一口径：移动加权平均按全部实物在库数量与总成本（含隔离库存），纯状态转换不改变均价
            old_cost = Decimal(str(row["avg_cost"] if row["avg_cost"] is not None else 0))
            denom = before_phys_qty + quantity
            new_cost = ((Decimal(before_phys_qty) * old_cost) + landed) / Decimal(denom) if denom > 0 else old_cost
            updates["avg_cost"] = self._money6(new_cost)
            unit_cost_val = float(unit_cost) if movement_kind == "reversal" else self._money6(landed / quantity)
            amount_val = self._money6(landed)
            freight_val = self._money6(freight_part)
            landed_val = self._money6(landed)
        else:
            if movement_kind == "reversal":
                unit_cost_val, amount_val = float(unit_cost), float(line_amount)
                if before_phys_qty > quantity:
                    remaining_value = Decimal(before_phys_qty) * Decimal(str(self._part_cost(row))) - Decimal(str(amount_val))
                    if remaining_value < 0:
                        raise ConflictError("冲销后库存金额将为负，请先核对后续出入库记录")
                    updates["avg_cost"] = self._money6(remaining_value / (before_phys_qty - quantity))
                # 盘盈冲销精确匹配唯一实物行。后续异价合并后，剩余明细也要扣除原盘盈金额。
                stock_id = consumed[0]["stock_item_id"]
                left = connection.execute("SELECT quantity FROM stock_items WHERE id=?", (stock_id,)).fetchone()[0]
                if left:
                    item_value = Decimal(str(consumed[0]["unit_cost"])) * (left + quantity) - Decimal(str(amount_val))
                    if item_value < 0:
                        raise ConflictError("冲销后明细金额将为负，请先核对后续出入库记录")
                    connection.execute("UPDATE stock_items SET unit_cost=? WHERE id=?", (float(item_value / left), stock_id))
            else:
                unit_cost_val, amount_val = self._issue_cost(row, quantity)
            freight_val = 0.0
            landed_val = amount_val
        now = utc_now()
        assignments = ", ".join(f"{key}=?" for key in updates)
        connection.execute(
            f"UPDATE parts SET {assignments}, updated_at=?, updated_by=?, version=? WHERE id=?",
            list(updates.values()) + [now, operator, version, row["id"]],
        )
        movement_items = consumed if consumed else ([{
            "stock_item_id": added_item["id"], "quantity": quantity, "location_id": location_row["id"],
            "batch": added_item["batch"], "serial_no": added_item["serial_no"], "expiry_date": added_item["expiry_date"],
            "status": added_item["status"], "unit_cost": inbound_unit_cost,
            "received_at": received_at,
        }] if added_item is not None else [])
        movement_cursor = connection.execute(
            """INSERT INTO movements(part_id, kind, quantity, reason, note, operator, request_id, version, created_at,
               location_id, batch, serial_no, expiry_date, unit_cost, amount, ref_no, line_freight, line_cost)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (row["id"], movement_kind or kind, quantity, reason, note, operator, request_id, version, now,
             location_row["id"] if location_row else None,
             self._single_dimension(movement_items, "batch"), self._single_dimension(movement_items, "serial_no"),
             self._single_dimension(movement_items, "expiry_date"),
             unit_cost_val, amount_val, ref_no, freight_val, landed_val),
        )
        movement_id = movement_cursor.lastrowid
        for item in movement_items:
            connection.execute(
                """INSERT INTO movement_items(movement_id,direction,stock_item_id,location_id,batch,serial_no,expiry_date,status,quantity,unit_cost,received_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (movement_id, "out" if consumed else "in", item.get("stock_item_id"), item.get("location_id"), item.get("batch") or "",
                 item.get("serial_no") or "", item.get("expiry_date") or "", item.get("status") or "available", item["quantity"],
                 item.get("unit_cost") or 0, item.get("received_at") or ""),
            )
        result = dict(connection.execute("SELECT * FROM movements WHERE id=?", (movement_id,)).fetchone())
        result["items"] = movement_items
        return result

    def _prepare_stock_write_conn(
        self, connection: sqlite3.Connection, payload: dict[str, Any], part_id: int | None = None,
    ) -> sqlite3.Row:
        """只在写事务开头、幂等重放检查之后调用，保证效期版本先于业务版本。"""
        self._refresh_expired_conn(connection)
        if part_id is None:
            part_id = payload.get("part_id")
        if part_id in (None, ""):
            code = as_text(payload.get("code"), "零部件编码", True)
            part = connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (code,)).fetchone()
            if not part:
                raise NotFoundError("零部件不存在")
        else:
            part = self._get_part_row(connection, part_id)
        self._assert_stock_writable_conn(connection, part["id"])
        try:
            self._check_version(part, payload.get("version"))
        except ConflictError:
            # 此时仅有过期刷新，确保冲突信息中的版本与客户端重读的版本相同。
            connection.commit()
            raise
        return part

    def add_movement(
        self,
        part_id: int,
        payload: dict[str, Any],
        operator: str = "local-user",
    ) -> dict[str, Any]:
        part_id = as_int(part_id, "part_id", 1)
        kind = as_text(payload.get("kind"), "变更类型", True)
        if kind not in ALLOWED_MOVEMENT_KINDS:
            raise AppError("变更类型必须是 inbound、outbound 或 loss")
        quantity = as_int(payload.get("quantity"), "数量", 1)
        reason = as_text(payload.get("reason"), "原因")
        note = as_text(payload.get("note"), "备注")
        req_status = stock_status(payload.get("status"))
        expiry_date = self._as_date(payload.get("expiry_date"), "效期")
        if kind in {"outbound", "loss"} and req_status != "available":
            raise AppError("普通出库/损耗只能扣减可用（available）库存，非可用状态请走 release_quarantine 等专门流程")
        request_id = as_text(payload.get("request_id"), "request_id") or None
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._idempotent_response_conn(connection, request_id, "movement", {**payload, "part_id": part_id})
            if replay is not None:
                return replay
            row = self._prepare_stock_write_conn(connection, payload, part_id)
            loc_row = self._resolve_location_payload_conn(connection, payload)
            version = self._next_version(connection)
            movement = self._apply_movement(
                connection, row, kind, quantity, reason, note, request_id, operator, version,
                location=loc_row["id"] if loc_row else None,
                batch=as_text(payload.get("batch"), "批次"), serial_no=as_text(payload.get("serial_no"), "序列号"),
                expiry_date=expiry_date, expiry_date_filter=expiry_date or None,
                unit_cost=payload.get("unit_cost"), status=req_status,
                ref_no=as_text(payload.get("ref_no"), "单号"),
            )
            self._audit(
                connection,
                "movement",
                "part",
                part_id,
                {"kind": kind, "quantity": quantity, "reason": reason, "note": note},
                operator,
                version,
            )
            result = {"idempotent": False, "movement": movement, "part": dict(self._get_part_row(connection, part_id))}
            self._save_idempotency_conn(connection, request_id, "movement", {**payload, "part_id": part_id}, result)
            return result

    def _adjust_stock_conn(self, connection: sqlite3.Connection, part_id: int, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        new_stock = as_strict_int(payload.get("stock"), "盘点后的库存", 0)
        reason = as_text(payload.get("reason"), "调整原因") or "人工盘点"
        self._refresh_expired_conn(connection)
        row = self._get_part_row(connection, part_id)
        self._check_version(row, payload.get("version"))
        before = row["stock"]
        delta = new_stock - before
        if delta == 0:
            raise AppError("盘点数量与当前库存一致，无需调整")
        loc_row = self._resolve_location_payload_conn(connection, payload)
        version = self._next_version(connection)
        kind = "inbound" if delta > 0 else "outbound"
        movement = self._apply_movement(
            connection, row, kind, abs(delta), f"盘点调整：{reason}", "", None, operator, version,
            location=(loc_row["id"] if loc_row else None),
            movement_kind="adjustment", ref_no=as_text(payload.get("ref_no"), "单号"),
        )
        if self._sync_part_stock_only_conn(connection, part_id) != new_stock:
            raise ConflictError("调整后可用库存与目标不一致，调整已取消")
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
            connection.execute("BEGIN IMMEDIATE")
            return self._adjust_stock_conn(connection, part_id, payload, operator)

    def transfer(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        quantity = as_int(payload.get("quantity"), "数量", 1)
        payload = dict(payload)
        if "ref_no" in payload:
            payload["ref_no"] = as_text(payload["ref_no"], "单号")
        request_id = as_text(payload.get("request_id"), "request_id") or None
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._idempotent_response_conn(connection, request_id, "transfer", payload)
            if replay is not None:
                return replay
            part = self._prepare_stock_write_conn(connection, payload)
            if payload.get("source_location_id") not in (None, ""):
                source = self._resolve_location_conn(connection, payload["source_location_id"], "源库位", by="id")
            else:
                source_val = self._explicit_location_value(payload, "source_location", "from_location")
                source = self._resolve_location_conn(connection, source_val, "源库位", by="auto") if source_val is not None else None
            if payload.get("target_location_id") not in (None, ""):
                target = self._resolve_location_conn(connection, payload["target_location_id"], "目标库位", by="id")
            else:
                target_val = self._explicit_location_value(payload, "target_location", "to_location")
                target = self._resolve_location_conn(connection, target_val, "目标库位", by="auto") if target_val is not None else None
            if source is None or target is None:
                raise AppError("调拨必须指定源库位和目标库位")
            batch = as_text(payload.get("batch"), "批次") if payload.get("batch") not in (None, "") else ("" if payload.get("stock_item_id") or payload.get("stock_item_ids") else (part["batch"] or ""))
            serial_no = as_text(payload.get("serial_no"), "序列号")
            expiry_filter = self._as_date(payload.get("expiry_date"), "效期") or None
            status_filter = stock_status(payload.get("status"))
            raw_ids = payload.get("stock_item_ids")
            if raw_ids is None and payload.get("stock_item_id") not in (None, ""):
                raw_ids = [payload.get("stock_item_id")]
            if raw_ids is not None and (not isinstance(raw_ids, list) or not raw_ids):
                raise AppError("指定的库存明细必须是非空数组")
            stock_item_ids = [as_int(v, "stock_item_id", 1) for v in raw_ids] if raw_ids else None
            # P0-1：按实际扣减的 stock_items 明细逐行原样转入，保留批次、序列号、效期、成本与状态
            consumed = self._consume_stock_items_conn(
                connection, part["id"], quantity, source["id"], batch, serial_no,
                statuses=(status_filter,), expiry_date_filter=expiry_filter, stock_item_ids=stock_item_ids,
            )
            target_ids = []
            for slice_row in consumed:
                target_row = self._add_stock_item_conn(
                    connection, part["id"], target["id"], slice_row["quantity"],
                    slice_row["batch"], slice_row["serial_no"], slice_row["expiry_date"], slice_row["status"],
                    received_at=slice_row["received_at"], unit_cost=slice_row["unit_cost"],
                    check_capacity=source["id"] != target["id"],
                )
                target_ids.append(target_row["id"])
            version = self._next_version(connection)
            now = utc_now()
            connection.execute("UPDATE parts SET updated_at=?,updated_by=?,version=? WHERE id=?", (now, operator, version, part["id"]))
            single_batch = self._single_dimension(consumed, "batch")
            single_serial = self._single_dimension(consumed, "serial_no")
            single_expiry = self._single_dimension(consumed, "expiry_date")
            transfer_cost = self._money4(sum((Decimal(str(s["quantity"])) * Decimal(str(s["unit_cost"])) for s in consumed), Decimal(0)) / Decimal(quantity))
            movement_cursor = connection.execute(
                """INSERT INTO movements(part_id,kind,quantity,reason,note,operator,request_id,version,created_at,location_id,target_location_id,batch,serial_no,expiry_date,unit_cost,amount,ref_no)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (part["id"], "transfer", quantity, as_text(payload.get("reason"), "原因"), as_text(payload.get("note"), "备注"), operator, request_id, version, now,
                 source["id"], target["id"], single_batch, single_serial, single_expiry, transfer_cost, 0, as_text(payload.get("ref_no"), "单号")),
            )
            for item, target_id in zip(consumed, target_ids):
                for direction, loc_id, stock_id in (("out", source["id"], item["stock_item_id"]), ("in", target["id"], target_id)):
                    connection.execute(
                        """INSERT INTO movement_items(movement_id,direction,stock_item_id,location_id,target_location_id,batch,serial_no,expiry_date,status,quantity,unit_cost,received_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (movement_cursor.lastrowid, direction, stock_id, loc_id, target["id"], item["batch"] or "",
                         item["serial_no"] or "", item["expiry_date"] or "", item["status"], item["quantity"], item["unit_cost"], item["received_at"]),
                    )
            self._sync_part_stock_only_conn(connection, part["id"])
            self._audit(connection, "transfer", "part", part["id"], {
                "source_location": source["code"], "target_location": target["code"], "batch": single_batch, "quantity": quantity,
                "ref_no": as_text(payload.get("ref_no"), "单号"), "slices": consumed,
            }, operator, version)
            result = {"idempotent": False, "movement": dict(connection.execute("SELECT * FROM movements WHERE id=?", (movement_cursor.lastrowid,)).fetchone()),
                      "part": dict(self._get_part_row(connection, part["id"])), "version": version, "items": consumed}
            self._save_idempotency_conn(connection, request_id, "transfer", payload, result)
            return result

    def recent_transfers(self, limit: int = 20, location: Any = None) -> list[dict[str, Any]]:
        with self.connect() as connection:
            sql = """SELECT m.*,p.code,p.name,sl.code AS source_location_code,tl.code AS target_location_code
                   FROM movements m JOIN parts p ON p.id=m.part_id
                   LEFT JOIN locations sl ON sl.id=m.location_id LEFT JOIN locations tl ON tl.id=m.target_location_id
                   WHERE m.kind='transfer'"""
            params: list[Any] = []
            if location not in (None, ""):
                location_row = self._get_location(connection, location, False)
                if not location_row:
                    return []
                subtree = self._location_subtree_ids(connection, location_row["id"])
                placeholders = ",".join("?" * len(subtree))
                sql += f" AND (m.location_id IN ({placeholders}) OR m.target_location_id IN ({placeholders}))"
                params.extend(subtree)
                params.extend(subtree)
            sql += " ORDER BY m.id DESC LIMIT ?"
            params.append(min(max(limit, 1), 100))
            rows = connection.execute(sql, params).fetchall()
            results = [dict(row) for row in rows]
            for item in results:
                item["items"] = [dict(detail) for detail in connection.execute(
                    "SELECT direction,location_id,target_location_id,batch,serial_no,expiry_date,status,quantity,unit_cost,received_at FROM movement_items WHERE movement_id=? AND direction='out' ORDER BY id",
                    (item["id"],),
                ).fetchall()]
            return results

    def receive_batch(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        lines = payload.get("lines")
        if not isinstance(lines, list) or not lines:
            raise AppError("入库单至少需要一行明细")
        raw_freight = payload.get("freight")
        freight = as_cost(0 if raw_freight in (None, "") else raw_freight, "运费")
        header_status = stock_status(payload.get("status"))
        allocation = as_text(payload.get("freight_allocation"), "运费分摊方式") or "amount"
        if allocation not in {"amount", "quantity"}:
            raise AppError("运费分摊方式必须是 amount 或 quantity")
        request_id = as_text(payload.get("request_id"), "request_id") or None
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._idempotent_response_conn(connection, request_id, "receive_batch", payload)
            if replay is not None:
                return replay
            self._refresh_expired_conn(connection)
            header_loc_row = self._resolve_location_payload_conn(connection, payload)
            parsed = []
            for item in lines:
                if not isinstance(item, dict):
                    raise AppError("入库明细格式无效")
                part = self._get_part_row(connection, as_int(item.get("part_id"), "part_id", 1)) if item.get("part_id") not in (None, "") else connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (as_text(item.get("code"), "零部件编码", True),)).fetchone()
                if not part:
                    raise NotFoundError("入库零部件不存在")
                qty = as_int(item.get("quantity"), "数量", 1)
                raw_cost = item.get("unit_cost")
                if raw_cost in (None, ""):
                    raw_cost = item.get("unit_price")
                if raw_cost in (None, ""):
                    raw_cost = part["avg_cost"] if part["avg_cost"] is not None else (part["unit_price"] or 0)
                unit_cost = as_cost(raw_cost)
                # P1-8：按入参字段名严格区分 location_id / location_code / location 并强制校验（400）
                if self._explicit_location_value(item, "location_id", "location_code", "location") is not None:
                    line_loc_row = self._resolve_location_payload_conn(connection, item)
                else:
                    line_loc_row = header_loc_row
                parsed.append((item, part, qty, unit_cost, line_loc_row["id"] if line_loc_row else None))
            denominator = sum((p[2] if allocation == "quantity" else p[2] * p[3] for p in parsed), Decimal(0))
            if freight and denominator <= 0:
                raise AppError("运费分摊缺少有效金额或数量")
            # 最大余数法（largest remainder method）：按 1e-6 整数单位分配，每行非负且之和精确等于总运费
            total_units = int((freight * Decimal(1000000)).to_integral_value(rounding=ROUND_HALF_UP))
            weights_f = [Fraction(str(p[2] if allocation == "quantity" else p[2] * p[3])) for p in parsed]
            weight_sum_f = sum(weights_f, Fraction(0))
            if total_units > 0 and weight_sum_f <= 0:
                raise AppError("运费分摊缺少有效金额或数量")
            if weight_sum_f > 0:
                exact_units = [Fraction(total_units) * w / weight_sum_f for w in weights_f]
            else:
                exact_units = [Fraction(0) for _ in parsed]
            floor_units = [int(x) for x in exact_units]
            remaining_units = total_units - sum(floor_units)
            order = sorted(range(len(parsed)), key=lambda i: (-(exact_units[i] - floor_units[i]), i))
            for idx in order[:max(remaining_units, 0)]:
                floor_units[idx] += 1
            shares = [Decimal(u) / Decimal(1000000) for u in floor_units]
            if any(s < 0 for s in shares) or sum(shares, Decimal(0)) != freight:
                raise AppError("运费分摊尾差校验失败，请重试")
            version = self._next_version(connection)
            movements = []
            for index, (item, part, qty, base_cost, line_loc_id) in enumerate(parsed):
                share = shares[index]
                landed_total = (Decimal(qty) * base_cost + share).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
                fresh = self._get_part_row(connection, part["id"])
                movement = self._apply_movement(
                    connection, fresh, "inbound", qty, as_text(item.get("reason"), "原因"), as_text(item.get("note"), "备注"),
                    request_id if index == 0 else None, operator, version,
                    location=line_loc_id,
                    batch=as_text(item.get("batch"), "批次") or fresh["batch"], serial_no=as_text(item.get("serial_no"), "序列号"),
                    expiry_date=self._as_date(item.get("expiry_date"), "效期"), unit_cost=base_cost,
                    status=stock_status(item["status"]) if item.get("status") not in (None, "") else header_status,
                    ref_no=as_text(payload.get("ref_no"), "单号"), line_freight=share, line_amount=landed_total,
                )
                movement["line_freight"] = self._money6(share)
                movement["line_cost"] = self._money6(landed_total)
                movements.append(movement)
            allocated_sum = sum((Decimal(str(m["line_freight"])) for m in movements), Decimal(0))
            self._audit(connection, "inbound", "receipt", None, {
                "ref_no": as_text(payload.get("ref_no"), "单号"), "lines": len(parsed), "freight": self._money6(freight),
                "allocated_freight": self._money6(allocated_sum),
                "allocation": allocation, "amount": self._money6(sum((Decimal(str(m["amount"])) for m in movements), Decimal(0))),
            }, operator, version)
            result = {"idempotent": False, "movements": movements, "version": version, "freight": self._money6(freight), "allocated_freight": self._money6(allocated_sum)}
            self._save_idempotency_conn(connection, request_id, "receive_batch", payload, result)
            return result

    def alerts(self) -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            self._refresh_expired_conn(connection)
            self._sync_all_stock_conn(connection)
            low = []
            exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts WHERE active=1"))
            for row in sorted((p for p in exact_parts if p["stock"] < p["min_stock"]), key=lambda p: (p["stock"], p["id"])):
                low.append({"part_id": row["id"], "code": row["code"], "name": row["name"], "available": row["stock"], "min_stock": row["min_stock"], "shortage": row["min_stock"] - row["stock"], "unit": row["unit"], "stock_exception": row["stock_exception"]})
            limit = (date.fromisoformat(WarehouseStore._today()) + timedelta(days=30)).isoformat()
            expiring_rows = connection.execute(
                """SELECT s.*,p.code,p.name,l.code AS location_code FROM stock_items s JOIN parts p ON p.id=s.part_id JOIN locations l ON l.id=s.location_id
                   WHERE p.active=1 AND s.quantity>0 AND s.expiry_date<>'' AND s.expiry_date<=? ORDER BY s.expiry_date,s.id""", (limit,)
            ).fetchall()
            expiring = [dict(row) for row in expiring_rows]
            inactive = [dict(row) for row in connection.execute(
                """SELECT s.*,p.code,p.name,l.code AS location_code FROM stock_items s
                   JOIN parts p ON p.id=s.part_id JOIN locations l ON l.id=s.location_id
                   WHERE p.active=0 AND s.quantity>0 ORDER BY p.id,s.id""")]
            # 仅列出待核实的历史零价，不能自动覆盖真实的免费入库。
            review = [dict(row) for row in connection.execute(
                """SELECT s.*,p.code,p.name,p.avg_cost,l.code AS location_code FROM stock_items s
                   JOIN parts p ON p.id=s.part_id JOIN locations l ON l.id=s.location_id
                   WHERE s.quantity>0 AND s.unit_cost=0 AND p.avg_cost>0
                   AND (SELECT SUM(t.quantity*(p.avg_cost-t.unit_cost)) FROM stock_items t
                        WHERE t.part_id=p.id AND t.quantity>0)>0.0001 ORDER BY p.id,s.id""")]
            watches = self._exact_parts_conn(connection, connection.execute("SELECT p.*,w.created_at AS watched_at FROM watch_list w JOIN parts p ON p.id=w.part_id WHERE p.active=1 ORDER BY w.created_at DESC"))
            overdue_loans = [self._loan_dict(row) for row in self._loan_rows_conn(connection) if self._loan_dict(row)["overdue"]]
            replenishment = self._replenishment_payload(connection, 30, 30)
            return {
                "low_stock": low, "expiring": expiring, "watch_list": watches,
                "overdue_loans": overdue_loans, "replenishment": replenishment,
                "inactive_stock": inactive, "zero_cost_review": review,
                "inventory_exceptions": [{"part_id": p["id"], "status": p["stock_exception"]} for p in exact_parts if p["stock_exception"]],
                "count": len(low) + len(expiring) + len(overdue_loans) + len(inactive) + len(review),
            }

    def release_quarantine(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        """P0-2 单独接口：隔离库存（quarantine）放行/转换状态，不经过普通入库合并，写审计记录。"""
        target_status = as_text(payload.get("to_status"), "目标状态") or "available"
        source_status = as_text(payload.get("from_status"), "源状态") or "quarantine"
        if target_status not in {"available", "quarantine"} or source_status not in {"available", "quarantine"} or target_status == source_status:
            raise AppError("状态转换仅支持 quarantine 与 available 之间互转")
        with self._write_lock, self.connect() as connection:
            part_id = payload.get("part_id")
            if part_id not in (None, ""):
                part = self._get_part_row(connection, as_int(part_id, "part_id", 1))
            else:
                part = connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (as_text(payload.get("code"), "零部件编码", True),)).fetchone()
                if not part:
                    raise NotFoundError("零部件不存在")
            self._assert_stock_writable_conn(connection, part["id"])
            loc = self._resolve_location_payload_conn(connection, payload)
            batch = as_text(payload.get("batch"), "批次")
            serial_no = as_text(payload.get("serial_no"), "序列号")
            expiry_date = self._as_date(payload.get("expiry_date"), "效期")
            clauses = ["part_id=?", "status=?", "quantity>0"]
            params: list[Any] = [part["id"], source_status]
            for clause_col, val in (("location_id", loc["id"] if loc else None), ("batch", batch), ("serial_no", serial_no), ("expiry_date", expiry_date if "expiry_date" in payload else None)):
                if val not in (None, ""):
                    clauses.append(f"{clause_col}=?")
                    params.append(val)
            rows = connection.execute("SELECT * FROM stock_items WHERE " + " AND ".join(clauses) + " ORDER BY id", params).fetchall()
            if not rows:
                raise AppError("没有符合条件的隔离/状态库存明细")
            total_available = sum(int(r["quantity"]) for r in rows)
            quantity = as_int(payload.get("quantity", total_available), "转换数量", 1)
            if quantity > total_available:
                raise AppError(f"转换数量不能超过匹配明细总量 {total_available}")
            if target_status == "available":
                for r in rows:
                    exp = r["expiry_date"] or ""
                    if not self._valid_expiry(exp):
                        raise AppError("历史效期异常，请先核实，不能放行")
                    if exp and exp < self._today():
                        raise AppError(f"明细批次 {r['batch']} 已过效期（{exp}），不能转为可用")
            version = self._next_version(connection)
            remaining = quantity
            moved = 0
            trace_items = []
            for r in rows:
                if remaining <= 0:
                    break
                take = min(remaining, int(r["quantity"]))
                trace_items.append(self._status_trace_item(r, take, target_status))
                for stamp, qty in self._take_layers_conn(connection, r, take):
                    self._add_stock_item_conn(
                        connection, part["id"], r["location_id"], qty, r["batch"], r["serial_no"], r["expiry_date"],
                        target_status, received_at=stamp, unit_cost=r["unit_cost"], check_capacity=False,
                    )
                moved += take
                remaining -= take
            self._sync_part_stock_only_conn(connection, part["id"])
            connection.execute("UPDATE parts SET updated_at=?, updated_by=?, version=? WHERE id=?", (utc_now(), operator, version, part["id"]))
            self._audit(connection, "release", "part", part["id"], {
                "part_code": part["code"], "from_status": source_status, "to_status": target_status, "quantity": moved,
                "items": trace_items,
            }, operator, version)
            return {"part": dict(self._get_part_row(connection, part["id"])), "quantity": moved, "from_status": source_status, "to_status": target_status, "version": version}

    def update_watch(self, part_id: int, watched: bool = True) -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            self._get_part_row(connection, part_id)
            if watched:
                connection.execute("INSERT OR IGNORE INTO watch_list(part_id,created_at) VALUES(?,?)", (part_id, utc_now()))
            else:
                connection.execute("DELETE FROM watch_list WHERE part_id=?", (part_id,))
            return {"part_id": part_id, "watched": watched}

    # ------------------------------------------------------------------
    # v5.1 借出 / 归还单
    # ------------------------------------------------------------------

    @staticmethod
    def _as_date(value: Any, field: str) -> str:
        text = "" if value is None else str(value)
        if not WarehouseStore._valid_expiry(text):
            raise AppError(f"{field}必须是 YYYY-MM-DD 格式的日期")
        return text

    @staticmethod
    def _loan_dict(row: Any) -> dict[str, Any]:
        item = dict(row)
        today = date.fromisoformat(WarehouseStore._today())
        remaining = max(int(item["quantity"]) - int(item.get("returned_quantity") or 0), 0)
        overdue = item["status"] != "returned" and bool(item.get("due_date")) and item["due_date"] < today.isoformat()
        item["remaining"] = remaining
        item["overdue"] = overdue
        item["days_overdue"] = (today - date.fromisoformat(item["due_date"])).days if overdue else 0
        return item

    def _loan_rows_conn(self, connection: sqlite3.Connection, loan_id: int | None = None) -> list[sqlite3.Row]:
        query = """SELECT lo.*, p.code, p.name, p.unit, p.avg_cost, p.stock AS current_stock, l.code AS location_code
                   FROM loans lo JOIN parts p ON p.id=lo.part_id LEFT JOIN locations l ON l.id=lo.location_id"""
        params: list[Any] = []
        if loan_id is not None:
            query += " WHERE lo.id=?"
            params.append(loan_id)
        query += " ORDER BY lo.id DESC"
        return connection.execute(query, params).fetchall()

    def _loan_detail_conn(self, connection: sqlite3.Connection, loan_id: int) -> dict[str, Any]:
        rows = self._loan_rows_conn(connection, loan_id)
        if not rows:
            raise NotFoundError("借出单不存在")
        loan = self._loan_dict(rows[0])
        loan["items"] = [dict(item) for item in connection.execute(
            "SELECT *,quantity-returned_quantity AS remaining FROM loan_items WHERE loan_id=? ORDER BY id", (loan_id,)
        )]
        return loan

    @staticmethod
    def _record_loan_items_conn(connection: sqlite3.Connection, movement_id: int, direction: str, items: list[dict[str, Any]]) -> None:
        connection.executemany(
            """INSERT INTO movement_items(movement_id,direction,loan_item_id,stock_item_id,location_id,batch,
               serial_no,expiry_date,status,quantity,unit_cost,received_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(movement_id, direction, item["loan_item_id"], item["stock_item_id"], item["location_id"], item["batch"],
              item["serial_no"], item["expiry_date"], item["status"], item["quantity"], item["unit_cost"], item["received_at"])
             for item in items],
        )

    def create_loan(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        """借出单：从指定库位扣减可用库存并写 loan 流水，不改变累计出库/损耗计数。"""
        quantity = as_int(payload.get("quantity"), "借出数量", 1)
        borrower = as_text(payload.get("borrower"), "借款人", True)
        loan_date = self._as_date(payload.get("loan_date"), "借出日期") or self._today()
        due_date = self._as_date(payload.get("due_date"), "预计归还日期")
        note = as_text(payload.get("note"), "备注")
        request_id = as_text(payload.get("request_id"), "request_id") or None
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._idempotent_response_conn(connection, request_id, "create_loan", payload)
            if replay is not None:
                return replay
            part = self._prepare_stock_write_conn(connection, payload)
            location = self._resolve_location_payload_conn(connection, payload)
            if location is None:
                location = self._get_location(connection, part["location"] or "DEFAULT", False) or self._get_location(connection, "DEFAULT")
            batch = as_text(payload.get("batch"), "批次")
            version = self._next_version(connection)
            consumed = self._consume_stock_items_conn(
                connection, part["id"], quantity, location["id"], batch, as_text(payload.get("serial_no"), "序列号"),
                expiry_date_filter=self._as_date(payload.get("expiry_date"), "效期") or None,
            )
            now = utc_now()
            ref_no = as_text(payload.get("ref_no"), "借出单号") or f"LOAN-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
            try:
                cursor = connection.execute(
                    """INSERT INTO loans(ref_no, part_id, quantity, returned_quantity, location_id, borrower, loan_date, due_date, status, note, operator, created_at, updated_at)
                       VALUES(?, ?, ?, 0, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
                    (ref_no, part["id"], quantity, location["id"], borrower, loan_date, due_date, note, operator, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise AppError("借出单号已存在") from exc
            loan_id = cursor.lastrowid
            book_unit_cost, loan_cost = self._issue_cost(part, quantity)
            for item in consumed:
                item["loan_item_id"] = connection.execute(
                    """INSERT INTO loan_items(loan_id,location_id,batch,serial_no,expiry_date,status,quantity,unit_cost,received_at,book_unit_cost)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (loan_id, item["location_id"], item["batch"] or "", item["serial_no"] or "", item["expiry_date"] or "",
                     item["status"], item["quantity"], item["unit_cost"], item["received_at"], book_unit_cost),
                ).lastrowid
            batch = self._single_dimension(consumed, "batch")
            movement_cursor = connection.execute(
                """INSERT INTO movements(part_id,kind,quantity,reason,note,operator,request_id,version,created_at,location_id,batch,serial_no,expiry_date,unit_cost,amount,ref_no)
                   VALUES(?, 'loan', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (part["id"], quantity, f"借出：{borrower}", note, operator, request_id, version, now, location["id"], batch,
                 self._single_dimension(consumed, "serial_no"), self._single_dimension(consumed, "expiry_date"),
                  book_unit_cost, loan_cost, ref_no),
            )
            self._record_loan_items_conn(connection, movement_cursor.lastrowid, "out", consumed)
            connection.execute("UPDATE parts SET updated_at=?, updated_by=?, version=? WHERE id=?", (now, operator, version, part["id"]))
            self._sync_part_stock_only_conn(connection, part["id"])
            self._audit(connection, "loan", "loan", loan_id, {
                "ref_no": ref_no, "part_code": part["code"], "quantity": quantity, "borrower": borrower,
                "due_date": due_date, "location": location["code"], "batch": batch,
            }, operator, version)
            result = {
                "idempotent": False,
                "loan": self._loan_detail_conn(connection, loan_id),
                "movement": dict(connection.execute("SELECT * FROM movements WHERE id=?", (movement_cursor.lastrowid,)).fetchone()),
                "part": dict(self._get_part_row(connection, part["id"])),
            }
            self._save_idempotency_conn(connection, request_id, "create_loan", payload, result)
            return result

    def _select_return_items(self, items: list[sqlite3.Row], payload: dict[str, Any]) -> tuple[list[sqlite3.Row], int]:
        # 老客户端只传数量时沿用借出明细 ID 顺序。传入的维度必须同时命中，不能借用其他切片的余量。
        filters = {}
        if "loan_item_id" in payload:
            filters["id"] = as_int(payload["loan_item_id"], "借出明细 ID", 1)
        for key, label in (("batch", "批次"), ("serial_no", "序列号")):
            if key in payload:
                filters[key] = as_text(payload[key], label)
        if "expiry_date" in payload:
            filters["expiry_date"] = self._as_date(payload["expiry_date"], "效期")
        matched = [item for item in items if item["quantity"] > item["returned_quantity"]
                   and all(item[key] == value for key, value in filters.items())]
        available = sum(item["quantity"] - item["returned_quantity"] for item in matched)
        if not available:
            raise ConflictError("没有符合指定条件的未还借出明细")
        quantity = as_int(payload.get("quantity", available), "归还数量", 1)
        if quantity > available:
            raise ConflictError(f"归还数量不能超过匹配明细未还数量 {available}")
        if filters and quantity < available and len({
            (item["location_id"], item["batch"], item["serial_no"], item["expiry_date"], item["status"])
            for item in matched
        }) > 1:
            raise ConflictError("指定条件仍匹配多种实物，请指定借出明细 ID 或完整实物信息")
        return matched, quantity

    def return_loan(self, loan_id: int, payload: dict[str, Any] | None = None, operator: str = "local-user") -> dict[str, Any]:
        payload = payload or {}
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM loans WHERE id=?", (as_int(loan_id, "loan_id", 1),)).fetchone()
            if not row:
                raise NotFoundError("借出单不存在")
            if row["status"] == "returned":
                raise ConflictError("该借出单已全部归还")
            remaining = int(row["quantity"]) - int(row["returned_quantity"] or 0)
            self._refresh_expired_conn(connection)
            part = self._get_part_row(connection, row["part_id"])
            requested_location = self._resolve_location_payload_conn(connection, payload)
            before_qty = connection.execute("SELECT COALESCE(SUM(quantity),0) FROM stock_items WHERE part_id=?", (part["id"],)).fetchone()[0]
            loan_items = connection.execute(
                "SELECT * FROM loan_items WHERE loan_id=? ORDER BY id", (loan_id,)
            ).fetchall()
            if not loan_items:
                # 旧借出单缺少实际库存切片，未知实物只能进入隔离库存等待核对。
                connection.execute(
                    """INSERT INTO loan_items(loan_id,location_id,batch,serial_no,expiry_date,status,quantity,unit_cost,received_at)
                       VALUES(?,?,?,?,?,'quarantine',?,?,?)""",
                    (loan_id, row["location_id"] or self._get_location(connection, "DEFAULT")["id"], "", "", "",
                     remaining, self._part_cost(part), row["created_at"] or utc_now()),
                )
                loan_items = connection.execute(
                    "SELECT * FROM loan_items WHERE loan_id=? AND returned_quantity<quantity ORDER BY id", (loan_id,)
                ).fetchall()
            if (any(item["returned_quantity"] > item["quantity"] for item in loan_items)
                    or sum(item["quantity"] - item["returned_quantity"] for item in loan_items) != remaining):
                raise ConflictError("借出明细与未还数量不一致，已拒绝归还以避免追溯丢失")
            loan_items, quantity = self._select_return_items(loan_items, payload)
            now = utc_now()
            version = self._next_version(connection)
            to_add: list[dict[str, Any]] = []
            left = quantity
            for item in loan_items:
                if left <= 0:
                    break
                available = int(item["quantity"]) - int(item["returned_quantity"])
                take = min(left, available)
                expiry = item["expiry_date"] or ""
                status = item["status"]
                if not self._valid_expiry(expiry):
                    status = "quarantine"
                elif status == "available" and expiry and expiry < self._today():
                    status = "expired"
                location_id = requested_location["id"] if requested_location else self._resolve_location_conn(
                    connection, item["location_id"], "原归还库位已不可用，请选择新库位；库位", by="id")["id"]
                restored = self._add_stock_item_conn(
                    connection, part["id"], location_id, take, item["batch"] or "", item["serial_no"] or "",
                    expiry, status, received_at=item["received_at"], unit_cost=item["unit_cost"],
                )
                connection.execute("UPDATE loan_items SET returned_quantity=returned_quantity+? WHERE id=?", (take, item["id"]))
                to_add.append({
                    "loan_item_id": item["id"], "stock_item_id": restored["id"],
                    "book_unit_cost": item["book_unit_cost"] if item["book_unit_cost"] is not None else item["unit_cost"],
                    "location_id": location_id, "batch": item["batch"] or "", "serial_no": item["serial_no"] or "",
                    "expiry_date": expiry, "status": status, "quantity": take,
                    "unit_cost": float(item["unit_cost"] or 0), "received_at": item["received_at"],
                })
                left -= take
            returned_total = int(row["returned_quantity"] or 0) + quantity
            loan_status = "returned" if returned_total >= int(row["quantity"]) else "partial"
            total_cost = sum((Decimal(str(item["book_unit_cost"])) * item["quantity"] for item in to_add), Decimal(0))
            unit_cost = self._money6(total_cost / Decimal(quantity))
            avg_cost = self._money6((Decimal(str(self._part_cost(part))) * before_qty + total_cost) / (before_qty + quantity))
            connection.execute("UPDATE parts SET avg_cost=? WHERE id=?", (avg_cost, part["id"]))
            movement_cursor = connection.execute(
                """INSERT INTO movements(part_id,kind,quantity,reason,note,operator,request_id,version,created_at,location_id,batch,serial_no,expiry_date,unit_cost,amount,ref_no)
                   VALUES(?, 'return', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (part["id"], quantity, f"归还：{row['borrower']}", as_text(payload.get("note"), "备注"), operator,
                 version, now, requested_location["id"] if requested_location else row["location_id"],
                 self._single_dimension(to_add, "batch"), self._single_dimension(to_add, "serial_no"),
                 self._single_dimension(to_add, "expiry_date"), unit_cost, self._money6(total_cost), row["ref_no"]),
            )
            self._record_loan_items_conn(connection, movement_cursor.lastrowid, "in", to_add)
            connection.execute("UPDATE loans SET returned_quantity=?, status=?, updated_at=? WHERE id=?", (returned_total, loan_status, now, loan_id))
            connection.execute("UPDATE parts SET updated_at=?, updated_by=?, version=? WHERE id=?", (now, operator, version, part["id"]))
            self._sync_part_stock_only_conn(connection, part["id"])
            self._audit(connection, "return", "loan", loan_id, {
                "ref_no": row["ref_no"], "part_code": part["code"], "quantity": quantity, "remaining": remaining - quantity,
                "status": loan_status, "location": requested_location["code"] if requested_location else "original",
                "borrower": row["borrower"], "items": to_add,
            }, operator, version)
            return {"loan": self._loan_detail_conn(connection, loan_id), "part": dict(self._get_part_row(connection, part["id"])), "items": to_add}

    def list_loans(self, status: str = "", overdue_only: bool = False) -> list[dict[str, Any]]:
        with self.connect() as connection:
            items = [self._loan_dict(row) for row in self._loan_rows_conn(connection)]
        if status:
            items = [item for item in items if item["status"] == status]
        if overdue_only:
            items = [item for item in items if item["overdue"]]
        return items

    def get_loan(self, loan_id: int) -> dict[str, Any]:
        with self.connect() as connection:
            return self._loan_detail_conn(connection, loan_id)

    @staticmethod
    def _overdue_details_conn(connection: sqlite3.Connection, as_of: date, days: int) -> list[dict[str, Any]]:
        # 单次查询让单头与实物切片处于同一快照。极大天数也不能让日期减法越界。
        if days >= as_of.toordinal():
            return []
        cutoff = (as_of - timedelta(days=days)).isoformat()
        rows = connection.execute("""
            SELECT lo.id, lo.ref_no, lo.part_id, p.code, p.name, p.unit, lo.borrower,
                   lo.loan_date, lo.due_date, lo.status, lo.quantity, lo.returned_quantity,
                   lo.location_id, l.code AS location_code,
                   i.id AS item_id, i.location_id AS item_location_id, il.code AS item_location_code,
                   i.batch, i.serial_no, i.expiry_date, i.status AS item_status,
                   i.quantity - i.returned_quantity AS item_remaining
              FROM loans lo JOIN parts p ON p.id = lo.part_id
              LEFT JOIN locations l ON l.id = lo.location_id
              LEFT JOIN loan_items i ON i.loan_id = lo.id
              LEFT JOIN locations il ON il.id = i.location_id
             WHERE lo.status IN ('open', 'partial') AND lo.quantity > lo.returned_quantity
               AND lo.due_date <> '' AND lo.due_date <= ?
             ORDER BY lo.due_date, lo.id, i.id
        """, (cutoff,))
        details = []
        for _, group in groupby(rows, key=lambda row: row["id"]):
            slices = list(group)
            row = slices[0]
            loan = {key: row[key] for key in (
                "id", "ref_no", "part_id", "code", "name", "unit", "borrower", "loan_date", "due_date",
                "status", "quantity", "returned_quantity", "location_id", "location_code",
            )}
            loan["days_overdue"] = (as_of - date.fromisoformat(row["due_date"])).days
            loan["overdue"] = loan["days_overdue"] > 0
            loan["items"] = [{
                "id": s["item_id"], "location_id": s["item_location_id"], "location_code": s["item_location_code"],
                "batch": s["batch"], "serial_no": s["serial_no"], "expiry_date": s["expiry_date"],
                "status": s["item_status"], "remaining": s["item_remaining"],
            } for s in slices if s["item_id"] is not None and s["item_remaining"] > 0]
            balance = row["quantity"] - row["returned_quantity"]
            if row["item_id"] is None:
                # 旧单没有切片时只报告单据余额，查询不能补写实物。
                loan["remaining"] = balance
            else:
                loan["remaining"] = sum(s["remaining"] for s in loan["items"])
                if loan["remaining"] != balance or any(s["item_remaining"] < 0 for s in slices):
                    raise ConflictError(f"借出单 {row['ref_no']} 的明细与未还数量不一致，请核对")
            details.append(loan)
        return details

    def _report_date(self, as_of: str | None) -> str:
        if as_of is None:
            return self._today()
        if not as_of or not self._valid_expiry(as_of):
            raise AppError("as_of 必须是 YYYY-MM-DD 格式的日期")
        return as_of

    def overdue_loans(self, as_of: str | None = None, days: int = 1) -> dict[str, Any]:
        as_of = self._report_date(as_of)
        days = as_int(days, "days")
        with self.connect() as connection:
            items = self._overdue_details_conn(connection, date.fromisoformat(as_of), days)

        # 查询按到期日升序，首次遇到的单据就是该借用人最早到期的一单。
        borrowers = {}
        for loan in items:
            group = borrowers.setdefault(loan["borrower"], {
                "borrower": loan["borrower"], "loan_count": 0, "remaining": 0,
                "earliest_due_date": loan["due_date"], "max_days_overdue": loan["days_overdue"],
            })
            group["loan_count"] += 1
            group["remaining"] += loan["remaining"]
        return {
            "as_of": as_of, "days": days, "items": items, "by_borrower": list(borrowers.values()),
            "totals": {"loan_count": len(items), "borrower_count": len(borrowers),
                       "remaining": sum(item["remaining"] for item in items),
                       "max_days_overdue": items[0]["days_overdue"] if items else 0},
            "formula": OVERDUE_FORMULA,
        }

    @staticmethod
    def _expiry_bucket(remaining: int, days: int) -> str:
        if remaining < 0:
            return "expired"
        if remaining > days or remaining > 90:
            return "ok"
        if remaining <= 30:
            return "d0_30"
        return "d31_60" if remaining <= 60 else "d61_90"

    def expiry_alerts(self, as_of: str | None = None, days: int = 90) -> dict[str, Any]:
        baseline = date.fromisoformat(self._report_date(as_of))
        days = as_int(days, "days", 1)
        if days > 3650:
            raise AppError("days 不能超过 3650")
        items = []
        buckets = {key: {"count": 0, "quantity": 0} for key in EXPIRY_BUCKETS}
        totals = {"count": 0, "quantity": 0, "alert_count": 0, "alert_quantity": 0}
        parts, locations = {}, {}
        sql = """
            SELECT s.id AS stock_item_id, s.part_id, p.code, p.name, p.spec, p.unit,
                   s.location_id, l.code AS location_code, l.name AS location_name,
                   s.batch, s.serial_no, s.expiry_date, s.quantity
        """ + AVAILABLE_BATCHES_SQL + " AND s.expiry_date<>'' ORDER BY s.expiry_date, p.code, l.code, s.id"
        with self.connect() as connection:
            for row in connection.execute(sql):
                if not self._valid_expiry(row["expiry_date"]):
                    continue
                remaining = (date.fromisoformat(row["expiry_date"]) - baseline).days
                bucket = self._expiry_bucket(remaining, days)
                alert = remaining <= days
                items.append(dict(row, days_remaining=remaining, bucket=bucket, alert=alert))
                buckets[bucket]["count"] += 1
                buckets[bucket]["quantity"] += row["quantity"]
                # 查询已按效期排序，各组第一行即最早效期。
                for groups, key, fields in (
                    (parts, "part_id", ("part_id", "code", "name", "spec", "unit")),
                    (locations, "location_id", ("location_id", "location_code", "location_name")),
                ):
                    if row[key] not in groups:
                        groups[row[key]] = {**{k: row[k] for k in fields}, "earliest_expiry": row["expiry_date"],
                                            "count": 0, "quantity": 0, "alert_count": 0, "alert_quantity": 0}
                for group in (totals, parts[row["part_id"]], locations[row["location_id"]]):
                    group["count"] += 1
                    group["quantity"] += row["quantity"]
                    if alert:
                        group["alert_count"] += 1
                        group["alert_quantity"] += row["quantity"]
        return {
            "as_of": baseline.isoformat(), "days": days, "items": items, "buckets": buckets,
            "by_part": list(parts.values()), "by_location": list(locations.values()),
            "totals": totals, "formula": EXPIRY_FORMULA,
        }

    def fefo(self, part_id: int, quantity: int) -> dict[str, Any]:
        """按真实入库分层分配，最终按库存单元合并建议，避免重复列示可用量。"""
        quantity = as_int(quantity, "quantity", 1)
        if quantity > MAX_FEFO_QUANTITY:
            raise AppError("quantity 超出整数范围")
        today = self._today()
        sql = """
            SELECT s.id AS stock_item_id, s.location_id, l.code AS location_code, l.name AS location_name,
                   s.batch, s.serial_no, s.expiry_date, s.quantity, s.received_at, s.receipt_layers
        """ + AVAILABLE_BATCHES_SQL + " AND s.part_id=?"
        layers = []
        available = 0
        with self.connect() as connection:
            connection.execute("BEGIN")
            part = self._get_part_row(connection, part_id)
            for row in connection.execute(sql, (part["id"],)):
                expiry = row["expiry_date"] if self._valid_expiry(row["expiry_date"]) else ""
                if expiry and expiry < today:
                    continue
                available += row["quantity"]
                for stamp, qty in self._receipt_layers(row):
                    order = (not expiry, expiry, not stamp, stamp, row["location_code"], row["stock_item_id"])
                    layers.append((order, row, qty))

        remaining = quantity
        suggestions = {}
        for _, row, qty in sorted(layers, key=lambda layer: layer[0]):
            if not remaining:
                break
            key = row["stock_item_id"]
            if key not in suggestions:
                item = dict(row)
                del item["receipt_layers"]
                item["available_quantity"] = item.pop("quantity")
                item["suggested_quantity"] = 0
                item["invalid_expiry"] = not self._valid_expiry(item["expiry_date"])
                suggestions[key] = item
            take = min(remaining, qty)
            suggestions[key]["suggested_quantity"] += take
            remaining -= take
        return {
            "as_of": today, "part_id": part["id"], "code": part["code"], "name": part["name"], "unit": part["unit"],
            "ok": remaining == 0, "requested_quantity": quantity, "available_quantity": available,
            "suggested_quantity": quantity - remaining, "shortfall": remaining, "items": list(suggestions.values()),
        }

    # ------------------------------------------------------------------
    # v5.1 补货建议 + 看板（周转率 / 库龄）
    # ------------------------------------------------------------------

    @classmethod
    def _parts_with_outbound(cls, connection: sqlite3.Connection, start: str) -> list[dict[str, Any]]:
        """补货和健康评分共用同一窗口的出库量，保留没有出库或库存为零的在用零件。"""
        rows = connection.execute(
            "SELECT p.id, p.code, p.name, p.unit, p.supplier, p.stock, p.min_stock, p.avg_cost, p.unit_price,\n                      COALESCE(o.qty, 0) AS outbound_qty\n               FROM parts p LEFT JOIN (\n                   SELECT part_id, SUM(quantity) AS qty FROM movements\n                   WHERE kind='outbound' AND date(created_at,'+8 hours')>=? GROUP BY part_id\n               ) o ON p.id=o.part_id WHERE p.active=1 ORDER BY p.id", (start,)
        ).fetchall()
        return cls._exact_parts_conn(connection, rows)

    @staticmethod
    def _cover_quantity(outbound: int, days: int, cover_days: int) -> int:
        return (outbound * cover_days + days - 1) // days if outbound else 0

    @staticmethod
    def _replenishment_items(parts: list[sqlite3.Row], days: int, cover_days: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for part in parts:
            outbound_qty = int(part["outbound_qty"])
            # 补货覆盖量 = ceil(近 N 天出库总量 / N × 覆盖天数)，用整数运算避免浮点误差
            cover_qty = WarehouseStore._cover_quantity(outbound_qty, days, cover_days)
            target_stock = int(part["min_stock"]) + cover_qty
            suggested = target_stock - int(part["stock"])
            if suggested <= 0:
                continue
            avg_daily = round(outbound_qty / days, 4)
            unit_cost = WarehouseStore._part_cost(part)
            items.append({
                "part_id": part["id"], "code": part["code"], "name": part["name"], "unit": part["unit"],
                "supplier": part["supplier"], "available": int(part["stock"]), "min_stock": int(part["min_stock"]),
                "outbound_qty": outbound_qty, "avg_daily": avg_daily, "cover_days": cover_days, "cover_qty": cover_qty,
                "target_stock": target_stock, "suggested_qty": suggested, "unit_cost": unit_cost,
                "estimated_cost": round(suggested * unit_cost, 2),
                "below_min": int(part["stock"]) < int(part["min_stock"]),
            })
        items.sort(key=lambda item: (not item["below_min"], -item["suggested_qty"], item["code"]))
        return items

    @classmethod
    def _replenishment_payload(cls, connection: sqlite3.Connection, days: int, cover_days: int) -> dict[str, Any]:
        today = date.fromisoformat(WarehouseStore._today())
        start = (today - timedelta(days=days - 1)).isoformat()
        items = cls._replenishment_items(cls._parts_with_outbound(connection, start), days, cover_days)
        return {
            "days": days, "cover_days": cover_days, "start_date": start, "as_of": today.isoformat(),
            "formula": REPLENISH_FORMULA, "items": items, "count": len(items),
        }

    def replenishment(self, days: int = 30, cover_days: int = 30) -> dict[str, Any]:
        days = as_int(days, "统计天数", 1)
        cover_days = as_int(cover_days, "补货覆盖天数", 1)
        if days > 365:
            raise AppError("统计天数不能超过 365")
        if cover_days > 365:
            raise AppError("补货覆盖天数不能超过 365")
        with self.connect() as connection:
            self._sync_all_stock_conn(connection)
            return self._replenishment_payload(connection, days, cover_days)

    @classmethod
    def _amount_cents(cls, part: sqlite3.Row, quantity: int) -> int:
        """先按移动均价计算整项金额，再四舍五入到分。"""
        amount = Decimal(str(cls._part_cost(part))) * quantity
        return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))

    @classmethod
    def _share(cls, numerator: int, denominator: int) -> float:
        return cls._money4(Decimal(numerator) / denominator) if denominator else 0.0

    @classmethod
    def _abc_analysis(cls, parts: list[sqlite3.Row]) -> dict[str, Any]:
        items = []
        for part in parts:
            cents = cls._amount_cents(part, part["stock"])
            items.append({
                "id": part["id"], "code": part["code"], "name": part["name"], "quantity": part["stock"],
                "stock_exception": dict(part).get("stock_exception"),
                "amount_cents": cents, "amount": cents / 100,
            })
        items.sort(key=lambda item: (-item["amount_cents"], item["code"]))
        total = sum(item["amount_cents"] for item in items)
        classes = {key: {"sku_count": 0, "quantity": 0, "amount_cents": 0} for key in "ABC"}
        cumulative = 0
        for item in items:
            cents = item["amount_cents"]
            # 用加入本项前的累计分值判断，恰好达到阈值后仍需包含首个越线项。
            category = "C"
            if cents > 0:
                if cumulative * 100 <= total * 80:
                    category = "A"
                elif cumulative * 100 <= total * 95:
                    category = "B"
                cumulative += cents
            item.update(category=category, share=cls._share(cents, total),
                        cumulative_share=cls._share(cumulative, total))
            group = classes[category]
            group["sku_count"] += 1
            group["quantity"] += item["quantity"]
            group["amount_cents"] += cents

        totals = {"sku_count": len(items), "quantity": sum(item["quantity"] for item in items), "amount_cents": total}
        for group in [totals, *classes.values()]:
            group["amount"] = group["amount_cents"] / 100
            group["share"] = cls._share(group["amount_cents"], total)
        return {
            "totals": totals, "classes": classes, "items": items,
            "formula": "可用量 × 移动均价，逐 SKU 四舍五入到分。金额降序，同额按编码升序。"
                       "A 类截至累计占比首次超过 80% 的 SKU，随后 B 类截至首次超过 95% 的 SKU。"
                       "两类均含越线项，余项和零金额归 C。",
        }

    def analytics_abc(self) -> dict[str, Any]:
        """独立分类只需要当前可用量和成本，无需查询出库流水和入库层。"""
        with self._write_lock, self.connect() as connection:
            self._sync_all_stock_conn(connection)
            parts = self._exact_parts_conn(connection, connection.execute(
                "SELECT id, code, name, stock, avg_cost, unit_price FROM parts WHERE active=1"
            ))
        return self._abc_analysis(parts)

    @classmethod
    def _inventory_concentration(cls, abc: dict[str, Any], locations: dict[int, Counter]) -> dict[str, Any]:
        items = abc["items"]
        total = abc["totals"]["amount_cents"]
        amounts = Counter()
        for item in items:
            # 同一 SKU 可能分布在多个库位。按数量分摊整数分，余数相同时按库位码分配。
            quantity = item["quantity"]
            if not quantity:
                continue
            remaining = item["amount_cents"]
            remainders = []
            for location, qty in locations[item["id"]].items():
                cents, remainder = divmod(item["amount_cents"] * qty, quantity)
                amounts[location] += cents
                remaining -= cents
                remainders.append((-remainder, location))
            for _, location in sorted(remainders)[:remaining]:
                amounts[location] += 1

        distribution = [
            {"location": location, "amount_cents": cents, "amount": cents / 100, "share": cls._share(cents, total)}
            for location, cents in sorted(amounts.items(), key=lambda pair: (-pair[1], pair[0]))
        ]
        return {
            "empty": total == 0, "total_amount_cents": total,
            "top5_share": cls._share(sum(item["amount_cents"] for item in items[:5]), total),
            "top10_share": cls._share(sum(item["amount_cents"] for item in items[:10]), total),
            "hhi": cls._share(sum(item["amount_cents"] ** 2 for item in items), total ** 2),
            "location_hhi": cls._share(sum(cents ** 2 for cents in amounts.values()), total ** 2),
            "by_location": distribution,
            "formula": "Top N 为前 N 个 SKU 的金额占比。HHI 为各 SKU 金额占比的平方和，库位 HHI 按库位汇总后计算。"
                       "默认或空库位归未分配。可用总金额为零时占比和指数均记为零。",
        }

    @classmethod
    def _health_score(cls, parts: list[sqlite3.Row], totals: dict[str, Any], aged: Counter,
                      blocked: Counter, days: int) -> dict[str, Any]:
        physical_qty = totals["quantity"] + sum(blocked.values())
        formula = ("得分 = 100 − Σ(权重 × 对应占比)，最后四舍五入。无出库和库龄超过 90 天按可用金额，"
                   "隔离及过期按全部实物金额，金额分母为零时按对应数量。低库存按低于最低库存的在用 SKU 比例，"
                   "涉及金额按补至最低库存的缺口计算。各项独立扣分，风险列出单项扣分最高的 5 条。")
        if not physical_qty:
            return {"score": None, "status": "数据不足", "formula": formula, "factors": [], "risks": []}

        by_id = {p["id"]: p for p in parts}
        available = totals["amount_cents"]
        physical = available + sum(cls._amount_cents(by_id[pid], qty) for pid, qty in blocked.items())
        idle = {p["id"]: p["stock"] for p in parts if p["stock"] and not p["outbound_qty"]}
        shortages = {
            item["part_id"]: item["min_stock"] - item["available"]
            for item in cls._replenishment_items(parts, days, days) if item["below_min"]
        }
        # 金额按分汇总。扣分使用精确分数，展示精度不影响排序和最终的整数分。
        rules = [
            ("idle", f"近 {days} 天无出库", 30, idle, available or totals["quantity"], "分" if available else "数量"),
            ("aged", "库龄超过 90 天", 25, aged, available or totals["quantity"], "分" if available else "数量"),
            ("blocked", "隔离或过期", 25, blocked, physical or physical_qty, "分" if physical else "数量"),
            ("low_stock", "低于最低库存", 20, shortages, len(parts), "SKU"),
        ]
        factors = []
        risks = []
        total_deduction = Fraction(0)
        for key, label, weight, quantities, denominator, unit in rules:
            numerator = 0
            for part_id, qty in quantities.items():
                part = by_id[part_id]
                cents = cls._amount_cents(part, qty)
                basis = {"分": cents, "数量": qty, "SKU": 1}[unit]
                if not basis:
                    continue
                numerator += basis
                risks.append({
                    "code": part["code"], "factor": key, "reason": label, "quantity": qty,
                    "amount_cents": cents, "amount": cents / 100, "deduction": Fraction(weight * basis, denominator),
                })
            deduction = Fraction(weight * numerator, denominator) if denominator else Fraction(0)
            total_deduction += deduction
            factors.append({
                "key": key, "label": label, "weight": weight, "unit": unit, "numerator": numerator,
                "denominator": denominator, "share": cls._share(numerator, denominator),
                "deduction": cls._share(deduction.numerator, deduction.denominator),
            })
        risks.sort(key=lambda risk: (-risk["deduction"], risk["code"], risk["factor"]))
        risks = risks[:5]
        for risk in risks:
            deduction = risk["deduction"]
            risk["deduction"] = cls._share(deduction.numerator, deduction.denominator)
        return {
            "score": int(100 - total_deduction + Fraction(1, 2)), "status": "已评分",
            "formula": formula, "factors": factors, "risks": risks,
        }

    @staticmethod
    def _analysis_date(value: Any) -> date | None:
        return business_date(value)

    @staticmethod
    def _analysis_limit(value: Any, field: str, maximum: int, minimum: int = 1) -> int:
        value = as_int(value, field, minimum)
        if value > maximum:
            raise AppError(f"{field}不能超过 {maximum}")
        return value

    @classmethod
    def _stock_events_conn(cls, connection: sqlite3.Connection, start: str | None = None):
        """复用流水明细方向，旧汇总只推导能够确定的方向。查询不迁移或刷新库存。"""
        query = """SELECT m.*,i.id AS detail_id,i.direction AS detail_direction,
            i.batch AS detail_batch,i.quantity AS detail_quantity FROM movements m
            LEFT JOIN movement_items i ON i.movement_id=m.id"""
        if start:
            query += " WHERE date(m.created_at,'+8 hours')>=?"
        for row in connection.execute(query, (start,) if start else ()):
            movement = dict(row)
            unresolved_batch = row["detail_id"] is None and not movement["batch"]
            if row["detail_id"] is not None:
                slices = [{"direction": row["detail_direction"], "batch": row["detail_batch"], "quantity": row["detail_quantity"]}]
            else:
                direction = {"inbound": "in", "return": "in", "outbound": "out", "loss": "out", "loan": "out"}.get(movement["kind"])
                slices = [dict(movement, direction=direction)]
                if movement["kind"] == "transfer":
                    slices = [dict(movement, direction="out"), dict(movement, direction="in")]
            for item in slices:
                sign = {"in": 1, "out": -1}.get(item["direction"])
                yield {"part_id": movement["part_id"], "batch": item["batch"], "kind": movement["kind"],
                    "date": cls._analysis_date(movement["created_at"]), "quantity": item["quantity"],
                    "unresolved_batch": unresolved_batch, "direction": item["direction"],
                    "delta": sign * item["quantity"] if sign is not None else None}
        audit_sql = "SELECT created_at,payload FROM audit_logs WHERE action='create' AND entity_type='part'"
        if start:
            audit_sql += " AND date(created_at,'+8 hours')>=?"
        for row in connection.execute(audit_sql, (start,) if start else ()):
            for item in json.loads(row["payload"]).get("items", []):
                yield {"part_id": item["part_id"], "batch": item["batch"], "kind": "initial_stock",
                    "date": cls._analysis_date(row["created_at"]), "quantity": item["quantity"],
                    "direction": "in", "delta": item["quantity"], "unresolved_batch": False}

    def slow_moving(self, days: int = 90, cover_days: int = 30) -> dict[str, Any]:
        days = self._analysis_limit(days, "days", 3650)
        cover_days = self._analysis_limit(cover_days, "cover_days", 3650)
        today = date.fromisoformat(self._today())
        start = today - timedelta(days=days - 1)
        with self.connect() as connection:
            connection.execute("BEGIN")
            groups = {}
            ambiguous = Counter()
            for row in connection.execute("""SELECT s.*,p.code,p.name,p.unit,p.created_at AS part_created
                    FROM stock_items s JOIN parts p ON p.id=s.part_id WHERE s.quantity>0 ORDER BY p.id,s.batch,s.id"""):
                key = (row["part_id"], row["batch"])
                if key not in groups:
                    groups[key] = {"part_id": key[0], "code": row["code"], "name": row["name"], "unit": row["unit"],
                        "batch": key[1], "quantity": 0, "outbound_qty": 0, "history_outbound_qty": 0,
                        "last_outbound_date": None, "origins": [], "part_created": self._analysis_date(row["part_created"])}
                item = groups[key]
                item["quantity"] += row["quantity"]
                for stamp, _ in self._receipt_layers(row):
                    received = self._analysis_date(stamp)
                    if received and received <= today:
                        item["origins"].append((received, "receipt_layer"))
            for event in self._stock_events_conn(connection):
                if event["unresolved_batch"]:
                    ambiguous[event["part_id"]] += event["quantity"]
                    continue
                item = groups.get((event["part_id"], event["batch"]))
                stamp = event["date"]
                if item is None or stamp is None or stamp > today:
                    continue
                if event["kind"] == "outbound" and event["direction"] == "out":
                    item["history_outbound_qty"] += event["quantity"]
                    item["last_outbound_date"] = max(item["last_outbound_date"] or stamp, stamp)
                    if stamp >= start:
                        item["outbound_qty"] += event["quantity"]
                elif event["kind"] in ("inbound", "initial_stock") and event["direction"] == "in":
                    item["origins"].append((stamp, "earliest_inbound" if event["kind"] == "inbound" else "initial_stock"))
            items = []
            for item in groups.values():
                last = item["last_outbound_date"]
                origins = item.pop("origins")
                created = item.pop("part_created")
                if last:
                    anchor, basis = last, "last_outbound"
                elif origins:
                    anchor, basis = min(origins)
                elif created and created <= today:
                    anchor, basis = created, "part_created"
                else:
                    anchor, basis = None, "unknown"
                idle = (today - anchor).days if anchor else None
                reasonable = self._cover_quantity(item["outbound_qty"], days, cover_days)
                excess = max(0, item["quantity"] - reasonable)
                if idle is not None and idle >= days:
                    category = "slow" if item["history_outbound_qty"] else "dead"
                else:
                    category = "overstock" if excess else "normal"
                item.update(last_outbound_date=last.isoformat() if last else None, basis=basis,
                    basis_date=anchor.isoformat() if anchor else None, idle_days=idle, category=category,
                    reasonable_quantity=reasonable, excess_quantity=excess)
                item["unresolved_quantity"] = ambiguous[item["part_id"]]
                item["history_complete"] = not item["unresolved_quantity"]
                if not item["history_complete"]:
                    item.update(category="unresolved", data_quality="历史批次归属不完整", reasonable_quantity=None, excess_quantity=None)
                items.append(item)
            totals = {key: sum(item["category"] == key for item in items) for key in ("dead", "slow", "overstock", "normal")}
            totals.update(count=len(items), quantity=sum(i["quantity"] for i in items), excess_quantity=sum(i["excess_quantity"] or 0 for i in items))
            if ambiguous:
                totals["unresolved"] = sum(not item["history_complete"] for item in items)
            return {"as_of": today.isoformat(), "start_date": start.isoformat(), "days": days, "cover_days": cover_days,
                "formula": "合理持有量=ceil(近N天outbound数量/N×覆盖天数)，零消耗持有量为0；分类优先滞留阈值，dead为历史无出库，slow为历史曾出库。",
                "items": items, "totals": totals}

    def stock_flow(self, months: int = 6) -> dict[str, Any]:
        months = self._analysis_limit(months, "months", 24)
        today = date.fromisoformat(self._today())
        last_month = today.year * 12 + today.month - 1
        with self.connect() as connection:
            connection.execute("BEGIN")
            current = sum(int(r[0]) for r in connection.execute("SELECT quantity FROM stock_items WHERE quantity>0"))
            unresolved, historical_delta, future_quantity = 0, 0, 0
            rows = {}
            for index in range(last_month - months + 1, last_month + 1):
                year, month = divmod(index, 12)
                key = f"{year:04d}-{month + 1:02d}"
                next_year, next_month = divmod(index + 1, 12)
                end = min(today, date(next_year, next_month + 1, 1) - timedelta(days=1))
                rows[key] = {"month": key, "inbound_quantity": 0, "outbound_quantity": 0,
                    "other_quantity": 0, "other_net_quantity": 0, "unresolved_quantity": 0,
                    "net_change": 0, "has_data": False, "period_days": (end - date(year, month + 1, 1)).days + 1,
                    "unknown_kinds": set()}
            for event in self._stock_events_conn(connection):
                if event["date"] is not None and event["date"] > today:
                    future_quantity += event["quantity"]
                    event["date"] = today
                    rows[today.strftime("%Y-%m")]["future_date"] = True
                if event["date"] is None or event["delta"] is None:
                    unresolved += event["quantity"]
                if event["date"] is not None and event["date"] <= today:
                    historical_delta += event["delta"] or 0
                if event["date"] is None:
                    continue
                row = rows.get(event["date"].strftime("%Y-%m"))
                if row is None:
                    continue
                row["has_data"] = True
                delta = event["delta"]
                kind = event["kind"]
                if kind in ("inbound", "return") and delta is not None and delta > 0:
                    row["inbound_quantity"] += event["quantity"]
                elif kind in ("outbound", "loss", "loan") and delta is not None and delta < 0:
                    row["outbound_quantity"] += event["quantity"]
                else:
                    row["other_quantity"] += event["quantity"]
                    row["other_net_quantity"] += delta or 0
                    if delta is None:
                        row["unresolved_quantity"] += event["quantity"]
                    if kind not in MOVEMENT_KINDS and kind != "initial_stock":
                        row["unknown_kinds"].add(kind)
                row["net_change"] += delta or 0
            residual = current - historical_delta
            complete = not unresolved and residual == 0
            balance = current
            for row in reversed(list(rows.values())):
                row["closing_quantity"] = balance
                balance -= row["net_change"]
                row["opening_quantity"] = balance
                valid = complete and balance >= 0 and row["closing_quantity"] >= 0
                average = (balance + row["closing_quantity"]) / 2 if valid else None
                row["average_inventory"] = average
                row["turnover_days"] = round(average * row["period_days"] / row["outbound_quantity"], 4) if average is not None and average > 0 and row["outbound_quantity"] else None
                row["unknown_kinds"] = sorted(row["unknown_kinds"])
                row.setdefault("future_date", False)
            return {"as_of": today.isoformat(), "months": months, "current_quantity": current,
                "future_date": bool(future_quantity), "future_quantity": future_quantity,
                "history_complete": complete, "unresolved_quantity": unresolved, "opening_residual": residual,
                "formula": "期末从当前全部状态实物按月净变化反推；净变化=入库-出库+其他净变化；月均=(期初+期末)/2；周转天数=月均/出库×当月已过天数，缺失历史或零分母为null。",
                "items": list(rows.values())}

    @staticmethod
    def _aging_buckets(value: str) -> list[int]:
        if not isinstance(value, str):
            raise AppError("buckets 必须为逗号分隔的整数")
        values = value.split(",")
        if not 1 <= len(values) <= 5:
            raise AppError("buckets 必须包含 1 至 5 个边界")
        limits = [as_int(v, "buckets", 1) for v in values]
        if limits != sorted(set(limits)):
            raise AppError("buckets 必须严格递增")
        return limits

    def aging(self, buckets="30,60,90", location_id="", part_id="", group_by="part", as_of=None):
        with self._read_snapshot() as connection:
            return self._aging_conn(connection, buckets, location_id, part_id, group_by, as_of)

    def _aging_conn(self, connection, buckets, location_id="", part_id="", group_by="part", as_of=None):
        limits = self._aging_buckets(buckets)
        if group_by not in {'part', 'location'}:
            raise AppError('group_by 必须为 part 或 location')
        today = date.fromisoformat(self._report_date(as_of))
        labels = [f'{lo}-{hi}' for lo, hi in zip([0] + [n + 1 for n in limits], limits)] + [f'{limits[-1]}+']
        location_id, part_id = self._analysis_filters_conn(connection, location_id, part_id)
        sql = '''SELECT s.*,p.code,p.name,p.unit,l.code AS location_code FROM stock_items s
            JOIN parts p ON p.id=s.part_id JOIN locations l ON l.id=s.location_id WHERE s.quantity>0'''
        # 尾差先按全库稳定顺序归属，再筛选，独立查询仍可按整数金额对账。
        rows = connection.execute(sql + ' ORDER BY s.part_id,s.location_id,s.batch,s.id').fetchall()
        layers = [(row, self._receipt_layers(row)) for row in rows]
        wanted = {(r['part_id'], r['batch']) for r, ls in layers if any(business_date(stamp) is None for stamp, _ in ls)}
        origins = self._aging_origins_conn(connection, wanted)
        details, raw_amounts = [], []
        for row, ls in layers:
            # 较新入库层优先承接金额尾差，不改变业务出库的 FIFO 顺序。
            for layer_index, (stamp, quantity) in enumerate(reversed(ls)):
                received, basis = business_date(stamp), 'receipt_layer'
                if received is None:
                    received, basis = origins.get((row['part_id'], row['batch'])), 'earliest_inbound_inferred'
                age = max(0, (today - received).days) if received else None
                index = next((i for i, limit in enumerate(limits) if age <= limit), len(limits)) if age is not None else None
                cost = row['unit_cost']
                value = Decimal(str(cost)) * quantity if cost is not None and cost >= 0 else None
                details.append({**{k: row[k] for k in ('part_id','code','name','unit','batch','serial_no','location_id','location_code','status','expiry_date')},
                    'stock_item_id': row['id'], 'layer_index': layer_index, 'quantity': quantity,
                    'received_date': received.isoformat() if received else None, 'basis': basis if received else 'unknown',
                    'age_days': age, 'bucket': labels[index] if index is not None else 'unknown',
                    'future_received_date': bool(received and received > today), 'future_date': bool(received and received > today), 'unit_cost': cost, 'missing_cost': value is None})
                raw_amounts.append(value)
        for item, units in zip(details, self._allocate_money(raw_amounts)):
            item['amount_units'] = units
            item['amount'] = units / 10000 if units is not None else None
        details = [i for i in details if (location_id is None or i['location_id'] == location_id)
                   and (part_id is None or i['part_id'] == part_id)]
        def summarize(entries, identity):
            qty = sum(i['quantity'] for i in entries)
            known = sum(i['quantity'] for i in entries if i['age_days'] is not None)
            units = sum(i['amount_units'] or 0 for i in entries)
            missing = sum(i['quantity'] for i in entries if i['missing_cost'])
            unknown = [i for i in entries if i['age_days'] is None]
            return {**identity, 'quantity': qty, 'known_cost_quantity': qty - missing, 'missing_cost_quantity': missing,
                'amount_units': units, 'amount': units / 10000 if qty > missing or not qty else None,
                'unknown_age_quantity': sum(i['quantity'] for i in unknown),
                'unknown_age_amount': sum(i['amount_units'] or 0 for i in unknown) / 10000,
                'unknown_age_missing_cost_quantity': sum(i['quantity'] for i in unknown if i['missing_cost']),
                'future_received_quantity': sum(i['quantity'] for i in entries if i['future_received_date']),
                'average_age_days': round(sum(i['age_days'] * i['quantity'] for i in entries if i['age_days'] is not None) / known, 4) if known else None}
        def grouped(fields):
            groups = {}
            for item in details:
                groups.setdefault(tuple(item[f] for f in fields), []).append(item)
            result = []
            for entries in groups.values():
                first = entries[0]
                identity = {k: first[k] for k in ('part_id','code','name','unit')}
                identity.update({f: first[f] for f in fields})
                result.append(summarize(entries, identity))
            return result
        items = grouped(('part_id', 'location_id') if group_by == 'location' else ('part_id',))
        entry_groups = {}
        for item in details:
            key = (item['part_id'], item['location_id'] if group_by == 'location' else None)
            entry_groups.setdefault(key, []).append(item)
        for group in items:
            group.setdefault('location_id', None)
            entries = entry_groups[(group['part_id'], group['location_id'])]
            group['location_code'] = entries[0]['location_code'] if group_by == 'location' else None
            group['buckets'] = [summarize([i for i in entries if i['bucket'] == label], {'key': label}) for label in labels]
        totals = summarize(details, {})
        totals['amount'] = totals['amount_units'] / 10000
        items.sort(key=lambda i: (-i['amount_units'], i['part_id'], i['location_id'] or 0))
        details.sort(key=lambda i: (-(i['amount_units'] or 0), i['part_id'], i['location_id'], i['batch'], i['stock_item_id'], i['layer_index']))
        return {'as_of': today.isoformat(), 'buckets': labels, 'group_by': group_by, 'items': items, 'details': details,
            'by_batch': grouped(('part_id','batch')), 'by_location': grouped(('part_id','location_id')), 'by_part': grouped(('part_id',)),
            'totals': totals, 'formula': '按东八区日期统计全部正结余实物，未来日期夹为0并标记；日期缺口仅按匹配入库或期初审计推断，无法确定为unknown；未知库龄金额单列。金额按万分之一元累计舍入，尾差按零件/库位/批次/库存ID/入库层顺序分配。'}

    def loans_outstanding(self, overdue_days=30, limit=100, offset=0, _export_all=False):
        overdue_days = self._analysis_limit(overdue_days, 'overdue_days', 3650)
        limit = self._analysis_limit(limit, 'limit', 500)
        offset = as_int(offset, 'offset', 0)
        if offset > 1000000:
            raise AppError('offset不能超过 1000000')
        today = date.fromisoformat(self._today())
        with self.connect() as connection:
            connection.execute('BEGIN')
            rows = connection.execute('''SELECT lo.*,p.code,p.name,p.unit,i.id AS slice_id,
                i.quantity-i.returned_quantity AS slice_remaining,i.unit_cost AS slice_cost
                FROM loans lo JOIN parts p ON p.id=lo.part_id
                LEFT JOIN loan_items i ON i.loan_id=lo.id AND i.quantity>i.returned_quantity
                WHERE lo.status<>'returned' AND lo.quantity>lo.returned_quantity ORDER BY lo.id,i.id''')
            grouped = {}
            for row in rows:
                loan = grouped.setdefault(row['id'], {'row': dict(row), 'slices': []})
                if row['slice_id'] is not None:
                    loan['slices'].append((row['slice_remaining'],row['slice_cost']))
            items, parts = [], {}
            for loan in grouped.values():
                row, slices = loan['row'], loan['slices']
                remaining = row['quantity'] - row['returned_quantity']
                stamp = business_date(row['loan_date']) or business_date(row['created_at'])
                unknown_status = row['status'] not in {'open','partial'}
                days = max(0,(today-stamp).days) if stamp and not unknown_status else None
                overdue = max(0,days-overdue_days) if days is not None else None
                # 只使用实物借出切片原成本；旧单或不一致切片全部列为成本缺口。
                consistent = sum(q for q,_ in slices) == remaining
                missing = sum(q for q,c in slices if c is None or c < 0) if consistent else remaining
                raw = sum((Decimal(q)*Decimal(str(c)) for q,c in slices if c is not None and c >= 0),Decimal(0)) if consistent else Decimal(0)
                units = self._amount_units(raw)
                bucket = 'unknown' if overdue is None else 'not_overdue' if not overdue else '1-30' if overdue<=30 else '31-60' if overdue<=60 else '60+'
                item = {'loan_id': row['id'], 'ref_no': row['ref_no'], 'part_id': row['part_id'], 'code': row['code'],
                    'name': row['name'], 'unit': row['unit'], 'quantity': remaining, 'borrower': row['borrower'],
                    'loan_date': stamp.isoformat() if stamp else None, 'days_outstanding': days, 'overdue_days': overdue,
                    'overdue': bool(overdue), 'bucket': bucket, 'status': row['status'], 'unknown_status': unknown_status,
                    'overdue_quantity': remaining if overdue else 0, 'missing_cost_quantity': missing,
                    'amount_units': units, 'amount': units/10000 if remaining>missing else None,
                    'overdue_amount': units/10000 if overdue and remaining>missing else None if overdue else 0,
                    'cost_basis': 'loan_item_unit_cost' if consistent else 'unknown'}
                items.append(item)
                group = parts.setdefault(row['part_id'], {'part_id': row['part_id'], 'code': row['code'], 'name': row['name'], 'quantity': 0, 'loan_count': 0, 'overdue_count': 0})
                group['quantity'] += remaining
                group['loan_count'] += 1
                group['overdue_count'] += bool(overdue)
            items.sort(key=lambda i: (-(i['overdue_days'] or 0),i['loan_id']))
            totals = {'count': len(items), 'quantity': sum(i['quantity'] for i in items), 'overdue_count': sum(i['overdue'] for i in items)}
            summary = {**totals, 'overdue_quantity': sum(i['overdue_quantity'] for i in items),
                'amount': sum(i['amount_units'] for i in items)/10000,
                'overdue_amount': sum(i['amount_units'] for i in items if i['overdue'])/10000,
                'missing_cost_quantity': sum(i['missing_cost_quantity'] for i in items),
                'overdue_missing_cost_quantity': sum(i['missing_cost_quantity'] for i in items if i['overdue']),
                'unknown_status_quantity': sum(i['quantity'] for i in items if i['unknown_status']),
                'unknown_age_quantity': sum(i['quantity'] for i in items if i['days_outstanding'] is None)}
            by_bucket = []
            for key in ('not_overdue', '1-30', '31-60', '60+', 'unknown'):
                entries = [item for item in items if item['bucket'] == key]
                amount_units = sum(item['amount_units'] for item in entries)
                overdue_units = sum(item['amount_units'] for item in entries if item['overdue'])
                by_bucket.append({'bucket': key, 'count': len(entries),
                    'quantity': sum(item['quantity'] for item in entries),
                    'amount_units': amount_units, 'amount': amount_units / 10000,
                    'overdue_quantity': sum(item['overdue_quantity'] for item in entries),
                    'overdue_amount_units': overdue_units, 'overdue_amount': overdue_units / 10000,
                    'missing_cost_quantity': sum(item['missing_cost_quantity'] for item in entries)})
            return {'as_of': today.isoformat(), 'overdue_days': overdue_days, 'items': items if _export_all else items[offset:offset+limit],
                'totals': totals, 'summary': summary, 'by_bucket': by_bucket, 'limit': limit, 'offset': offset, 'has_more': offset+limit<len(items),
                'top_parts': sorted(parts.values(),key=lambda i:(-i['quantity'],i['part_id']))[:10],
                'formula': '未还量=借出量-已还量；只统计正余额且非returned；未知状态保留但不判断超期并标记。严格超过借出天数阈值才超期，与预计归还日独立。金额按实际未还loan_items.unit_cost原成本，缺切片或成本单列，已知金额汇总；limit默认100最多500，offset最多1000000；CSV完整导出。'}

    def export_aging_csv(self, buckets: str = "30,60,90", location_id: Any = "", part_id: Any = "", group_by: str = "part") -> str:
        report = self.aging(buckets, location_id, part_id, group_by)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["编码", "名称", "批次", "库位", "状态", "数量", "入库日期", "来源", "库龄天数", "分档", "单位成本", "金额", "成本缺失"])
        for item in report["details"]:
            writer.writerow(map(self._csv_safe_cell, [item[k] for k in ("code", "name", "batch", "location_code", "status", "quantity", "received_date", "basis", "age_days", "bucket", "unit_cost", "amount", "missing_cost")]))
        return output.getvalue()

    def export_loans_outstanding_csv(self, overdue_days=30, limit=100, offset=0):
        report = self.loans_outstanding(overdue_days,limit,offset,_export_all=True)
        return self._analysis_csv(report['items'], (
            ('loan_id','借出ID'),('ref_no','单号'),('code','编码'),('name','名称'),('quantity','数量'),('borrower','借用人'),
            ('loan_date','借出日期'),('days_outstanding','未还天数'),('overdue_days','超期天数'),('bucket','分档'),
            ('part_id','零件ID'),('unit','单位'),('status','状态'),('overdue','超期'),('unknown_status','未知状态'),
            ('overdue_quantity','超期数量'),('amount','未还金额'),('overdue_amount','超期金额'),('missing_cost_quantity','缺成本数量'),
            ('cost_basis','成本依据'),('amount_units','未还金额万分之一元')))

    def export_slow_moving_csv(self, days: int = 90, cover_days: int = 30) -> str:
        report = self.slow_moving(days, cover_days)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["编码", "名称", "批次", "分类", "滞留天数", "最近出库日期", "当前结余", "合理持有量", "超储量", "推导来源"])
        for item in report["items"]:
            writer.writerow(map(self._csv_safe_cell, [item[k] for k in ("code", "name", "batch", "category", "idle_days", "last_outbound_date", "quantity", "reasonable_quantity", "excess_quantity", "basis")]))
        return output.getvalue()

    def export_stock_flow_csv(self, months: int = 6) -> str:
        report = self.stock_flow(months)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["月份", "入库数量", "出库数量", "其他数量", "其他净变化", "净变动", "期初结余", "期末结余", "月均库存", "周转天数", "有活动", "未知类型", "未解析数量"])
        for item in report["items"]:
            values = [item[k] for k in ("month", "inbound_quantity", "outbound_quantity", "other_quantity", "other_net_quantity", "net_change", "opening_quantity", "closing_quantity", "average_inventory", "turnover_days", "has_data")]
            writer.writerow(map(self._csv_safe_cell, values + [",".join(item["unknown_kinds"]), item["unresolved_quantity"]]))
        return output.getvalue()

    def analytics(self, days: int = 30) -> dict[str, Any]:
        """按同一库存快照统计周转、库龄、ABC 分类、集中度和健康评分。"""
        days = as_int(days, "统计天数", 1)
        if days > 365:
            raise AppError("统计天数不能超过 365")
        today = date.fromisoformat(self._today())
        start = (today - timedelta(days=days - 1)).isoformat()
        with self._write_lock, self.connect() as connection:
            self._sync_all_stock_conn(connection)
            parts = self._parts_with_outbound(connection, start)
            cost_rows = connection.execute(
                "SELECT kind, COALESCE(SUM(amount), 0) AS amount FROM movements\n                   WHERE kind IN ('inbound','outbound') AND date(created_at,'+8 hours')>=? GROUP BY kind", (start,)
            ).fetchall()
            cost_map = {row["kind"]: Decimal(str(row["amount"] or 0)) for row in cost_rows}
            outbound_cost = cost_map.get("outbound", Decimal(0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            inbound_cost = cost_map.get("inbound", Decimal(0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            closing_value = sum((Decimal(p["stock"]) * Decimal(str(p["avg_cost"] or 0)) for p in parts), Decimal(0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            # 期初库存成本 = 期末 − 期间入库成本 + 期间出库成本（由流水金额反推，保证用的是真实数据）
            opening_value = max(Decimal(0), closing_value - inbound_cost + outbound_cost).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            average_value = ((opening_value + closing_value) / Decimal(2)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if average_value > 0:
                rate = float((outbound_cost / average_value).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
            else:
                rate = 0.0
            turnover = {
                "days": days, "start_date": start, "as_of": today.isoformat(),
                "outbound_cost": float(outbound_cost), "inbound_cost": float(inbound_cost),
                "opening_value": float(opening_value), "closing_value": float(closing_value),
                "average_value": float(average_value), "rate": rate, "annualized_rate": round(rate * 365 / days, 4),
                "formula": "库存周转率 = 近 N 天出库成本 / 平均库存成本；平均库存成本 = (期初库存成本 + 期末库存成本) / 2；期初 = 期末 − 期间入库成本 + 期间出库成本",
            }
            buckets = {key: {"key": key, "label": "", "min_days": low, "max_days": high, "quantity": 0, "value": Decimal(0), "parts": set()} for key, low, high in ANALYTICS_BUCKETS}
            labels = {"0-30": "0–30 天", "31-90": "31–90 天", "91-180": "91–180 天", "180+": "180 天以上"}
            unknown_received = 0
            locations = defaultdict(Counter)
            aged = Counter()
            blocked = Counter()
            rows = connection.execute(
                """SELECT s.quantity, s.received_at, s.receipt_layers, s.status, l.code AS location_code,
                          p.id AS part_id, p.avg_cost, p.unit_price
                   FROM stock_items s JOIN parts p ON p.id=s.part_id
                   LEFT JOIN locations l ON l.id=s.location_id
                   WHERE p.active=1 AND s.quantity>0 AND (
                       s.status IN ('quarantine','expired') OR
                       (s.status='available' AND (s.expiry_date='' OR s.expiry_date>=?))
                   )""", (today.isoformat(),)
            )
            for row in rows:
                part_id = row["part_id"]
                if row["status"] != "available":
                    blocked[part_id] += row["quantity"]
                    continue
                location = row["location_code"]
                if not location or location == "DEFAULT":
                    location = "未分配"
                locations[part_id][location] += row["quantity"]
                for stamp, quantity in self._receipt_layers(row):
                    received = business_day_sql(stamp) or ""
                    age_days = None
                    if received:
                        try:
                            age_days = max((today - date.fromisoformat(received)).days, 0)
                        except ValueError:
                            age_days = None
                    if age_days is None:
                        unknown_received += quantity
                        age_days = 0
                    if age_days > 90:
                        aged[part_id] += quantity
                    value = Decimal(quantity) * Decimal(str(self._part_cost(row)))
                    for key, low, high in ANALYTICS_BUCKETS:
                        if age_days >= low and (high is None or age_days <= high):
                            bucket = buckets[key]
                            bucket["quantity"] += quantity
                            bucket["value"] += value
                            bucket["parts"].add(row["part_id"])
                            break
            total_quantity = sum(bucket["quantity"] for bucket in buckets.values())
            total_value = sum((bucket["value"] for bucket in buckets.values()), Decimal(0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            aging_buckets = []
            for key, _, _ in ANALYTICS_BUCKETS:
                bucket = buckets[key]
                value = bucket["value"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                aging_buckets.append({
                    "key": key, "label": labels[key], "min_days": bucket["min_days"], "max_days": bucket["max_days"],
                    "quantity": bucket["quantity"], "value": float(value), "part_count": len(bucket["parts"]),
                    "share": round(bucket["quantity"] / total_quantity, 4) if total_quantity else 0.0,
                    "value_share": round(float(value / total_value), 4) if total_value > 0 else 0.0,
                })
            aging = {
                "as_of": today.isoformat(), "buckets": aging_buckets, "total_quantity": total_quantity,
                "total_value": float(total_value), "unknown_received_quantity": unknown_received,
                "formula": "库龄 = 今天 − 剩余入库层日期，同维度按先进先出核销，按 0–30 / 31–90 / 91–180 / 180+ 天分桶，金额 = 数量 × 平均成本",
            }
        abc = self._abc_analysis(parts)
        return {
            "days": days, "as_of": today.isoformat(), "turnover": turnover, "aging": aging,
            "inventory_exceptions": [{"part_id": p['id'], "status": p['stock_exception']} for p in parts if p['stock_exception']],
            "abc": abc, "inventory_concentration": self._inventory_concentration(abc, locations),
            "health_score": self._health_score(parts, abc["totals"], aged, blocked, days),
        }

    # ------------------------------------------------------------------
    # v5.1 零件自定义属性模板
    # ------------------------------------------------------------------

    def get_attr_template(self) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute("SELECT fields, updated_at FROM attr_template WHERE id=1").fetchone()
            fields: list[dict[str, Any]] = []
            updated_at = ""
            if row:
                try:
                    fields = json.loads(row["fields"] or "[]")
                except (TypeError, ValueError):
                    fields = []
                updated_at = row["updated_at"]
            return {"fields": fields, "updated_at": updated_at, "types": list(ATTR_TYPES)}

    def save_attr_template(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        fields = normalize_attr_fields(payload.get("fields", []))
        with self._write_lock, self.connect() as connection:
            now = utc_now()
            connection.execute(
                "INSERT INTO attr_template(id, fields, updated_at) VALUES(1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET fields=excluded.fields, updated_at=excluded.updated_at",
                (json.dumps(fields, ensure_ascii=False), now),
            )
            version = self._next_version(connection)
            self._audit(connection, "template", "attr_template", None, {"fields": [field["key"] for field in fields]}, operator, version)
        return {"fields": fields, "updated_at": now, "types": list(ATTR_TYPES)}

    # ------------------------------------------------------------------
    # v5.1 条码标签打印（/labels 页面数据接口）
    # ------------------------------------------------------------------

    def label_presets(self) -> list[dict[str, Any]]:
        return list(LABEL_PRESETS.values())

    def render_labels(self, payload: dict[str, Any]) -> dict[str, Any]:
        size_key = as_text(payload.get("size"), "标签尺寸") or "60x40"
        preset = LABEL_PRESETS.get(size_key)
        if not preset:
            raise AppError("标签尺寸预设不存在，可选：" + "、".join(LABEL_PRESETS.keys()))
        raw_items = payload.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise AppError("请至少选择一个零件")
        if len(raw_items) > 200:
            raise AppError("单次最多选择 200 个零件")
        cards: list[str] = []
        warnings = []
        with self.connect() as connection:
            for raw in raw_items:
                if not isinstance(raw, dict):
                    raise AppError("标签条目格式无效")
                part = None
                if raw.get("part_id") not in (None, ""):
                    part = connection.execute("SELECT * FROM parts WHERE id=? AND active=1", (as_int(raw.get("part_id"), "part_id", 1),)).fetchone()
                elif raw.get("code"):
                    part = connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (as_text(raw.get("code"), "零部件编码"),)).fetchone()
                if not part:
                    raise NotFoundError("标签对应的零部件不存在")
                quantity = as_int(raw.get("quantity", raw.get("qty", 1)), "标签数量", 1)
                if quantity > 500:
                    raise AppError("单个零件的标签数量不能超过 500")
                if len(cards) + quantity > 2000:
                    raise AppError("单次打印的标签总数不能超过 2000 张")
                card = render_label_card(dict(part), preset, warnings)
                cards.extend([card] * quantity)
        labels_html = "".join(cards)
        return {
            "size": preset, "count": len(cards), "labels_html": labels_html, "warnings": warnings,
            "html": self._labels_print_document(labels_html, preset),
        }

    @staticmethod
    def _labels_print_document(labels_html: str, preset: dict[str, Any]) -> str:
        return (
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>零件条码标签</title><style>"
            "@page{size:auto;margin:4mm}"
            "body{margin:0;font-family:\"Microsoft YaHei\",Arial,sans-serif;color:#111827}"
            ".labels{display:flex;flex-wrap:wrap;gap:2mm}"
            ".label{box-sizing:border-box;border:1px dashed #9ca3af;border-radius:2mm;padding:1.5mm 2mm;display:flex;flex-direction:column;justify-content:space-between;overflow:hidden;background:#fff;page-break-inside:avoid;break-inside:avoid}"
            ".label-head{display:flex;justify-content:space-between;align-items:baseline;gap:2mm}"
            ".label-name{font-weight:700;font-size:10pt;line-height:1.1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
            ".label-field{font-size:6.5pt;color:#374151;white-space:nowrap}"
            ".label-body{display:flex;justify-content:space-between;align-items:center;gap:1.5mm;flex:1;min-height:0}"
            ".label-text{min-width:0;flex:1}.label-code{font-family:Consolas,monospace;font-weight:700;font-size:9pt;word-break:break-all}"
            ".label-meta{font-size:6.5pt;color:#4b5563;line-height:1.25}.label-qty{font-size:6.5pt;color:#6b7280}"
            ".label-qr{flex:0 0 auto;display:flex;align-items:center;justify-content:center}"
            ".label-qr svg{display:block;width:var(--qr);height:var(--qr)}"
            ".label-barcode{display:flex;justify-content:center;align-items:center;height:7.5mm;overflow:hidden}"
            ".label-barcode svg{display:block;max-width:100%;height:100%;width:auto}"
            "</style></head><body><div class=\"labels\" style=\"--qr:" + str(preset.get("qr_mm", 16)) + "mm\">" + labels_html + "</div></body></html>"
        )

    # ------------------------------------------------------------------
    # v5.1 库位树 / 盘点 / 借出 / 补货 / 看板之后的报表
    # ------------------------------------------------------------------

    def reports(self, days: int = 7) -> dict[str, Any]:
        days = as_int(days, "days", 1)
        if days not in {7, 30, 90}:
            raise AppError("days 只能是 7、30 或 90")
        today = self._today()
        end = date.fromisoformat(today)
        start = (end - timedelta(days=days - 1)).isoformat()
        with self._write_lock, self._read_snapshot() as connection:
            daily_out = {row["day"]: row["quantity"] for row in connection.execute(
                "SELECT date(created_at,'+8 hours') AS day,SUM(quantity) AS quantity FROM movements WHERE kind='outbound' AND date(created_at,'+8 hours')>=? GROUP BY day", (start,)).fetchall()}
            daily_out = {key: int(value) for key, value in daily_out.items()}
            total_out = sum(daily_out.values())
            average = Decimal(str(total_out)) / Decimal(days)
            # P1-9：按零件分别汇总窗口内出库量，日均出库与周转天数不套用全仓均值
            part_out = {row["part_id"]: int(row["quantity"] or 0) for row in connection.execute(
                "SELECT part_id, SUM(quantity) AS quantity FROM movements WHERE kind='outbound' AND date(created_at,'+8 hours')>=? GROUP BY part_id", (start,)
            ).fetchall()}

            def apply_turnover(item: dict[str, Any], part_key: str, stock: int) -> None:
                out_qty = part_out.get(int(item[part_key]), 0)
                part_avg = Decimal(out_qty) / Decimal(days) if out_qty else Decimal(0)
                item["outbound_window_qty"] = out_qty
                item["avg_daily_outbound"] = float(part_avg)
                item["turnover_days"] = round(float(Decimal(stock or 0) / part_avg), 4) if out_qty > 0 else None
                item["turnover_label"] = "正常" if out_qty > 0 else "无周转/呆滞"

            top = [dict(row) for row in connection.execute(
                "SELECT p.id AS part_id,p.code,p.name,COALESCE(SUM(m.quantity),0) AS quantity\n                   FROM movements m JOIN parts p ON p.id=m.part_id WHERE m.kind='outbound' AND date(m.created_at,'+8 hours')>=?\n                   GROUP BY p.id", (start,)).fetchall()]
            for item in top:
                item['quantity'] = int(item['quantity'])
            top = sorted(top, key=lambda i: (-i['quantity'], i['code'], i['part_id']))[:20]
            exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts"), today)
            current_stocks = {p["id"]: p["stock"] for p in exact_parts}
            first_dates = dict(connection.execute(f"""SELECT part_id, MIN(received_at) FROM stock_items
                WHERE {AVAILABLE_STOCK_SQL} AND quantity>0 AND received_at<>'' GROUP BY part_id""", (today,)))
            for item in top:
                current_stock = current_stocks.get(item["part_id"], 0)
                apply_turnover(item, "part_id", current_stock or 0)
            daily_in = {row["day"]: row["quantity"] for row in connection.execute(
                "SELECT date(created_at,'+8 hours') AS day,SUM(quantity) AS quantity FROM movements WHERE kind='inbound' AND date(created_at,'+8 hours')>=? GROUP BY day", (start,)).fetchall()}
            daily = []
            for offset in range(days):
                day = end - timedelta(days=days - 1 - offset)
                key = day.isoformat()
                daily.append({"date": key, "inbound": int(daily_in.get(key, 0) or 0), "outbound": int(daily_out.get(key, 0) or 0)})
            parts = sorted((p for p in exact_parts if p["active"] and p["stock"] > 0), key=lambda p: (-p["stock"], p["id"]))
            for item in parts:
                apply_turnover(item, "id", item["stock"])
                # P1-10：库龄只统计当前在库数量 > 0 的明细
                first = first_dates.get(item["id"])
                item["earliest_inbound_at"] = first or ""
                item["idle"] = part_out.get(int(item["id"]), 0) == 0
            return {"inventory_exceptions": [{"part_id": p["id"], "status": p["stock_exception"]} for p in exact_parts if p["stock_exception"]], "days": days, "start_date": start, "outbound_top": top, "slow_moving": [p for p in parts if p["idle"]], "aging": parts, "daily": daily, "daily_average_outbound": float(average)}

    def _count_sheet_dict(self, connection: sqlite3.Connection, sheet_id: int) -> dict[str, Any]:
        sheet = connection.execute("SELECT * FROM count_sheets WHERE id=?", (sheet_id,)).fetchone()
        if not sheet:
            raise NotFoundError("盘点单不存在")
        result = dict(sheet)
        result["lines"] = [dict(row) for row in connection.execute(
            """SELECT c.*,p.code,p.name,l.code AS location_code FROM count_lines c
               JOIN parts p ON p.id=c.part_id JOIN locations l ON l.id=c.location_id WHERE c.sheet_id=? ORDER BY c.id""", (sheet_id,)
        ).fetchall()]
        return result

    def create_count_sheet(self, payload: dict[str, Any], operator: str = "local-user") -> dict[str, Any]:
        ref_no = as_text(payload.get("ref_no"), "盘点单号") or f"COUNT-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        with self._write_lock, self.connect() as connection:
            location = self._resolve_location_payload_conn(connection, payload)
            batch_filter = as_text(payload.get("batch"), "批次")
            scope = "location_batch" if location and batch_filter else "location" if location else "batch" if batch_filter else "all"
            if as_text(payload.get("scope"), "盘点范围") not in ("", scope):
                raise AppError("盘点范围与实际库位、批次筛选条件不一致")
            self._sync_all_stock_conn(connection)
            subtree_ids = self._location_subtree_ids(connection, location["id"]) if location else None
            snapshot_version = int(self._meta_value(connection, "data_version", "0"))
            try:
                cursor = connection.execute(
                    "INSERT INTO count_sheets(ref_no,scope,location_id,batch,status,snapshot_version,snapshot_at,operator,note) VALUES(?,?,?,?,'draft',?,?,?,?)",
                    (ref_no, scope, location["id"] if location else None, batch_filter, snapshot_version, utc_now(), operator, as_text(payload.get("note"), "备注")),
                )
            except sqlite3.IntegrityError as exc:
                raise AppError("盘点单号已存在") from exc
            sheet_id = cursor.lastrowid
            requested = payload.get("lines")
            if requested is not None and not isinstance(requested, list):
                raise AppError("盘点明细必须是数组")
            if requested:
                items = requested
            else:
                stock_rows = self._stock_distribution_conn(connection, location_ids=subtree_ids)
                # P0-4：按完整维度（零件+库位+批次+序列号+效期+状态）聚合，避免不同序列号/效期共用一行
                aggregate: dict[tuple[int, int, str, str, str, str], int] = {}
                for row in stock_rows:
                    if batch_filter and (row.get("batch") or "") != batch_filter:
                        continue
                    key = (
                        int(row["part_id"]), int(row["location_id"]), row.get("batch") or "",
                        row.get("serial_no") or "", row.get("expiry_date") or "", row.get("status") or "available",
                    )
                    aggregate[key] = aggregate.get(key, 0) + int(row["quantity"])
                items = [
                    {"part_id": p_id, "location_id": loc_id, "batch": b, "serial_no": s, "expiry_date": exp, "status": st}
                    for (p_id, loc_id, b, s, exp, st) in sorted(aggregate.keys())
                ]
                if not location and not batch_filter:
                    existing_parts = {key[0] for key in aggregate}
                    default = self._get_location(connection, "DEFAULT")
                    for part in connection.execute("SELECT id,batch FROM parts WHERE active=1").fetchall():
                        if part["id"] not in existing_parts:
                            items.append({"part_id": part["id"], "location_id": default["id"], "batch": part["batch"]})
            seen_keys: set[tuple[int, int, str, str, str, str]] = set()
            for item in items:
                if not isinstance(item, dict):
                    raise AppError("盘点明细格式无效")
                part_id = as_int(item.get("part_id"), "part_id", 1)
                part_row = self._get_part_row(connection, part_id)
                loc = self._resolve_location_payload_conn(connection, item) if self._explicit_location_value(item, "location_id", "location_code", "location") is not None else (location or self._get_location(connection, "DEFAULT"))
                if subtree_ids is not None and loc["id"] not in subtree_ids:
                    raise AppError(f"库位 {loc['code']} 不在本次盘点的库位范围内")
                batch = as_text(item.get("batch"), "批次")
                serial_no = as_text(item.get("serial_no"), "序列号")
                status = stock_status(item.get("status"))
                # 自动盘点可以列出历史异常隔离行，仍禁止手填非法效期或把它放行。
                expiry_date = item["expiry_date"] if not requested and status == "quarantine" else self._as_date(item.get("expiry_date"), "效期")
                if batch_filter and batch != batch_filter:
                    raise AppError(f"盘点明细批次 {batch or '（空）'} 不在批次 {batch_filter} 的范围内")
                dim_key = (part_id, int(loc["id"]), batch, serial_no, expiry_date, status)
                if dim_key in seen_keys:
                    raise AppError(f"盘点明细完整维度重复（零件 {part_row['code']} 库位 {loc['code']} 批次 {batch} 序列号 {serial_no} 状态 {status}），请合并后再提交")
                seen_keys.add(dim_key)
                # P1-5：账面数量与版本快照一律由服务端读取生成，忽略客户端传入的 book_quantity
                book = int(connection.execute(
                    "SELECT COALESCE(SUM(quantity),0) FROM stock_items WHERE part_id=? AND location_id=? AND batch=? AND serial_no=? AND expiry_date=? AND status=?",
                    (part_id, loc["id"], batch, serial_no, expiry_date, status),
                ).fetchone()[0] or 0)
                try:
                    connection.execute(
                        "INSERT INTO count_lines(sheet_id,part_id,location_id,batch,serial_no,expiry_date,status,part_version,book_quantity) VALUES(?,?,?,?,?,?,?,?,?)",
                        (sheet_id, part_id, loc["id"], batch, serial_no, expiry_date, status, int(part_row["version"]), book),
                    )
                except sqlite3.IntegrityError as exc:
                    raise AppError("盘点明细写入冲突，拒绝重复或吞行") from exc
            return self._count_sheet_dict(connection, sheet_id)

    def list_count_sheets(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM count_sheets ORDER BY id DESC").fetchall()]

    def get_count_sheet(self, sheet_id: int) -> dict[str, Any]:
        with self.connect() as connection:
            return self._count_sheet_dict(connection, sheet_id)

    def post_count_sheet(self, sheet_id: int, payload: dict[str, Any] | None = None, operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._post_count_sheet_conn(connection, sheet_id, payload or {}, operator)
            return self._count_sheet_dict(connection, sheet_id)

    def _invalidate_count_sheet_conn(self, connection: sqlite3.Connection, sheet_id: int, reason: str, operator: str) -> None:
        connection.execute("UPDATE count_sheets SET status='needs_recount' WHERE id=? AND status='draft'", (sheet_id,))
        self._audit(connection, "needs_recount", "count_sheet", sheet_id, {"reason": reason}, operator, self._next_version(connection))

    def _post_count_sheet_conn(self, connection: sqlite3.Connection, sheet_id: int, payload: dict[str, Any], operator: str) -> None:
        sheet = connection.execute("SELECT * FROM count_sheets WHERE id=?", (sheet_id,)).fetchone()
        if not sheet:
            raise NotFoundError("盘点单不存在")
        if sheet["status"] == "needs_recount":
            raise ConflictError("该盘点单快照已失效，需重新盘点（needs_recount），请重新创建盘点单")
        if sheet["status"] != "draft":
            raise AppError("只有草稿盘点单可以过账")
        # 同一事务内先刷新过期状态（同步 stock/version 并做成本加权合并），再读取当前版本比对快照
        self._refresh_expired_conn(connection)
        input_lines = {str(item.get("line_id")): item for item in (payload.get("lines") or []) if isinstance(item, dict)}
        lines = connection.execute("SELECT * FROM count_lines WHERE sheet_id=? ORDER BY id", (sheet_id,)).fetchall()
        part_rows: dict[int, sqlite3.Row] = {}
        conflict_message: str | None = None
        for line in lines:
            part = self._get_part_row(connection, line["part_id"])
            part_rows[int(line["part_id"])] = part
            if line["part_version"] is None or int(line["part_version"]) < 0:
                conflict_message = f"盘点明细（零件 {part['code']}）缺少有效版本快照，需重新盘点"
                break
            if int(part["version"]) != int(line["part_version"]):
                conflict_message = (
                    f"零件 {part['code']} 在盘点期间库存已变动（当前版本 {part['version']}，快照版本 {line['part_version']}），请重新盘点后再过账"
                )
                break
        if conflict_message:
            # 两入口均在写入第一条实盘结果之前结束事务，只提交过期刷新、失效状态与审计。
            self._invalidate_count_sheet_conn(connection, sheet_id, conflict_message, operator)
            connection.commit()
            raise ConflictError(conflict_message)
        version = self._next_version(connection)
        posted = 0
        for line in lines:
            item = input_lines.get(str(line["id"]))
            counted = line["counted_quantity"] if item is None else as_strict_int(item.get("counted_quantity"), "实盘数量", 0)
            if counted is None:
                raise AppError("每条盘点明细都必须录入实盘数量")
            difference = int(counted) - int(line["book_quantity"])
            movement = None
            if difference:
                kind = "inbound" if difference > 0 else "outbound"
                movement = self._apply_movement(connection, part_rows[int(line["part_id"])], kind, abs(difference), "盘点差异", "", None, operator, version,
                                     location=line["location_id"], batch=line["batch"], serial_no=line["serial_no"],
                                     expiry_date=line["expiry_date"], status=line["status"], expiry_date_filter=line["expiry_date"],
                                     exact_dimensions=True, allow_non_available=True, movement_kind="adjustment", ref_no=sheet["ref_no"])
                part_rows[int(line["part_id"])] = self._get_part_row(connection, line["part_id"])
                posted += 1
            connection.execute(
                """UPDATE count_lines SET counted_quantity=?,difference=?,posted_quantity=?,unit_cost=?,amount=?,movement_id=?
                   WHERE id=?""", (counted, difference, difference, movement["unit_cost"] if movement else None,
                                   movement["amount"] if movement else 0, movement["id"] if movement else None, line["id"]),
            )
        connection.execute("UPDATE count_sheets SET status='posted',posted_at=? WHERE id=?", (utc_now(), sheet_id))
        self._audit(connection, "adjust", "count_sheet", sheet_id, {"ref_no": sheet["ref_no"], "lines": len(lines), "changed": posted}, operator, version)

    def reverse_count_sheet(self, sheet_id: int, operator: str = "local-user") -> dict[str, Any]:
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            sheet = connection.execute("SELECT * FROM count_sheets WHERE id=?", (sheet_id,)).fetchone()
            if not sheet:
                raise NotFoundError("盘点单不存在")
            if sheet["status"] != "posted":
                raise AppError("只有已过账盘点单可以冲销")
            self._refresh_expired_conn(connection)
            version = self._next_version(connection)
            lines = connection.execute("SELECT * FROM count_lines WHERE sheet_id=?", (sheet_id,)).fetchall()
            for line in lines:
                posted = int(line["posted_quantity"] or 0)
                if not posted:
                    continue
                part = self._get_part_row(connection, line["part_id"])
                if line["unit_cost"] is None or line["amount"] is None:
                    raise ConflictError("历史盘点缺少可核实的过账金额，不能直接冲销")
                kind = "outbound" if posted > 0 else "inbound"
                self._apply_movement(connection, part, kind, abs(posted), "盘点冲销", "", None, operator, version,
                                     location=line["location_id"], batch=line["batch"], serial_no=line["serial_no"],
                                     expiry_date=line["expiry_date"], status=line["status"], expiry_date_filter=line["expiry_date"],
                                     unit_cost=line["unit_cost"], line_amount=line["amount"],
                                     exact_dimensions=True, allow_non_available=True, movement_kind="reversal", ref_no=f"REV-{sheet['ref_no']}")
            connection.execute("UPDATE count_sheets SET status='reversed',reversed_at=? WHERE id=?", (utc_now(), sheet_id))
            connection.execute(
                "UPDATE count_adjustments SET status='reversed', reversed_at=? WHERE sheet_id=? AND status='posted'",
                (utc_now(), sheet_id),
            )
            self._audit(connection, "reverse", "count_sheet", sheet_id, {"ref_no": sheet["ref_no"]}, operator, version)
            return self._count_sheet_dict(connection, sheet_id)

    def _count_variance_conn(self, connection: sqlite3.Connection, sheet_id: int) -> dict[str, Any]:
        sheet = connection.execute("SELECT * FROM count_sheets WHERE id=?", (sheet_id,)).fetchone()
        if not sheet:
            raise NotFoundError("盘点单不存在")
        rows = connection.execute(
            """SELECT c.*, p.code, p.name, p.unit, l.code AS location_code
               FROM count_lines c JOIN parts p ON p.id=c.part_id JOIN locations l ON l.id=c.location_id
               WHERE c.sheet_id=? ORDER BY c.id""", (sheet_id,)
        ).fetchall()
        gains: list[dict[str, Any]] = []
        losses: list[dict[str, Any]] = []
        uncounted = 0
        for row in rows:
            counted = row["counted_quantity"]
            if counted is None:
                uncounted += 1
                continue
            difference = int(counted) - int(row["book_quantity"])
            if difference == 0:
                continue
            if row["unit_cost"] is None or row["amount"] is None:
                raise ConflictError("历史盘点缺少可核实的过账金额，请核对原始流水")
            entry = {
                "line_id": row["id"], "part_id": row["part_id"], "code": row["code"], "name": row["name"],
                "location_code": row["location_code"], "batch": row["batch"],
                "serial_no": row["serial_no"], "expiry_date": row["expiry_date"], "status": row["status"],
                "book_quantity": row["book_quantity"],
                "counted_quantity": counted, "difference": difference, "quantity": abs(difference),
                "unit_cost": row["unit_cost"], "amount": row["amount"], "movement_id": row["movement_id"],
                "type": "gain" if difference > 0 else "loss",
            }
            (gains if difference > 0 else losses).append(entry)
        total_gain_qty = sum(item["quantity"] for item in gains)
        total_loss_qty = sum(item["quantity"] for item in losses)
        gain_amount = self._money4(sum((Decimal(str(item["amount"])) for item in gains), Decimal(0)))
        loss_amount = self._money4(sum((Decimal(str(item["amount"])) for item in losses), Decimal(0)))
        adjustment_row = connection.execute(
            "SELECT * FROM count_adjustments WHERE sheet_id=? ORDER BY id DESC LIMIT 1", (sheet_id,)
        ).fetchone()
        adjustment = dict(adjustment_row) if adjustment_row else None
        if adjustment:
            try:
                adjustment["lines"] = json.loads(adjustment.get("lines") or "[]")
            except (TypeError, ValueError):
                adjustment["lines"] = []
        return {
            "sheet_id": sheet_id, "ref_no": sheet["ref_no"], "scope": sheet["scope"], "status": sheet["status"],
            "batch": sheet["batch"], "gains": gains, "losses": losses, "uncounted": uncounted,
            "totals": {
                "gain_qty": total_gain_qty, "loss_qty": total_loss_qty, "net_qty": total_gain_qty - total_loss_qty,
                "gain_amount": gain_amount, "loss_amount": loss_amount, "net_amount": self._money4(Decimal(str(gain_amount)) - Decimal(str(loss_amount))),
                "difference_lines": len(gains) + len(losses),
            },
            "adjustment": adjustment,
        }

    def count_variance(self, sheet_id: int) -> dict[str, Any]:
        with self.connect() as connection:
            return self._count_variance_conn(connection, sheet_id)

    def list_count_adjustments(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            items = []
            for row in connection.execute("SELECT * FROM count_adjustments ORDER BY id DESC").fetchall():
                item = dict(row)
                try:
                    item["lines"] = json.loads(item.get("lines") or "[]")
                except (TypeError, ValueError):
                    item["lines"] = []
                items.append(item)
            return items

    def get_count_adjustment(self, adjustment_id: int) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM count_adjustments WHERE id=?", (adjustment_id,)).fetchone()
            if not row:
                raise NotFoundError("盘点调整单不存在")
            item = dict(row)
            try:
                item["lines"] = json.loads(item.get("lines") or "[]")
            except (TypeError, ValueError):
                item["lines"] = []
            return item

    def generate_count_adjustment(self, sheet_id: int, payload: dict[str, Any] | None = None, operator: str = "local-user") -> dict[str, Any]:
        """盘盈盘亏差异清单一键生成调整单。

        草稿盘点单会先按录入的实盘数过账，再登记调整单；已过账但未生成调整单的会补登记。
        调整单与盘点单一一对应（幂等）：重复调用返回已有调整单。
        回滚边界：通过「冲销调整单」生成反向流水恢复库存（审计保留）；若冲销后又发生新的出入库，
        不做时间点回滚，需要时请用备份恢复。
        """
        payload = payload or {}
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            sheet = connection.execute("SELECT * FROM count_sheets WHERE id=?", (sheet_id,)).fetchone()
            if not sheet:
                raise NotFoundError("盘点单不存在")
            if sheet["status"] == "needs_recount":
                raise ConflictError("该盘点单快照已失效，需重新盘点，不能生成调整单")
            if sheet["status"] == "reversed":
                raise AppError("已冲销的盘点单不能生成调整单")
            existing = connection.execute("SELECT * FROM count_adjustments WHERE sheet_id=? ORDER BY id DESC LIMIT 1", (sheet_id,)).fetchone()
            if existing and sheet["status"] == "posted":
                return self._count_variance_conn(connection, sheet_id)
            if sheet["status"] == "draft":
                self._post_count_sheet_conn(connection, sheet_id, payload, operator)
            variance = self._count_variance_conn(connection, sheet_id)
            totals = variance["totals"]
            if totals["difference_lines"] == 0:
                raise AppError("盘点结果与账面一致，没有盘盈盘亏，无需生成调整单")
            version = self._next_version(connection)
            lines = [{**item, "type": "gain"} for item in variance["gains"]] + [{**item, "type": "loss"} for item in variance["losses"]]
            ref_no = f"ADJ-{sheet['ref_no']}"
            try:
                connection.execute(
                    """INSERT INTO count_adjustments(ref_no, sheet_id, status, total_gain_qty, total_loss_qty, gain_amount, loss_amount, lines, operator, note, created_at)
                       VALUES(?, ?, 'posted', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (ref_no, sheet_id, totals["gain_qty"], totals["loss_qty"], totals["gain_amount"], totals["loss_amount"],
                     json.dumps(lines, ensure_ascii=False), operator, as_text(payload.get("note"), "备注"), utc_now()),
                )
            except sqlite3.IntegrityError as exc:
                raise AppError("该盘点单的调整单号已存在") from exc
            self._audit(connection, "adjustment", "count_adjustment", sheet_id, {
                "ref_no": ref_no, "sheet_ref": sheet["ref_no"], "gain_qty": totals["gain_qty"], "loss_qty": totals["loss_qty"],
                "gain_amount": totals["gain_amount"], "loss_amount": totals["loss_amount"],
            }, operator, version)
            return self._count_variance_conn(connection, sheet_id)

    def reverse_count_adjustment(self, adjustment_id: int, operator: str = "local-user") -> dict[str, Any]:
        """冲销调整单：生成反向流水，库存回到盘点前水平，审计保留。"""
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM count_adjustments WHERE id=?", (adjustment_id,)).fetchone()
            if not row:
                raise NotFoundError("盘点调整单不存在")
            if row["status"] != "posted":
                raise AppError("只有已过账的调整单可以冲销")
            sheet_id = row["sheet_id"]
        self.reverse_count_sheet(sheet_id, operator)
        return self.get_count_adjustment(adjustment_id)

    def scan(self, code: str) -> dict[str, Any]:
        code = as_text(code, "扫码编码", True)
        with self.connect() as connection:
            if code.upper().startswith("LOC:"):
                location = self._get_location(connection, code[4:])
                return {"type": "location", "location": dict(location), "items": self._stock_distribution_conn(connection, location_id=location["id"])}
            part = connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (code,)).fetchone()
            if not part:
                raise NotFoundError("未找到零部件或库位编码")
            self._sync_part_stock_conn(connection, part["id"])
            return {"type": "part", "part": dict(self._get_part_row(connection, part["id"])), "items": self._stock_distribution_conn(connection, part_id=part["id"])}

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
                    result = self.delete_part(as_int(operation.get("part_id"), "part_id", 1), operator, operation.get("version"), require_empty=True)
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
                left = Decimal(str(local_value).strip() if isinstance(local_value, str) else str(local_value))
                right = Decimal(str(external_value).strip() if isinstance(external_value, str) else str(external_value))
                return left.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == right.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except (InvalidOperation, ValueError):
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

    PARTS_CSV_HEADERS = ["编码", "名称", "规格", "仓库", "批次", "库存", "安全库存", "最低库存", "单位", "单价", "平均成本", "供应商", "库位", "备注", "累计入库", "累计出库", "累计损耗", "更新时间", "版本"]

    @staticmethod
    def _csv_safe_cell(value: Any) -> Any:
        # CSV 引号只负责分隔字段。表格软件还可能跳过空白、控制字符和 BOM 识别公式。
        if isinstance(value, str) and re.match(r"[\s\x00-\x1f\ufeff\u200b]*[=+\-@＝＋－＠\t\r\n]", value):
            return "'" + value
        return value

    def export_overdue_loans_csv(self, as_of: str | None = None, days: int = 1) -> str:
        report = self.overdue_loans(as_of, days)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["基准日", "借用人", "借出单号", "零部件编码", "零部件名称", "借出数量", "已还数量",
                         "未还数量", "单位", "借出日", "预计归还日", "逾期天数", "状态", "借出库位", "未还明细"])
        for loan in report["items"]:
            # 一单一行，避免跨批次借出重复累计单据数量。
            details = "；".join(" · ".join(filter(None, [
                item["location_code"], f"批次 {item['batch']}" if item["batch"] else "",
                f"序列号 {item['serial_no']}" if item["serial_no"] else "",
                f"效期 {item['expiry_date']}" if item["expiry_date"] else "", f"未还 {item['remaining']}",
            ])) for item in loan["items"])
            writer.writerow(map(self._csv_safe_cell, [
                report["as_of"], loan["borrower"], loan["ref_no"], loan["code"], loan["name"],
                loan["quantity"], loan["returned_quantity"], loan["remaining"], loan["unit"],
                loan["loan_date"], loan["due_date"], loan["days_overdue"],
                "部分归还" if loan["status"] == "partial" else "未归还",
                loan["location_code"], details or "旧单无明细",
            ]))
        return output.getvalue()

    def export_expiry_alerts_csv(self, as_of: str | None = None, days: int = 90) -> str:
        report = self.expiry_alerts(as_of, days)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["基准日", "预警天数", "零部件编码", "零部件名称", "规格", "库位编码", "库位名称",
                         "批次", "序列号", "效期", "数量", "单位", "剩余天数", "分级", "是否预警"])
        for item in report["items"]:
            writer.writerow(map(self._csv_safe_cell, [
                report["as_of"], report["days"], item["code"], item["name"], item["spec"],
                item["location_code"], item["location_name"], item["batch"], item["serial_no"],
                item["expiry_date"], item["quantity"], item["unit"], item["days_remaining"],
                item["bucket"], "是" if item["alert"] else "否",
            ]))
        return output.getvalue()

    def export_parts_csv(self) -> str:
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        with self.connect() as connection:
            attr_fields = self._attr_fields_conn(connection)
            writer.writerow(self.PARTS_CSV_HEADERS + [f"属性:{_attr_field_label(field)}" for field in attr_fields])
            for row in connection.execute("SELECT * FROM parts WHERE active=1 ORDER BY id ASC"):
                custom = self._part_custom_dict(row)
                attr_values = []
                for field in attr_fields:
                    value = custom.get(field["key"], "")
                    if isinstance(value, bool):
                        value = "是" if value else "否"
                    attr_values.append(value)
                writer.writerow([
                    row["code"], row["name"], row["spec"], row["warehouse"], row["batch"],
                    row["stock"], row["safe_stock"], row["min_stock"], row["unit"], row["unit_price"], row["avg_cost"], row["supplier"],
                    row["location"], row["note"], row["inbound"], row["outbound"], row["loss"], row["updated_at"], row["version"],
                ] + attr_values)
        return output.getvalue()

    def export_movements_csv(self) -> str:
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["时间", "类型", "零部件编码", "零部件名称", "数量", "原因", "备注", "操作人"])
        labels = {"inbound": "入库", "outbound": "出库", "loss": "损耗", "transfer": "调拨", "loan": "借出", "return": "归还", "adjustment": "盘点调整", "reversal": "冲销"}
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

    CSV_FIELD_LIMIT = 131072
    CSV_MAX_ROWS = 5000

    @staticmethod
    def _csv_aliases() -> dict[str, str]:
        aliases = {
            "code": ["code", "编码", "零部件编码", "料号"],
            "name": ["name", "名称", "零部件名称"],
            "spec": ["spec", "规格", "型号"],
            "warehouse": ["warehouse", "仓库"],
            "batch": ["batch", "批次"],
            "serial_no": ["serial_no", "serial_number", "序列号"],
            "status": ["status", "stock_status", "库存状态", "状态"],
            "expiry_date": ["expiry_date", "expiry", "expiration_date", "效期", "到期日", "到期日期", "有效期", "有效期至"],
            "stock": ["stock", "库存", "数量", "件数"],
            "safe_stock": ["safe_stock", "安全库存"],
            "min_stock": ["min_stock", "最低库存", "最小库存"],
            "unit": ["unit", "单位"],
            "unit_price": ["unit_price", "单价"],
            "avg_cost": ["avg_cost", "平均成本"],
            "supplier": ["supplier", "供应商"],
            "location": ["location", "库位"],
            "note": ["note", "备注"],
            "version": ["version", "版本"],
        }
        return {name.lower(): target for target, names in aliases.items() for name in names}

    @classmethod
    def _map_csv_header(cls, header: list[str], attr_fields: list[dict[str, Any]] | None, template_version: str = "") -> dict[int, str]:
        """把表头列映射到规范字段：同义列/属性列重复即拒绝；未定义属性列列出名称与模板版本。"""
        alias_lookup = cls._csv_aliases()
        attr_lookup: dict[str, str] = {}
        for field in attr_fields or []:
            key = str(field.get("key") or "").strip()
            if not key:
                continue
            attr_lookup[key.lower()] = key
            label = _attr_field_label(field).strip()
            if label:
                attr_lookup.setdefault(label.lower(), key)
        mapping: dict[int, str] = {}
        seen: dict[str, tuple[int, str]] = {}
        unknown_attrs: list[str] = []
        for index, raw in enumerate(header):
            shown = (raw or "").strip()
            normalized = shown.lower()
            target = alias_lookup.get(normalized)
            if target is None:
                for prefix in ("属性:", "属性：", "attr:", "attr："):
                    if normalized.startswith(prefix):
                        column = shown[len(prefix):].strip()
                        attr_key = attr_lookup.get(column.lower()) if column else None
                        if attr_key is not None:
                            target = f"custom:{attr_key}"
                        else:
                            unknown_attrs.append(f"第 {index + 1} 列「{shown}」")
                        break
            if target is None:
                continue
            if target in seen:
                first_index, first_shown = seen[target]
                raise AppError(
                    f"CSV 表头字段冲突：第 {first_index + 1} 列「{first_shown}」与第 {index + 1} 列「{shown}」"
                    f"都对应字段 {target}，请只保留其中一列"
                )
            seen[target] = (index, shown)
            mapping[index] = target
        if unknown_attrs:
            raise AppError(
                "CSV 属性列未在属性模板中定义：" + "、".join(unknown_attrs)
                + f"（属性模板版本：{template_version or '未配置'}）；请先在属性模板中定义或删除这些列"
            )
        if "code" not in mapping.values():
            raise AppError("CSV 表头必须包含 编码(code)")
        return mapping

    @staticmethod
    def _csv_error_text(exc: csv.Error, line: int) -> str:
        detail = str(exc)
        if "field larger than field limit" in detail:
            return f"CSV 解析失败：第 {line} 行起存在超过 {WarehouseStore.CSV_FIELD_LIMIT} 字符的超长字段，请拆分或修正引号后重试"
        if "unexpected end of data" in detail or "newline inside string" in detail:
            return f"CSV 解析失败：第 {line} 行起存在未闭合的引号，无法确定行边界，已整段拒绝"
        return f"CSV 解析失败（第 {line} 行附近）：{detail}"

    @classmethod
    def _parse_csv_rows(cls, text: str, attr_fields: list[dict[str, Any]] | None = None, template_version: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """严格解析 CSV，返回 (数据行, 行级错误)。

        每行带 _line/_line_end（物理行起止，1 起算）；空行跳过但行号照常累计，带引号换行合法保留。
        未闭合引号、超长字段、表头/属性列冲突在写入前整段拒绝；错列等行级错误只拒绝该行并继续其余行。
        """
        cleaned = (text or "").lstrip("\ufeff")
        reader = csv.reader(io.StringIO(cleaned, newline=""), strict=True)
        try:
            header = next(reader)
        except StopIteration:
            raise AppError("CSV 内容为空或缺少表头") from None
        except csv.Error as exc:
            raise AppError(cls._csv_error_text(exc, 1)) from None
        if not header or not any((name or "").strip() for name in header):
            raise AppError("CSV 内容为空或缺少表头")
        mapping = cls._map_csv_header(header, attr_fields, template_version)
        width = len(header)
        last_line = reader.line_num
        rows: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        while True:
            start_line = last_line + 1
            try:
                record = next(reader)
            except StopIteration:
                break
            except csv.Error as exc:
                # 无法确定后续行边界：整段拒绝（此时尚未写入任何数据）
                raise AppError(cls._csv_error_text(exc, start_line)) from None
            end_line = reader.line_num
            last_line = end_line
            if not any((cell or "").strip() for cell in record):
                continue
            if len(record) != width:
                if len(record) > width:
                    extra = "、".join(f"「{str(cell).strip()[:30]}」" for cell in record[width:width + 3])
                    message = f"第 {start_line} 行错列：表头 {width} 列，该行有 {len(record)} 列，多出 {len(record) - width} 列（{extra}）"
                else:
                    missing = "、".join(f"「{(header[i] or '').strip()}」" for i in range(len(record), width))
                    message = f"第 {start_line} 行错列：表头 {width} 列，该行仅 {len(record)} 列（缺少 {missing}）"
                errors.append({"line": start_line, "line_end": end_line, "message": message})
                continue
            row: dict[str, Any] = {mapping[i]: (record[i] or "").strip() for i in mapping}
            row["_line"] = start_line
            row["_line_end"] = end_line
            rows.append(row)
        if len(rows) + len(errors) > cls.CSV_MAX_ROWS:
            raise AppError(f"单次最多导入 {cls.CSV_MAX_ROWS} 行")
        return rows, errors

    def import_parts_csv(self, text: str, operator: str = "local-user", apply_stock: bool = False) -> dict[str, Any]:
        """按行导入 CSV：每行一个 SAVEPOINT，整行全部成功才提交，失败整行回滚。

        apply_stock=False（仅资料模式）：只更新资料，不动任何库存；新编码的期初库存为 0。
        apply_stock=True（期初/盘点调整模式）：新编码按 CSV 库存建立期初库存，已存在编码按 CSV 库存做盘点调整。
        同一文件内同一编码重复行：内容完全一致去重；内容不一致列出双方行号并全部拒绝。
        若 CSV 带「版本」列，会按导出时的版本做乐观锁校验，防止旧表覆盖新变更。
        """
        created = updated = adjusted = initial = duplicates = 0
        errors: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        meta_fields = ("name", "spec", "warehouse", "batch", "safe_stock", "min_stock", "unit", "unit_price", "avg_cost", "supplier", "location", "note", "version")
        with self._write_lock, self.connect() as connection:
            attr_fields = self._attr_fields_conn(connection)
            tpl_row = connection.execute("SELECT updated_at FROM attr_template WHERE id=1").fetchone()
            template_version = (tpl_row["updated_at"] if tpl_row else "") or ""
            rows, errors = self._parse_csv_rows(text, attr_fields, template_version)
            total = len(rows) + len(errors)

            # 文件内同编码重复：完全一致可去重，不一致列出双方行号并整组拒绝（不写入）
            by_code: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                code = row.get("code", "")
                if code:
                    by_code.setdefault(code, []).append(row)
            blocked: set[int] = set()
            for code, group in by_code.items():
                if len(group) < 2:
                    continue
                signatures = {
                    tuple(sorted((key, value) for key, value in item.items() if not key.startswith("_")))
                    for item in group
                }
                if len(signatures) == 1:
                    for duplicate_row in group[1:]:
                        blocked.add(id(duplicate_row))
                        duplicates += 1
                    continue
                lines = "、".join(str(item["_line"]) for item in group)
                for item in group:
                    blocked.add(id(item))
                    errors.append({"line": item["_line"], "line_end": item["_line_end"], "code": code,
                                   "message": f"同一文件内编码 {code} 出现在第 {lines} 行且内容不一致，请先合并为一行再导入"})
            rows = [row for row in rows if id(row) not in blocked]
            errors.sort(key=lambda item: item.get("line", 0))

            connection.execute("BEGIN IMMEDIATE")
            try:
                if apply_stock:
                    self._refresh_expired_conn(connection)
                for row in rows:
                    index = row["_line"]
                    end_line = row["_line_end"]
                    code = row.get("code", "")
                    if not code:
                        errors.append({"line": index, "line_end": end_line, "message": "编码为空"})
                        continue
                    connection.execute("SAVEPOINT row_import")
                    try:
                        stock_value = None
                        if row.get("stock", "") != "":
                            stock_value = as_strict_int(row["stock"], "库存", 0)
                        dimensions = [key for key in ("status", "expiry_date", "serial_no") if row.get(key)]
                        if dimensions:
                            stock_status(row.get("status"))
                            self._as_date(row.get("expiry_date"), "效期")
                        custom_columns_present = any(isinstance(key, str) and key.startswith("custom:") for key in row)
                        custom_values = {key[7:]: value for key, value in row.items() if isinstance(key, str) and key.startswith("custom:") and value != ""}
                        current_row = connection.execute("SELECT * FROM parts WHERE code=? AND active=1", (code,)).fetchone()
                        if dimensions and apply_stock and current_row is not None:
                            raise AppError("已有零件不能按库存总数调整状态、效期或序列号，请使用明细入库或盘点")
                        if dimensions and apply_stock and not stock_value:
                            raise AppError("指定状态、效期或序列号时须提供正数期初库存")
                        if current_row is None:
                            payload = {key: value for key, value in row.items() if isinstance(key, str) and not key.startswith("_") and value != "" and key not in ("version", "stock") and not key.startswith("custom:")}
                            if custom_columns_present:
                                payload["custom_fields"] = custom_values
                            # 仅资料模式不动库存：新编码期初一律为 0；只有显式 apply_stock=True 才按期初建立库存
                            payload["stock"] = (stock_value or 0) if apply_stock else 0
                            self._create_part_conn(connection, payload, operator)
                            created += 1
                            if apply_stock and (stock_value or 0) > 0:
                                initial += 1
                        else:
                            metadata = {key: row[key] for key in meta_fields if key in row and row[key] != ""}
                            if custom_columns_present:
                                metadata["custom_fields"] = custom_values
                            changed = self._update_part_conn(connection, current_row["id"], metadata, operator)
                            if apply_stock and stock_value is not None and stock_value != changed["stock"]:
                                self._adjust_stock_conn(
                                    connection,
                                    current_row["id"],
                                    {"stock": stock_value, "reason": "CSV 导入", "version": changed["version"]},
                                    operator,
                                )
                                adjusted += 1
                            updated += 1
                        if dimensions and not apply_stock:
                            warnings.append({"line": index, "line_end": end_line, "code": code,
                                             "message": "仅资料模式未导入库存状态、效期或序列号"})
                        connection.execute("RELEASE SAVEPOINT row_import")
                    except CapacityError:
                        raise
                    except AppError as exc:
                        connection.execute("ROLLBACK TO SAVEPOINT row_import")
                        connection.execute("RELEASE SAVEPOINT row_import")
                        errors.append({"line": index, "line_end": end_line, "code": code, "message": str(exc)})
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            errors.sort(key=lambda item: item.get("line", 0))
        return {"created": created, "updated": updated, "adjusted": adjusted, "initial": initial, "duplicates": duplicates,
                "errors": errors, "warnings": warnings, "total": total, "apply_stock": bool(apply_stock)}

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
            configure_queries(probe)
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

    @staticmethod
    def _amount_units(value):
        return int((Decimal(str(value)) * 10000).to_integral_value(rounding=ROUND_HALF_UP))

    @classmethod
    def _allocate_money(cls, values):
        """按稳定明细顺序分配累计舍入尾差，所有上层只累加整数金额。"""
        cumulative, assigned, result = Decimal(0), 0, []
        for value in values:
            if value is None:
                result.append(None)
                continue
            cumulative += value
            rounded = cls._amount_units(cumulative)
            result.append(rounded - assigned)
            assigned = rounded
        return result

    @staticmethod
    def _analysis_filters_conn(connection, location_id="", part_id=""):
        values = []
        for field, table, value, label in (("location_id", "locations", location_id, "库位"), ("part_id", "parts", part_id, "零部件")):
            value = as_int(value, field, 1) if value != "" else None
            if value is not None and not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (value,)).fetchone():
                raise NotFoundError(label + "不存在")
            values.append(value)
        return values

    def _aging_origins_conn(self, connection, wanted):
        origins = {}
        if not wanted:
            return origins
        pairs = sorted(wanted)
        for offset in range(0, len(pairs), 200):
            pair_chunk = pairs[offset:offset + 200]
            chunk = sorted({key[0] for key in pair_chunk})
            marks = ','.join('?' * len(chunk))
            pair_filter = ' OR '.join('(m.part_id=? AND COALESCE(i.batch,m.batch)=?)' for _ in pair_chunk)
            pair_params = [value for pair in pair_chunk for value in pair]
            rows = connection.execute(f"""SELECT m.part_id,m.batch,m.created_at,i.id AS detail_id,i.batch AS detail_batch,i.direction
                FROM movements m LEFT JOIN movement_items i ON i.movement_id=m.id
                WHERE m.part_id IN ({marks}) AND m.kind='inbound' AND ({pair_filter}) ORDER BY m.id,i.id""", chunk + pair_params)
            for row in rows:
                batch = row['detail_batch'] if row['detail_id'] is not None else row['batch']
                key = (row['part_id'], batch)
                if key not in wanted or (row['detail_id'] is not None and row['direction'] != 'in'):
                    continue
                # 空批次只有具备实际入库明细时才可归属，避免猜测旧汇总流水。
                if not batch and row['detail_id'] is None:
                    continue
                stamp = business_date(row['created_at'])
                if stamp is not None:
                    origins[key] = min(origins.get(key, stamp), stamp)
            for row in connection.execute(f"""SELECT created_at,payload FROM audit_logs
                WHERE entity_type='part' AND action='create' AND entity_id IN ({marks})""", chunk):
                stamp = business_date(row['created_at'])
                if stamp is None:
                    continue
                for item in json.loads(row['payload']).get('items', []):
                    key = (item['part_id'], item['batch'])
                    if key in wanted:
                        origins[key] = min(origins.get(key, stamp), stamp)
        return origins

    def inventory_provision(self, location_id="", part_id="", as_of=None, model="age_schedule"):
        with self._read_snapshot() as connection:
            return self._provision_conn(connection, location_id, part_id, as_of, model)

    def _provision_conn(self, connection, location_id, part_id, as_of, model):
        if model not in {"age_schedule", "nrv"}:
            raise AppError("model 必须是 age_schedule 或 nrv")
        # 所有模型先全局分配，再筛选，比例计提与净值计提各自守恒。
        today = self._today()
        location_id, part_id = self._analysis_filters_conn(connection, location_id, part_id)
        prices = dict(connection.execute("SELECT id,unit_price FROM parts"))
        report = self._aging_conn(connection, '90,180,365', as_of=today if as_of is None else as_of)
        details = sorted(report['details'], key=lambda i: (i['part_id'],i['location_id'],i['batch'],i['stock_item_id'],i['layer_index']))
        raw = []
        for item in details:
            age = item['age_days']
            rate = 0 if age is None or age <= 90 else 10 if age <= 180 else 30 if age <= 365 else 50
            item['provision_rate'] = rate / 100
            item['provision_basis'] = 'missing_cost' if item['missing_cost'] else 'unknown_age' if age is None else 'age_schedule'
            raw.append(Decimal(item['amount_units']) / 10000 * Decimal(rate) / 100 if item['amount_units'] is not None else None)
        for item, units in zip(details, self._allocate_money(raw)):
            item['provision_units'] = units
            item['provision_amount'] = units / 10000 if units is not None else None
            item['net_realizable'] = (item['amount_units'] - units) / 10000 if units is not None else None
            item['age_schedule_amount'] = item['provision_amount']
            item['age_schedule_units'] = units
            price = prices.get(item['part_id'])
            valid_price = price is not None and math.isfinite(price) and price > 0
            item['reference_price'] = price if valid_price else None
            item['price_basis'] = 'current_parts_unit_price' if valid_price else 'missing_reference_price'
            item['reference_price_as_of'] = today
            item['nrv_reason'] = 'missing_cost' if item['missing_cost'] else 'missing_reference_price' if not valid_price else 'reference_price_without_selling_costs'
            item['as_of'] = report['as_of']
        net_raw = [Decimal(str(i['reference_price'])) * i['quantity'] if i['reference_price'] is not None else None for i in details]
        loss_raw = [max(Decimal(0), (Decimal(str(i['unit_cost'])) - Decimal(str(i['reference_price']))) * i['quantity'])
                    if i['reference_price'] is not None and not i['missing_cost'] else None for i in details]
        for item, net, loss in zip(details, self._allocate_money(net_raw), self._allocate_money(loss_raw)):
            item['nrv_amount_units'], item['nrv_impairment_units'] = net, loss
            item['nrv_amount'] = net / 10000 if net is not None else None
            item['nrv_impairment_amount'] = loss / 10000 if loss is not None else None
            if model == 'nrv':
                item['provision_units'] = loss
                item['provision_amount'] = item['nrv_impairment_amount']
                item['net_realizable'] = item['nrv_amount']
                item['provision_basis'] = item['nrv_reason']
        details = [i for i in details if (location_id is None or i['location_id'] == location_id)
                   and (part_id is None or i['part_id'] == part_id)]
        def total(entries):
            book = sum(i['amount_units'] or 0 for i in entries)
            provision = sum(i['provision_units'] or 0 for i in entries)
            return {'quantity': sum(i['quantity'] for i in entries), 'book_amount': book / 10000,
                'as_of': report['as_of'], 'model': model, 'estimate_only': model == 'age_schedule',
                'age_schedule_amount': sum(i['age_schedule_units'] or 0 for i in entries) / 10000,
                'nrv_amount': sum(i['nrv_amount_units'] or 0 for i in entries) / 10000,
                'nrv_amount_units': sum(i['nrv_amount_units'] or 0 for i in entries),
                'nrv_impairment_amount': sum(i['nrv_impairment_units'] or 0 for i in entries) / 10000,
                'nrv_impairment_units': sum(i['nrv_impairment_units'] or 0 for i in entries),
                'unpriced_quantity': sum(i['quantity'] for i in entries if i['reference_price'] is None),
                'unvalued_quantity': sum(i['quantity'] for i in entries if i['nrv_impairment_units'] is None),
                'nrv_reasons': sorted({i['nrv_reason'] for i in entries}),
                'book_amount_units': book, 'provision_amount': provision / 10000, 'provision_amount_units': provision,
                'net_realizable': (sum(i['nrv_amount_units'] or 0 for i in entries) if model == 'nrv' else book - provision) / 10000,
                'weighted_provision_rate': (float(Decimal(provision) / book) if model == 'nrv' else float(sum((Decimal(i['amount_units'] or 0) * Decimal(str(i['provision_rate'])) for i in entries), Decimal(0)) / book)) if book else None,
                'unknown_age_quantity': sum(i['quantity'] for i in entries if i['age_days'] is None),
                'unknown_age_amount': sum(i['amount_units'] or 0 for i in entries if i['age_days'] is None) / 10000,
                'missing_cost_quantity': sum(i['quantity'] for i in entries if i['missing_cost'])}
        groups = {}
        for item in details:
            groups.setdefault(item['part_id'], []).append(item)
        items = [{**{k: entries[0][k] for k in ('part_id','code','name','unit')}, **total(entries)} for entries in groups.values()]
        items.sort(key=lambda i: (-i['provision_amount_units'],i['part_id']))
        return {'as_of': report['as_of'], 'model': model, 'estimate_only': model == 'age_schedule',
            'inventory_basis': 'current_snapshot', 'price_basis': 'current_parts_unit_price', 'items': items, 'details': details, 'totals': total(details),
            'rates': [{'min_days': 0, 'max_days': 90, 'rate': 0}, {'min_days': 91, 'max_days': 180, 'rate': .1}, {'min_days': 181, 'max_days': 365, 'rate': .3}, {'min_days': 366, 'max_days': None, 'rate': .5}],
            'formula': 'age_schedule 为库龄比例管理估算：0/10/30/50%，未知库龄按0计提；旧净估值字段仅是比例估算余额。nrv 独立使用当前零件参考售价，未扣销售费用，非历史价格快照；减值=max(0,单位成本-参考价)×数量。as_of只决定库龄日期，库存和售价仍是当前快照。缺价、缺成本明细为null，汇总为已知部分并单列原因和数量。金额单位为万分之一元，全局分配尾差后筛选。'}

    @staticmethod
    def _suggestion_decimal(value, field, maximum=None, two_places=False):
        # 必须先校验原文。Decimal 接受下划线，且算术运算会受上下文精度影响。
        raw = str(value)
        if two_places:
            if not re.fullmatch(r"[+-]?(?:[0-9]{1,17}(?:\.[0-9]{1,2})?|\.[0-9]{1,2})", raw):
                raise AppError(field + " 必须是普通十进制数，最多两位小数")
        elif not re.fullmatch(r"[+-]?(?:[0-9]{1,17}(?:\.[0-9]{1,17})?|\.[0-9]{1,17})(?:[eE][+-]?[0-9]{1,3})?", raw):
            raise AppError(field + " 必须是有限十进制数，最多17位有效数字")
        result = Decimal(raw)
        if result < 0 or (maximum is not None and result > maximum):
            raise AppError(field + " 超出允许范围")
        if len(result.as_tuple().digits) > 17 or not -324 <= result.adjusted() <= 308:
            raise AppError(field + " 有效位数或指数超出范围")
        # JSON 数值回读必须得到计算使用的同一个十进制值，包括极小的非零值。
        echo = float(result)
        if not math.isfinite(echo) or (result and not echo) or Decimal(str(echo)) != result:
            raise AppError(field + " 无法作为有限数值精确回显")
        return result if result else Decimal(0)

    @staticmethod
    def _ceil_fraction(value):
        return -(-value.numerator // value.denominator)

    @staticmethod
    def _ceil_root(value):
        root = math.isqrt(value.numerator // value.denominator)
        return root + (root * root * value.denominator < value.numerator)

    @classmethod
    def _demand_metrics(cls, buckets, days, lead, z):
        total = sum(buckets.values())
        average = Fraction(total, days)
        # 总体标准差，缺失日期隐式补零；用整数二阶矩避免大数相减丢失精度。
        variance = Fraction(days * sum(q * q for q in buckets.values()) - total * total, days * days)
        safety = cls._ceil_root(Fraction(z) ** 2 * variance * lead)
        return {'outbound_qty': total, 'avg_daily': float(average), 'sigma': math.sqrt(variance),
                'safety_stock': safety, 'rop': cls._ceil_fraction(average * lead) + safety}

    @staticmethod
    def _outbound_days_conn(connection, parts, start, today, *, clamp_future):
        global_days, local_days, warnings = defaultdict(Counter), defaultdict(Counter), []
        # 正常盘点差异和冲销有独立 kind。兼容旧单据中仍关联普通出库的失效明细。
        # 一次读取汇总及库位切片；全局需求仅按流水ID计一次，避免多切片重复。
        rows = connection.execute(f"""SELECT m.id,m.part_id,m.quantity,m.created_at,m.location_id,
            i.id AS item_id,i.location_id AS item_location,i.quantity AS item_quantity
            FROM (
                SELECT id,part_id,quantity,created_at,location_id FROM movements
                WHERE kind='outbound' AND date(created_at,'+8 hours')>=?
                UNION ALL
                SELECT id,part_id,quantity,created_at,location_id FROM movements
                WHERE kind='outbound' AND date(created_at,'+8 hours') IS NULL
            ) m
            LEFT JOIN movement_items i ON i.movement_id=m.id AND i.direction='out'
            WHERE {VALID_MOVEMENT_SQL}
            ORDER BY m.id,i.id""", (start.isoformat(),))
        for movement_id, group in groupby(rows, key=lambda r: r['id']):
            slices = list(group)
            first = slices[0]
            if first['part_id'] not in parts:
                continue
            day = business_date(first['created_at'])
            if day is None:
                warnings.append({'kind': 'unknown_date', 'movement_id': movement_id})
                continue
            if day > today:
                warnings.append({'kind': 'future_date', 'movement_id': movement_id})
                if not clamp_future:
                    continue
                day = today
            if day < start:
                continue
            global_days[first['part_id']][day] += int(first['quantity'])
            if first['item_id'] is None:
                if first['location_id'] is None:
                    warnings.append({'kind': 'missing_location', 'movement_id': movement_id})
                else:
                    local_days[(first['part_id'], first['location_id'])][day] += int(first['quantity'])
            else:
                if sum(int(r['item_quantity']) for r in slices) != first['quantity']:
                    warnings.append({'kind': 'location_quantity_mismatch', 'movement_id': movement_id})
                for item in slices:
                    if item['item_location'] is None:
                        warnings.append({'kind': 'missing_location', 'movement_id': movement_id})
                    else:
                        local_days[(first['part_id'], item['item_location'])][day] += int(item['item_quantity'])
        return global_days, local_days, warnings

    def _demand_snapshot_conn(self, connection, days):
        today = date.fromisoformat(self._today())
        start = today - timedelta(days=days - 1)
        parts = {p['id']: p for p in self._exact_parts_conn(connection, connection.execute(
            'SELECT * FROM parts WHERE active=1 ORDER BY id'), today.isoformat())}
        global_days, local_days, warnings = self._outbound_days_conn(connection, parts, start, today, clamp_future=True)
        stocks = Counter()
        for row in connection.execute(f"SELECT part_id,location_id,quantity FROM stock_items WHERE {AVAILABLE_STOCK_SQL}", (today.isoformat(),)):
            stocks[(row['part_id'], row['location_id'])] += int(row['quantity'])
        locations = {r['id']: dict(r) for r in connection.execute('SELECT id,code,name,capacity FROM locations WHERE active=1 ORDER BY id')}
        for part in parts.values():
            if part['stock_exception']:
                warnings.append({'kind': part['stock_exception'], 'part_id': part['id']})
        return parts, global_days, local_days, stocks, locations, warnings, start.isoformat(), today.isoformat()

    def replenishment_advice(self, days=30, lead_time_days=7, coverage_days=14, service_z=1.65, order_cost=100, holding_rate=.2):
        days = self._analysis_limit(days, 'days', 365)
        lead = self._analysis_limit(lead_time_days, 'lead_time_days', 180)
        coverage = as_int(coverage_days, 'coverage_days', 0)
        if coverage > 180:
            raise AppError('coverage_days 不能超过180')
        z = self._suggestion_decimal(service_z, 'service_z', 4, True)
        order = self._suggestion_decimal(order_cost, 'order_cost')
        holding = self._suggestion_decimal(holding_rate, 'holding_rate', 1)
        params = {'days': days, 'lead_time_days': lead, 'coverage_days': coverage, 'service_z': float(z),
                  'order_cost': float(order), 'holding_rate': float(holding)}
        with self.connect() as connection:
            connection.execute('BEGIN')
            parts, daily, _, _, _, warnings, start, today = self._demand_snapshot_conn(connection, days)
            rows = []
            for part_id, buckets in daily.items():
                p = parts[part_id]
                metrics = self._demand_metrics(buckets, days, lead, z)
                cost = p['avg_cost']
                reason = 'missing_unit_cost' if cost is None or not math.isfinite(cost) or cost <= 0 else 'zero_holding_rate' if not holding else None
                annual = Fraction(metrics['outbound_qty'] * 365, days)
                eoq = None if reason else self._ceil_root(2 * annual * Fraction(order) / (Fraction(str(cost)) * Fraction(holding)))
                stock, rop = p['stock'], metrics['rop']
                rows.append({**{k: p[k] for k in ('code','name','unit','supplier','stock_exception')}, 'part_id': part_id,
                    **metrics, 'stock': stock, 'unit_cost': cost, 'annual_demand': float(annual), 'eoq': eoq, 'eoq_reason': reason,
                    'coverage_qty': self._cover_quantity(metrics['outbound_qty'], days, coverage),
                    'suggested_qty': max(0, rop + (eoq or 0) - stock),
                    'suggestion_basis': 'rop_only' if eoq is None else 'rop_plus_eoq',
                    'status': 'stockout_risk' if stock <= 0 else 'below_rop' if stock < rop else 'ok'})
            rows.sort(key=lambda r: ({'stockout_risk': 0, 'below_rop': 1, 'ok': 2}[r['status']], -r['suggested_qty'], r['code'], r['part_id']))
            return {'as_of': today, 'start_date': start, 'rows': rows, 'items': rows, 'warnings': warnings,
                'summary': {'part_count': len(rows), 'stockout_risk_count': sum(r['status']=='stockout_risk' for r in rows),
                            'below_rop_count': sum(r['status']=='below_rop' for r in rows), 'parameters': params},
                'formula': '缺失日补0，总体标准差；安全库存=ceil(z×sigma×sqrt(提前期))，ROP=ceil(日均×提前期+安全库存)。EOQ使用当前移动加权成本；缺成本或持有率为0时退化为ROP。建议量=max(0,ROP+EOQ-可用结余)。覆盖量单列供计划参考，不叠加到此公式。未来已记账日期归今日并告警。'}

    def transfer_suggestions(self, days=30, lead_time_days=7, service_z=1.65, max_suggestions=50):
        days = self._analysis_limit(days, 'days', 365)
        lead = self._analysis_limit(lead_time_days, 'lead_time_days', 180)
        maximum = self._analysis_limit(max_suggestions, 'max_suggestions', 200)
        z = self._suggestion_decimal(service_z, 'service_z', 4, True)
        with self.connect() as connection:
            connection.execute('BEGIN')
            parts, _, daily, stocks, locations, warnings, start, today = self._demand_snapshot_conn(connection, days)
            # 目标容量按实物扣减，包含隔离、已过期及停用零件。未执行的调出不释放容量。
            remaining = {loc: row['capacity'] for loc, row in locations.items() if row['capacity'] is not None}
            if remaining:
                for loc, occupied in connection.execute("""SELECT location_id,SUM(quantity) FROM stock_items
                        WHERE quantity>0 GROUP BY location_id"""):
                    if loc in remaining:
                        remaining[loc] = max(0, remaining[loc] - int(occupied))
            balances = defaultdict(list)
            for part_id, location_id in sorted(set(stocks) | set(daily)):
                if part_id not in parts or location_id not in locations:
                    continue
                metrics = self._demand_metrics(daily.get((part_id, location_id), {}), days, lead, z)
                stock = stocks[(part_id, location_id)]
                buffer = self._cover_quantity(metrics['outbound_qty'], days, 14)
                balances[part_id].append({'location_id': location_id, 'stock': stock, 'rop': metrics['rop'],
                    'coverage_buffer': buffer, 'surplus': max(0, stock-metrics['rop']-buffer), 'deficit': max(0, metrics['rop']-stock)})
            items = []
            for part_id, entries in balances.items():
                donors = sorted((r.copy() for r in entries if r['surplus']), key=lambda r: (-r['surplus'], r['location_id']))
                targets = sorted((r.copy() for r in entries if r['deficit']), key=lambda r: (-r['deficit'], r['location_id']))
                donor_index = 0
                for target in targets:
                    loc = target['location_id']
                    while target['deficit'] and donor_index < len(donors):
                        donor = donors[donor_index]
                        qty = min(donor['surplus'], target['deficit'], remaining.get(loc, target['deficit']))
                        if not qty:
                            break
                        if loc in remaining:
                            remaining[loc] -= qty
                        p = parts[part_id]
                        items.append({'part_id': part_id, 'product': p['code'], 'code': p['code'], 'name': p['name'], 'unit': p['unit'],
                            'from_location_id': donor['location_id'], 'from_location': locations[donor['location_id']]['code'],
                            'to_location_id': target['location_id'], 'to_location': locations[target['location_id']]['code'],
                            'from_stock': donor['stock'], 'to_stock': target['stock'], 'from_rop': donor['rop'], 'to_rop': target['rop'],
                            'coverage_buffer': donor['coverage_buffer'], 'qty': qty, 'urgency': 'high' if target['stock'] <= 0 else 'normal',
                            'stock_exception': p['stock_exception']})
                        donor['surplus'] -= qty
                        target['deficit'] -= qty
                        if not donor['surplus']:
                            donor_index += 1
                    if target['deficit'] and remaining.get(loc) == 0:
                        warnings.append({'kind': 'insufficient_capacity', 'part_id': part_id,
                                         'location_id': loc, 'location': locations[loc]['code'],
                                         'unmet_qty': target['deficit']})
            items.sort(key=lambda r: (r['urgency'] != 'high', -r['qty'], r['code'], r['part_id'], r['from_location_id'], r['to_location_id']))
            total = len(items)
            return {'as_of': today, 'start_date': start, 'items': items[:maximum], 'rows': items[:maximum],
                'total': total, 'truncated': total > maximum, 'warnings': warnings,
                'parameters': {'days': days, 'lead_time_days': lead, 'service_z': float(z), 'max_suggestions': maximum, 'coverage_days': 14},
                'formula': '需求按出库库位分日补0，与补货共用ROP；盈余=max(0,可用结余-ROP-14天日均需求覆盖缓冲)，缺口=max(0,ROP-结余)。按零件ID升序，同零件盈余/缺口分别按数量降序、库位ID升序配对。目标库位全部状态实物共占容量，各零件共享剩余空间。仅供核对，未生成调拨单，执行前需复核容量、批次和效期。'}

    def export_suggestions_csv(self, kind, **parameters):
        report = self.replenishment_advice(**parameters) if kind == 'replenishment' else self.transfer_suggestions(**parameters)
        columns = ('part_id','code','name','unit','supplier','stock_exception','outbound_qty','avg_daily','sigma','safety_stock','rop','stock','unit_cost','annual_demand','eoq','eoq_reason','coverage_qty','suggested_qty','suggestion_basis','status') if kind == 'replenishment' else (
            'part_id','product','code','name','unit','from_location_id','from_location','to_location_id','to_location','from_stock','to_stock','from_rop','to_rop','coverage_buffer','qty','urgency','stock_exception')
        return self._analysis_csv(report['rows'], [(key, key) for key in columns])

    @staticmethod
    def _planning_params(kind, options):
        defaults = PLANNING_DEFAULTS[kind]
        if options.keys() - defaults.keys():
            raise AppError("分析参数不合法，存在未知参数")
        return {**defaults, **options}

    @contextmanager
    def _planning_snapshot(self, params):
        with self._read_snapshot() as connection:
            if params.get("location_id") is not None:
                loc = as_int(params["location_id"], "location_id", 1)
                self._resolve_location_conn(connection, loc, "location_id", by="id")
                params["location_id"] = loc
            yield connection

    def _planning_demand_conn(self, connection, params, *, with_stock):
        """在同一只读快照内固定业务日、活动零件范围、可用结余和有效出库日桶。"""
        today = date.fromisoformat(self._today())
        start = today - timedelta(days=params["days"] - 1)
        location = params.get("location_id")
        records = connection.execute("""SELECT id,code,name,unit,supplier,avg_cost,unit_price
                                        FROM parts WHERE active=1 ORDER BY code,id""")
        if with_stock:
            records = self._exact_parts_conn(connection, records, today.isoformat(), location)
        parts = {p["id"]: p for p in records}
        daily, local, warnings = self._outbound_days_conn(connection, parts, start, today, clamp_future=False)
        if location is not None:
            daily = {pid: buckets for (pid, loc), buckets in local.items() if loc == location}
        if with_stock:
            warnings.extend({"kind": p["stock_exception"], "part_id": p["id"]}
                            for p in parts.values() if p["stock_exception"])
        summary = {"as_of": today.isoformat(), "window_start": start.isoformat(), "window_end": today.isoformat(),
                   "params": params, "warnings": warnings}
        return summary, parts, daily

    @staticmethod
    def _forecast_number(value):
        if value is None:
            return None
        rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        # 大数保留两位十进制文本，避免传输时二次舍入。
        if abs(rounded) > MAX_SAFE_INTEGER or Decimal(str(float(rounded))) != rounded:
            return str(rounded)
        return float(rounded) if rounded else 0.0

    @staticmethod
    def _ses_backtest(series, alpha, horizon=None):
        """两种报表共用未舍入的递推。未指定预测期时只求末日水平。"""
        level = Decimal(series[0])
        absolute = squared = signed = relative = Decimal(0)
        positive = 0
        for actual in series[1:]:
            error = actual - level
            level += alpha * error
            if horizon is None:
                continue
            absolute += abs(error)
            squared += error * error
            signed += error
            if actual:
                relative += abs(error) / actual
                positive += 1
        if horizon is None:
            return {"level": level}
        steps = len(series) - 1
        return {"level": level, "forecast_daily": level, "forecast_total": level * horizon,
                "mae": absolute / steps, "rmse": (squared / steps).sqrt(),
                "mape_pct": relative * 100 / positive if positive else None, "bias": signed / steps}

    def _ses_inputs(self, params, *, with_stock):
        days = params["days"] = self._analysis_limit(params["days"], "days", 365, 14)
        params["min_history"] = self._analysis_limit(params["min_history"], "min_history", 60, 2)
        alpha = self._suggestion_decimal(params["alpha"], "alpha", Decimal("0.95"), True)
        if alpha < Decimal("0.05"):
            raise AppError("alpha 不能小于 0.05")
        params["alpha"] = float(alpha)
        with self._planning_snapshot(params) as connection:
            summary, parts, daily = self._planning_demand_conn(connection, params, with_stock=with_stock)
        start = date.fromisoformat(summary["window_start"])
        calendar = [start + timedelta(days=i) for i in range(days)]
        return summary, parts, daily, calendar, alpha

    def demand_forecast(self, **options):
        params = self._planning_params("demand-forecast", options)
        horizon = params["horizon"] = self._analysis_limit(params["horizon"], "horizon", 90)
        summary, parts, daily, calendar, alpha = self._ses_inputs(params, with_stock=False)
        days, minimum = params["days"], params["min_history"]
        rows, excluded = [], []
        count = 0
        with localcontext() as ctx:
            # 每步最多增加两位小数。保留未舍入的水平值，预测总量只在最后取整。
            ctx.prec = 40 + 2 * days
            total_forecast = Decimal(0)
            for pid, part in parts.items():
                buckets = daily.get(pid)
                total = sum(buckets.values()) if buckets else 0
                if not total:
                    excluded.append({"product_id": pid, "code": part["code"], "reason": "NO_OUTBOUND"})
                    continue
                row = {"product_id": pid, "code": part["code"], "name": part["name"], "unit": part["unit"],
                       "history_days": days, "nonzero_days": len(buckets), "total_outbound": total,
                       "avg_daily": self._forecast_number(Decimal(total) / days),
                       "last_outbound_date": max(buckets).isoformat()}
                if len(buckets) < minimum or days < 2:
                    row.update(level=None, forecast_daily=None, forecast_total=None, mae=None, rmse=None,
                               mape_pct=None, bias=None, status="insufficient_history", reason="INSUFFICIENT_HISTORY")
                else:
                    metrics = self._ses_backtest([buckets[d] for d in calendar], alpha, horizon)
                    row.update({key: self._forecast_number(value) for key, value in metrics.items()})
                    row.update(status="ok", reason=None)
                    total_forecast += Decimal(str(row["forecast_total"]))
                    count += 1
                rows.append(row)
            rows.sort(key=lambda r: (r["forecast_total"] is None, -Decimal(str(r["forecast_total"] or 0)),
                                     r["code"], r["product_id"]))
            summary.update(product_count=len(rows), ok_count=count, insufficient_count=len(rows) - count,
                           excluded_count=len(excluded), total_forecast_units=self._forecast_number(total_forecast))
        return {"summary": summary, "rows": rows, "excluded": excluded}

    @classmethod
    def _risk_units(cls, level, stock, params):
        # 先把日预测四舍五入到百分之一件。所有向上取整和覆盖天数均使用整数除法。
        hundredths = int((level * 100).to_integral_value(rounding=ROUND_HALF_UP))
        forecast = cls._forecast_number(level)
        lead, safety = params["lead_days"], params["safety_days"]
        reorder = cls._cover_quantity(hundredths, 100, lead + safety)
        target = cls._cover_quantity(hundredths, 100, lead + params["review_days"] + safety)
        covered = stock * 100 // hundredths if hundredths else None
        if stock <= 0:
            status = "out_of_stock"
        elif covered is not None and covered <= lead:
            status = "critical"
        elif stock < reorder:
            status = "warning"
        else:
            status = "ok"
        return {"level": forecast, "forecast_daily": forecast,
                "safety_stock_units": cls._cover_quantity(hundredths, 100, safety),
                "reorder_point_units": reorder, "target_units": target,
                "suggested_order_units": max(0, target - stock), "days_covered": covered,
                "status": status, "reason": None}

    def stockout_risk(self, **options):
        params = self._planning_params("stockout-risk", options)
        for field, minimum, maximum in (("lead_days", 1, 180), ("review_days", 1, 90), ("safety_days", 0, 60)):
            params[field] = self._analysis_limit(params[field], field, maximum, minimum)
        summary, parts, daily, calendar, alpha = self._ses_inputs(params, with_stock=True)
        rows, excluded = [], []
        counts = dict.fromkeys(RISK_STATUSES, 0)
        with localcontext() as ctx:
            ctx.prec = 40 + 2 * params["days"]
            for pid, part in parts.items():
                buckets = daily.get(pid)
                if not buckets or not sum(buckets.values()):
                    excluded.append({"product_id": pid, "code": part["code"], "reason": "NO_OUTBOUND"})
                    continue
                row = {"product_id": pid, "code": part["code"], "name": part["name"],
                       "unit": part["unit"], "stock": part["stock"]}
                if len(buckets) < params["min_history"] or len(calendar) < 2:
                    row.update(level=None, forecast_daily=None, safety_stock_units=None, reorder_point_units=None,
                               target_units=None, suggested_order_units=0, days_covered=None,
                               status="insufficient_history", reason="INSUFFICIENT_HISTORY")
                else:
                    level = self._ses_backtest([buckets[d] for d in calendar], alpha)["level"]
                    row.update(self._risk_units(level, part["stock"], params))
                counts[row["status"]] += 1
                rows.append(row)
        rows.sort(key=lambda r: (RISK_STATUSES.index(r["status"]), -r["suggested_order_units"],
                                 r["code"], r["product_id"]))
        summary.update(product_count=len(rows), status_counts=counts,
                       total_suggested_units=sum(r["suggested_order_units"] for r in rows),
                       total_safety_units=sum(r["safety_stock_units"] or 0 for r in rows),
                       total_reorder_point_units=sum(r["reorder_point_units"] or 0 for r in rows))
        return {"summary": summary, "rows": rows, "excluded": excluded}

    @staticmethod
    def _share_pct(value, total):
        # 以万分之一为单位做整数四舍五入，避免大整数除法在半分界点丢失精度。
        if not total:
            return 0.0
        units, remainder = divmod(value * 10000, total)
        return (units + (2 * remainder >= total)) / 100

    def supplier_scorecard(self, **options):
        params = self._planning_params("supplier-scorecard", options)
        params["days"] = self._analysis_limit(params["days"], "days", 365, 14)
        params["min_sku"] = self._analysis_limit(params["min_sku"], "min_sku", 1000)
        if params["top_n"] is not None:
            params["top_n"] = self._analysis_limit(params["top_n"], "top_n", 200)
        with self._planning_snapshot(params) as connection:
            summary, parts, daily = self._planning_demand_conn(connection, params, with_stock=True)
            # 出库窗口不限制收货历史，最近入库不能晚于本次快照。
            last_inbound = dict(connection.execute(f"""
                SELECT m.part_id, MAX(business_day(m.created_at)) FROM movements m
                WHERE m.kind='inbound' AND {VALID_MOVEMENT_SQL} AND business_day(m.created_at)<=?
                GROUP BY m.part_id""", (summary["as_of"],)))

        groups = {}
        with localcontext() as ctx:
            # 数量可超过 64 位，保留整项乘积后再按既有估值规则舍入到分。
            ctx.prec = 64
            for pid, part in parts.items():
                supplier = (part["supplier"] or "").strip() or "未设置"
                row = groups.setdefault(supplier, {
                    "supplier": supplier, "sku_count": 0, "stock_sku_count": 0, "stock_qty": 0,
                    "stock_value_cents": 0, "missing_cost_sku_count": 0, "outbound_qty": 0,
                    "outbound_sku_count": 0, "no_outbound_sku_count": 0, "stockout_sku_count": 0,
                    "last_inbound_date": None})
                stock = part["stock"]
                outbound = sum(daily[pid].values()) if pid in daily else 0
                cost = self._part_cost(part)
                row["sku_count"] += 1
                row["stock_sku_count"] += stock > 0
                row["stock_qty"] += stock
                if not math.isfinite(cost) or cost <= 0:
                    row["missing_cost_sku_count"] += 1
                else:
                    row["stock_value_cents"] += self._amount_cents(part, stock)
                row["outbound_qty"] += outbound
                row["outbound_sku_count"] += outbound > 0
                row["no_outbound_sku_count"] += stock > 0 and outbound == 0
                row["stockout_sku_count"] += stock <= 0
                if pid in last_inbound and last_inbound[pid] > (row["last_inbound_date"] or ""):
                    row["last_inbound_date"] = last_inbound[pid]

        # 总计和占比始终相对于全部在用零件，展示条件不改变分母。
        total_value = sum(r["stock_value_cents"] for r in groups.values())
        rows = [r for r in groups.values() if r["sku_count"] >= params["min_sku"]]
        rows.sort(key=lambda r: (-r["stock_value_cents"], -r["sku_count"], r["supplier"]))
        visible = rows[:params["top_n"]]
        for row in visible:
            row["sku_share_pct"] = self._share_pct(row["sku_count"], len(parts))
            row["value_share_pct"] = self._share_pct(row["stock_value_cents"], total_value)
        summary.update(supplier_count=len(rows), total_sku_count=len(parts),
                       total_stock_qty=sum(r["stock_qty"] for r in groups.values()),
                       total_stock_value_cents=total_value,
                       total_outbound_qty=sum(r["outbound_qty"] for r in groups.values()),
                       truncated=len(visible) < len(rows))
        return {"summary": summary, "rows": visible}

    @staticmethod
    def _last_counts_conn(connection, params, as_of):
        first = date.fromordinal(max(1, as_of.toordinal() - params["lookback_days"] + 1))
        sql = """SELECT l.part_id, MAX(business_day(s.posted_at)) AS last_day
                 FROM count_sheets s JOIN count_lines l ON l.sheet_id=s.id
                 WHERE s.status='posted' AND COALESCE(s.reversed_at,'')='' AND s.posted_at<>''
                 AND business_day(s.posted_at) BETWEEN ? AND ?"""
        args = [first.isoformat(), as_of.isoformat()]
        if params["location_id"] is not None:
            sql += " AND l.location_id=?"
            args.append(params["location_id"])
        return {row[0]: date.fromisoformat(row[1])
                for row in connection.execute(sql + " GROUP BY l.part_id", args)}

    @staticmethod
    def _cycle_row(item, last, as_of, params):
        category = item["category"]
        interval = params[category.lower() + "_days"]
        try:
            due = last + timedelta(days=interval) if last else as_of
        except OverflowError as exc:
            raise AppError("as_of 和盘点间隔推算的到期日超出日历范围") from exc
        remaining = (due - as_of).days
        overdue = max(0, -remaining)
        if not last:
            status = "never_counted"
        elif overdue:
            status = "overdue"
        elif remaining == 0:
            status = "due_today"
        elif remaining <= 7:
            status = "due_soon"
        else:
            status = "scheduled"
        weight = {"A": 3, "B": 2, "C": 1}[category]
        return {"product_id": item["id"], "code": item["code"], "name": item["name"], "abc_class": category,
                "stock": item["quantity"], "amount_cents": item["amount_cents"], "interval_days": interval,
                "last_count_date": last.isoformat() if last else None, "next_due_date": due.isoformat(),
                "overdue_days": overdue, "status": status, "in_window": remaining < params["horizon_days"],
                "priority_score": weight * (1 + min(overdue, 365))}

    def cycle_count_plan(self, **options):
        params = self._planning_params("cycle-count-plan", options)
        for field, minimum, maximum in (("a_days", 1, 90), ("b_days", 1, 180), ("c_days", 1, 365),
                                        ("lookback_days", 30, 730), ("horizon_days", 7, 180)):
            params[field] = self._analysis_limit(params[field], field, maximum, minimum)
        if not params["a_days"] <= params["b_days"] <= params["c_days"]:
            raise AppError("盘点间隔必须满足 a_days ≤ b_days ≤ c_days")
        include = str(params["include_never_counted"]).lower()
        if include not in ("true", "false", "0", "1"):
            raise AppError("include_never_counted 必须是 true、false、0 或 1")
        params["include_never_counted"] = include in ("true", "1")
        with self._planning_snapshot(params) as connection:
            params["as_of"] = self._report_date(params["as_of"])
            as_of = date.fromisoformat(params["as_of"])
            last_counts = self._last_counts_conn(connection, params, as_of)
            parts = self._exact_parts_conn(connection, connection.execute(
                "SELECT id,code,name,avg_cost,unit_price FROM parts WHERE active=1 ORDER BY id"),
                params["as_of"], params["location_id"])
        if params["location_id"] is not None:
            parts = [p for p in parts if p["physical_quantity"] or p["id"] in last_counts]
        # 先按完整库存范围分级，隐藏未盘点行不会改变其他零件的盘点周期。
        abc = self._abc_analysis(parts)
        classes = {k: {"count": 0, "amount_cents": 0} for k in "ABC"}
        statuses = dict.fromkeys(("overdue", "due_today", "due_soon", "scheduled", "never_counted"), 0)
        overdue = dict.fromkeys("ABC", 0)
        schedule = {}
        rows, warnings = [], []
        for item in abc["items"]:
            last = last_counts.get(item["id"])
            if not last and not params["include_never_counted"]:
                continue
            if item["stock_exception"]:
                warnings.append({"kind": item["stock_exception"], "part_id": item["id"]})
            row = self._cycle_row(item, last, as_of, params)
            rows.append(row)
            category = row["abc_class"]
            classes[category]["count"] += 1
            classes[category]["amount_cents"] += row["amount_cents"]
            statuses[row["status"]] += 1
            if row["overdue_days"]:
                overdue[category] += 1
            if row["in_window"]:
                due = row["next_due_date"]
                shift = schedule.setdefault(due, {"date": due, "count": 0, "class_counts": dict.fromkeys("ABC", 0)})
                shift["count"] += 1
                shift["class_counts"][category] += 1
        rows.sort(key=lambda r: (-r["priority_score"], -r["overdue_days"], r["code"], r["product_id"]))
        summary = {"as_of": params["as_of"], "params": params, "total_products": len(rows),
                   "class_counts": classes, "status_counts": statuses,
                   "in_window_count": sum(day["count"] for day in schedule.values()),
                   "overdue_count": statuses["overdue"], "never_counted_count": statuses["never_counted"],
                   "by_class_overdue": overdue, "warnings": warnings}
        return {"summary": summary, "rows": rows, "schedule": [schedule[key] for key in sorted(schedule)]}

    def planning_report(self, kind):
        return {"demand-forecast": self.demand_forecast, "cycle-count-plan": self.cycle_count_plan,
                "stockout-risk": self.stockout_risk, "supplier-scorecard": self.supplier_scorecard}[kind]

    def export_planning_csv(self, kind, **parameters):
        report = self.planning_report(kind)
        # 只有计算得到的预测指标可能以带符号的十进制文本返回。
        metrics = {"level", "forecast_daily", "forecast_total", "avg_daily", "mae", "rmse", "mape_pct", "bias"}
        return self._analysis_csv(report(**parameters)["rows"], [(key, key) for key in PLANNING_COLUMNS[kind]],
                                  numeric_text=metrics)

    def count_variance_report(self, from_date="", to_date="", location_id="", part_id=""):
        start, end = self._as_date(from_date, 'from'), self._as_date(to_date, 'to')
        if start and end and start > end:
            raise AppError('from 不能晚于 to')
        with self.connect() as connection:
            connection.execute('BEGIN')
            location_id, part_id = self._analysis_filters_conn(connection, location_id, part_id)
            sql = '''SELECT c.*,s.ref_no,s.snapshot_at,s.status AS sheet_status,p.code,p.name,p.unit,l.code AS location_code
                FROM count_sheets s JOIN count_lines c ON c.sheet_id=s.id JOIN parts p ON p.id=c.part_id
                JOIN locations l ON l.id=c.location_id WHERE 1=1'''
            params = []
            for clause, value in (("date(s.snapshot_at,'+8 hours')>=?",start), ("date(s.snapshot_at,'+8 hours')<=?",end), ('c.location_id=?',location_id), ('c.part_id=?',part_id)):
                if value not in (None,''):
                    sql += ' AND ' + clause
                    params.append(value)
            details, uncounted = [], 0
            for row in connection.execute(sql + ' ORDER BY c.sheet_id,c.id', params):
                if row['counted_quantity'] is None:
                    uncounted += 1
                    continue
                difference = row['counted_quantity'] - row['book_quantity']
                missing = row['unit_cost'] is None or row['amount'] is None
                units = self._amount_units(abs(row['amount'])) if not missing else None
                if not difference:
                    units = 0
                details.append({**{k: row[k] for k in ('sheet_id','ref_no','sheet_status','part_id','code','name','unit','location_id','location_code','batch','serial_no','expiry_date','status','book_quantity','counted_quantity','unit_cost')},
                    'line_id': row['id'], 'count_date': business_day_sql(row['snapshot_at']), 'difference': difference,
                    'difference_rate': difference / row['book_quantity'] if row['book_quantity'] else None,
                    'classification': 'gain' if difference > 0 else 'loss' if difference < 0 else 'equal',
                    'amount': units / 10000 if units is not None else None, 'amount_units': units,
                    'net_amount': (units if difference >= 0 else -units) / 10000 if units is not None else None,
                    'missing_cost': missing, 'cost_basis': 'posted_snapshot' if not missing else 'unknown'})
            def summarize(entries):
                gain = sum(i['amount_units'] or 0 for i in entries if i['difference'] > 0)
                loss = sum(i['amount_units'] or 0 for i in entries if i['difference'] < 0)
                return {'line_count': len(entries), 'gain_quantity': sum(i['difference'] for i in entries if i['difference'] > 0),
                    'loss_quantity': sum(-i['difference'] for i in entries if i['difference'] < 0),
                    'gain_amount': gain / 10000, 'loss_amount': loss / 10000, 'net_amount': (gain-loss) / 10000,
                    'net_amount_units': gain-loss, 'equal_lines': sum(i['difference'] == 0 for i in entries),
                    'accuracy': sum(i['difference'] == 0 for i in entries) / len(entries) if entries else None,
                    'missing_cost_quantity': sum(abs(i['difference']) for i in entries if i['missing_cost'])}
            groups = {}
            for item in details:
                groups.setdefault(item['part_id'], []).append(item)
            by_part = [{**{k: entries[0][k] for k in ('part_id','code','name','unit')}, **summarize(entries)} for entries in groups.values()]
            by_part.sort(key=lambda i: (-abs(i['net_amount_units']),i['part_id']))
            return {'from': start, 'to': end, 'items': details, 'by_part': by_part, 'totals': summarize(details), 'uncounted_lines': uncounted,
                'formula': '理论数量沿用盘点创建时完整库存维度book_quantity快照，不以当前库存重算；业务日期为快照时间的东八区日期，起止含当日。所有单据状态保留并标明，未录入实盘的行单列且不进入准确率。差异=实盘-理论；理论0差异率null；准确率=零差异明细/已盘明细。金额只取盘点已保存成本与过账金额，不用当前均价追溯估值，缺失金额null且缺口单列。'}

    def _analysis_csv(self, items, columns, *, numeric_text=()):
        def cell(key, value):
            if key in numeric_text and isinstance(value, str) and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
                return value
            return self._csv_safe_cell(value)

        output = io.StringIO()
        writer = csv.writer(output, lineterminator='\r\n')
        writer.writerow([label for _, label in columns])
        for item in items:
            writer.writerow(cell(key, item.get(key)) for key, _ in columns)
        return output.getvalue()

    def export_count_variance_csv(self, from_date="", to_date="", location_id="", part_id=""):
        return self._analysis_csv(self.count_variance_report(from_date,to_date,location_id,part_id)['items'], (
            ('sheet_id','盘点ID'),('line_id','明细ID'),('ref_no','单号'),('count_date','盘点日期'),('sheet_status','单据状态'),
            ('part_id','零件ID'),('code','编码'),('name','名称'),('unit','单位'),('location_id','库位ID'),('location_code','库位'),
            ('batch','批次'),('serial_no','序列号'),('expiry_date','效期'),('status','库存状态'),('book_quantity','理论数量'),
            ('counted_quantity','实盘数量'),('difference','差异数量'),('difference_rate','差异率'),('classification','分类'),
            ('unit_cost','单位成本'),('amount','差异金额'),('net_amount','净差异金额'),('missing_cost','成本缺失'),('cost_basis','成本依据'),('amount_units','差异金额万分之一元')))

    def export_inventory_provision_csv(self, location_id="", part_id="", as_of=None, model="age_schedule"):
        report = self.inventory_provision(location_id,part_id,as_of,model)
        columns = (
            ('part_id','零件ID'),('code','编码'),('name','名称'),('unit','单位'),('quantity','数量'),('book_amount','账面金额'),
            ('book_amount_units','账面金额万分之一元'),('weighted_provision_rate','加权计提比例'),('provision_amount','建议计提金额'),
            ('provision_amount_units','计提金额万分之一元'),('net_realizable','净可变现估值'),('unknown_age_quantity','未知库龄数量'),
            ('unknown_age_amount','未知库龄金额'),('missing_cost_quantity','缺成本数量'))
        # 无新参数的旧导出保持列契约；新面板总是携带明确日期和模型。
        if as_of is not None or model != 'age_schedule':
            columns += (('as_of','估值日期'),('model','模型'),('estimate_only','仅比例估算'),
                ('age_schedule_amount','库龄比例建议'),('nrv_amount','参考净值'),('nrv_amount_units','净值万分之一元'),
                ('nrv_impairment_amount','净值减值'),('nrv_impairment_units','净值减值万分之一元'),
                ('unpriced_quantity','缺参考价数量'),('unvalued_quantity','无法计算净值减值数量'),('nrv_reasons','原因'))
        return self._analysis_csv(report['items'], columns)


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
        body = json.dumps(json_safe_numbers(payload), ensure_ascii=False).encode("utf-8")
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
        lengths = self.headers.get_all("Content-Length", [])
        text = lengths[0] if lengths else "0"
        if len(lengths) > 1 or not re.fullmatch(r"[0-9]+", text):
            raise AppError("Content-Length 必须是非负十进制整数")
        significant = text.lstrip("0") or "0"
        if len(significant) > len(str(max_bytes)):
            raise AppError("请求体过大", 413)
        length = int(significant)
        if length > max_bytes:
            raise AppError("请求体过大", 413)
        media = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        # 旧客户端未声明媒体类型仍兼容；显式声明时只接受 JSON。
        if media and media != "application/json":
            raise AppError("请求媒体类型必须是 application/json", 415)
        try:
            value = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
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
        credential_header = self.headers.get("Author" + "ization") or ""
        if credential_header.lower().startswith("bea" + "rer "):
            return credential_header[7:].strip()
        return None

    def require_auth(self) -> None:
        if not self.auth.verify(self.token()):
            raise AuthError("需要管理员口令：请点击右上角“解锁管理”输入口令")

    def authenticated(self) -> bool:
        return self.auth.verify(self.token())

    def route(self) -> tuple[str, list[str], dict[str, list[str]]]:
        parsed = urlparse(self.path)
        keep_blanks = (parsed.path in OVERDUE_PATHS or parsed.path in EXPIRY_PATHS or parsed.path in UTILIZATION_PATHS
                       or parsed.path in STOCK_ANALYSIS_PATHS
                       or parsed.path.rstrip("/").endswith(("/fefo", "/trace")))
        query = parse_qs(parsed.query, keep_blank_values=keep_blanks)
        return parsed.path, [part for part in parsed.path.strip("/").split("/") if part], query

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
            if path in {"/labels", "/labels.html"}:
                self.send_text_file(BASE_DIR / "labels.html")
                return
            if path in {"/styles.css", "/app.js", "/labels.css", "/labels.js"}:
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
            analysis_routes = {
                "/api/analytics/replenishment": (self.store.replenishment_advice, {"days": 30, "lead_time_days": 7, "coverage_days": 14, "service_z": 1.65, "order_cost": 100, "holding_rate": .2}),
                "/api/export/replenishment.csv": (lambda **p: self.store.export_suggestions_csv('replenishment', **p), {"days": 30, "lead_time_days": 7, "coverage_days": 14, "service_z": 1.65, "order_cost": 100, "holding_rate": .2}),
                "/api/analytics/transfer-suggestions": (self.store.transfer_suggestions, {"days": 30, "lead_time_days": 7, "service_z": 1.65, "max_suggestions": 50}),
                "/api/export/transfer-suggestions.csv": (lambda **p: self.store.export_suggestions_csv('transfer-suggestions', **p), {"days": 30, "lead_time_days": 7, "service_z": 1.65, "max_suggestions": 50}),
                "/api/analytics/count-variance": (self.store.count_variance_report, {"from": "", "to": "", "location_id": "", "part_id": ""}),
                "/api/export/count-variance.csv": (self.store.export_count_variance_csv, {"from": "", "to": "", "location_id": "", "part_id": ""}),
                "/api/analytics/inventory-provision": (self.store.inventory_provision, {"location_id": "", "part_id": "", "as_of": None, "model": "age_schedule"}),
                "/api/export/inventory-provision.csv": (self.store.export_inventory_provision_csv, {"location_id": "", "part_id": "", "as_of": None, "model": "age_schedule"}),
                "/api/analytics/aging": (self.store.aging, {"buckets": "30,60,90", "location_id": "", "part_id": "", "group_by": "part", "as_of": None}),
                "/api/export/aging.csv": (self.store.export_aging_csv, {"buckets": "30,60,90", "location_id": "", "part_id": "", "group_by": "part"}),
                "/api/analytics/loans-outstanding": (self.store.loans_outstanding, {"overdue_days": 30, "limit": 100, "offset": 0}),
                "/api/export/loans-outstanding.csv": (self.store.export_loans_outstanding_csv, {"overdue_days": 30, "limit": 100, "offset": 0}),
                "/api/analytics/slow-moving": (self.store.slow_moving, {"days": 90, "cover_days": 30}),
                "/api/export/slow-moving.csv": (self.store.export_slow_moving_csv, {"days": 90, "cover_days": 30}),
                "/api/analytics/stock-flow": (self.store.stock_flow, {"months": 6}),
                "/api/export/stock-flow.csv": (self.store.export_stock_flow_csv, {"months": 6}),
            }
            if path in PLANNING_PATHS:
                kind = path.rsplit("/", 1)[1].removesuffix(".csv")
                report = self.store.planning_report(kind)
                if path.endswith(".csv"):
                    report = lambda **p: self.store.export_planning_csv(kind, **p)
                analysis_routes[path] = (report, PLANNING_DEFAULTS[kind])
            if path in analysis_routes:
                report, defaults = analysis_routes[path]
                csv_kind = path.rsplit('/', 1)[-1] if path in {'/api/analytics/replenishment', '/api/analytics/transfer-suggestions'} else None
                csv_requested = False
                if csv_kind and 'format' in query:
                    formats = query.pop('format')
                    if len(formats) != 1 or formats[0] not in {'json', 'csv'}:
                        raise AppError('format 必须是 json 或 csv')
                    csv_requested = formats[0] == 'csv'
                if set(query) - set(defaults):
                    raise AppError("分析参数不合法，存在未知参数")
                if any(len(values) != 1 for values in query.values()):
                    raise AppError("分析参数重复")
                values = {key: query.get(key, [default])[0] for key, default in defaults.items()}
                if "from" in values:
                    values["from_date"] = values.pop("from")
                    values["to_date"] = values.pop("to")
                result = self.store.export_suggestions_csv(csv_kind, **values) if csv_requested else report(**values)
                if path.endswith(".csv") or csv_requested:
                    filename = csv_kind + '.csv' if csv_requested else path.rsplit("/", 1)[1]
                    encoding = "utf-8" if path in PLANNING_PATHS else "utf-8-sig"
                    self.send_bytes(result.encode(encoding), "text/csv; charset=utf-8", extra_headers={
                        "Content-Disposition": f'attachment; filename="{filename}"'})
                else:
                    self.send_json(result)
                return
            if path in UTILIZATION_PATHS:
                if query:
                    raise AppError("库位利用率不接受查询参数")
                if path.endswith(".csv"):
                    self.send_bytes(self.store.export_location_utilization_csv().encode("utf-8-sig"),
                                    "text/csv; charset=utf-8", extra_headers={
                                        "Content-Disposition": 'attachment; filename="location-utilization.csv"'})
                else:
                    self.send_json(self.store.location_utilization())
                return
            if len(segments) == 4 and segments[:2] == ["api", "parts"] and segments[3] == "trace":
                if len(query) != 1 or next(iter(query), "") not in {"batch", "serial"} or len(next(iter(query.values()), [])) != 1:
                    raise AppError("批次 batch 与序列号 serial 必须且只能指定一次其中一项")
                key = next(iter(query))
                self.send_json(self.store.part_trace(as_int(segments[2], "part_id", 1), **{key: query[key][0]}))
                return
            if path == "/api/locations":
                self.send_json({"items": self.store.list_locations()})
                return
            if path == "/api/locations/tree":
                self.send_json(self.store.location_tree())
                return
            if path == "/api/attr-template":
                self.send_json(self.store.get_attr_template())
                return
            if path == "/api/label-presets":
                self.send_json({"presets": self.store.label_presets(), "default": "60x40"})
                return
            if path == "/api/barcode.svg":
                text = (query.get("text") or [""])[0].strip()
                height = as_int((query.get("height") or [44])[0], "height", 12)
                if not text:
                    raise AppError("缺少 text 参数")
                if len(text) > 60:
                    raise AppError("一维码内容过长（最多 60 个字符）")
                svg = code128_svg(text, height=min(height, 160))
                self.send_bytes(svg.encode("utf-8"), "image/svg+xml; charset=utf-8")
                return
            if path == "/api/loans":
                status = (query.get("status") or [""])[0]
                overdue_only = (query.get("overdue") or [""])[0].lower() in {"1", "true", "yes"}
                self.send_json({"items": self.store.list_loans(status, overdue_only)})
                return
            if path in OVERDUE_PATHS or path in EXPIRY_PATHS:
                if any(len(query.get(key, [])) > 1 for key in ("as_of", "days")):
                    raise AppError("as_of 和 days 各只能指定一次")
                expiry = path in EXPIRY_PATHS
                as_of = query.get("as_of", [None])[0]
                days = query.get("days", [90 if expiry else 1])[0]
                if path.endswith(".csv"):
                    export = self.store.export_expiry_alerts_csv if expiry else self.store.export_overdue_loans_csv
                    text = export(as_of, days)
                    filename = "expiry-alerts.csv" if expiry else "loans-overdue.csv"
                    self.send_bytes(text.encode("utf-8-sig"), "text/csv; charset=utf-8", extra_headers={
                        "Content-Disposition": f'attachment; filename="{filename}"',
                    })
                else:
                    report = self.store.expiry_alerts if expiry else self.store.overdue_loans
                    self.send_json(report(as_of, days))
                return
            if len(segments) == 4 and segments[:2] == ["api", "parts"] and segments[3] == "fefo":
                if len(query.get("quantity", [])) != 1:
                    raise AppError("quantity 必须指定一次")
                self.send_json(self.store.fefo(as_int(segments[2], "part_id", 1), query["quantity"][0]))
                return
            if len(segments) == 3 and segments[0:2] == ["api", "loans"]:
                self.send_json(self.store.get_loan(as_int(segments[2], "loan_id", 1)))
                return
            if path == "/api/replenishment":
                days = as_int((query.get("days") or [30])[0], "days", 1)
                cover = as_int((query.get("cover_days") or [30])[0], "cover_days", 1)
                self.send_json(self.store.replenishment(days, cover))
                return
            if path == "/api/analytics/abc":
                self.send_json(self.store.analytics_abc())
                return
            if path == "/api/analytics":
                self.send_json(self.store.analytics(as_int((query.get("days") or [30])[0], "days", 1)))
                return
            if path == "/api/adjustments":
                self.send_json({"items": self.store.list_count_adjustments()})
                return
            if len(segments) == 3 and segments[0:2] == ["api", "adjustments"]:
                self.send_json(self.store.get_count_adjustment(as_int(segments[2], "adjustment_id", 1)))
                return
            if path == "/api/stock":
                location = (query.get("location") or [""])[0]
                part_id = (query.get("part_id") or [""])[0]
                include_children = (query.get("include_children") or ["1"])[0].lower() not in {"0", "false", "no"}
                self.send_json({"items": self.store.stock_distribution(as_int(part_id, "part_id", 1) if part_id else None, location, include_children)})
                return
            if path == "/api/alerts":
                self.send_json(self.store.alerts())
                return
            if path == "/api/reports":
                self.send_json(self.store.reports(as_int((query.get("days") or [7])[0], "days", 1)))
                return
            if path == "/api/scan":
                self.send_json(self.store.scan((query.get("code") or [""])[0]))
                return
            if path == "/api/qr.svg":
                text = (query.get("text") or [""])[0].strip()
                if text.upper().startswith("LOC:"):
                    text = "LOC:" + text[4:]
                if not text:
                    raise AppError("缺少 text 参数")
                if len(text.encode("utf-8")) > 250:
                    raise AppError("内容过长，无法生成二维码")
                self.send_bytes(qr_svg(text).encode("utf-8"), "image/svg+xml; charset=utf-8")
                return
            if path == "/api/transfers":
                limit = as_int((query.get("limit") or [20])[0], "limit", 1)
                self.send_json({"items": self.store.recent_transfers(limit, (query.get("location") or [""])[0])})
                return
            if path == "/api/counts":
                self.send_json({"items": self.store.list_count_sheets()})
                return
            if len(segments) == 3 and segments[0:2] == ["api", "counts"]:
                self.send_json(self.store.get_count_sheet(as_int(segments[2], "count_id", 1)))
                return
            if len(segments) == 4 and segments[0:2] == ["api", "counts"] and segments[3] == "variance":
                self.send_json(self.store.count_variance(as_int(segments[2], "count_id", 1)))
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
            if path == "/api/locations":
                self.require_auth()
                self.send_json(self.store.create_location(payload), 201)
                return
            if path == "/api/transfers":
                self.require_auth()
                self.send_json(self.store.transfer(payload, operator), 201)
                return
            if path in {"/api/inbound/batch", "/api/receipts"}:
                self.require_auth()
                self.send_json(self.store.receive_batch(payload, operator), 201)
                return
            if path in {"/api/stock/release", "/api/stock/status"}:
                self.require_auth()
                self.send_json(self.store.release_quarantine(payload, operator))
                return
            if path == "/api/watch-list":
                self.require_auth()
                self.send_json(self.store.update_watch(as_int(payload.get("part_id"), "part_id", 1), True), 201)
                return
            if path == "/api/counts":
                self.require_auth()
                self.send_json(self.store.create_count_sheet(payload, operator), 201)
                return
            if len(segments) == 4 and segments[0:2] == ["api", "counts"] and segments[3] in {"post", "reverse", "adjust"}:
                self.require_auth()
                count_id = as_int(segments[2], "count_id", 1)
                if segments[3] == "post":
                    result = self.store.post_count_sheet(count_id, payload, operator)
                elif segments[3] == "reverse":
                    result = self.store.reverse_count_sheet(count_id, operator)
                else:
                    result = self.store.generate_count_adjustment(count_id, payload, operator)
                self.send_json(result)
                return
            if len(segments) == 4 and segments[0:2] == ["api", "adjustments"] and segments[3] == "reverse":
                self.require_auth()
                self.send_json(self.store.reverse_count_adjustment(as_int(segments[2], "adjustment_id", 1), operator))
                return
            if path == "/api/loans":
                self.require_auth()
                self.send_json(self.store.create_loan(payload, operator), 201)
                return
            if len(segments) == 4 and segments[0:2] == ["api", "loans"] and segments[3] == "return":
                self.require_auth()
                self.send_json(self.store.return_loan(as_int(segments[2], "loan_id", 1), payload, operator))
                return
            if path == "/api/labels/render":
                self.send_json(self.store.render_labels(payload))
                return
            if path == "/api/attr-template":
                self.require_auth()
                self.send_json(self.store.save_attr_template(payload, operator))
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
            if len(segments) == 3 and segments[0] == "api" and segments[1] == "locations":
                self.require_auth()
                self.send_json(self.store.update_location(as_int(segments[2], "location_id", 1), payload))
                return
            if path == "/api/attr-template":
                self.require_auth()
                self.send_json(self.store.save_attr_template(payload, self.operator(payload)))
                return
            self.send_json({"error": "接口不存在"}, 404)
        except Exception as exc:
            self.handle_error(exc)

    # -- DELETE ---------------------------------------------------------
    def do_DELETE(self) -> None:
        path, segments, query = self.route()
        try:
            if len(segments) == 3 and segments[0] == "api" and segments[1] == "parts":
                self.require_auth()
                expected_version = (query.get("version") or [None])[0]
                if expected_version in (None, ""):
                    if_match = (self.headers.get("If-Match") or "").strip().strip('"')
                    expected_version = if_match or None
                self.send_json(self.store.delete_part(
                    as_int(segments[2], "part_id", 1), self.operator(), expected_version,
                ))
                return
            if len(segments) == 4 and segments[0] == "api" and segments[1] == "external" and segments[2] == "sources":
                self.require_auth()
                self.send_json(self.store.delete_external_source(as_int(segments[3], "source_id", 1)))
                return
            if len(segments) == 3 and segments[0:2] == ["api", "watch-list"]:
                self.require_auth()
                self.send_json(self.store.update_watch(as_int(segments[2], "part_id", 1), False))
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
