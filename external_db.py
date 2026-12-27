"""外部数据库只读适配器、字段映射与记录规范化（v4）。

仅使用 Python 标准库：
- SQLite 文件：以只读模式（mode=ro + 查询白名单）打开，绝不修改源库；
- JSON：对象数组，或含 records / items / parts / data / rows / list 数组字段的对象；
- CSV：UTF-8（可带 BOM）文本，第一行为表头。

读取结果先按字段映射转换为本系统字段（code / name / stock ...），
规范化过程中发现的问题（缺少编码、数量非法、编码重复）会记入 errors 并跳过该行，
不会用错误数据覆盖本地库存。
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

class AppError(Exception):
    """可安全返回给客户端的业务错误（与 server.py 共用同一异常类型）。"""

    status = 400

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        if status is not None:
            self.status = status


SUPPORTED_KINDS = ("sqlite", "json", "csv")
MAX_LIMIT = 20000
DEFAULT_LIMIT = 5000
INT_FIELDS = ("stock", "safe_stock")
FLOAT_FIELDS = ("unit_price",)
REQUIRED_FIELDS = ("code", "name")

# (字段, 中文名, 是否必填, 类型)
EXTERNAL_FIELDS: list[tuple[str, str, bool, str]] = [
    ("code", "编码", True, "text"),
    ("name", "名称", True, "text"),
    ("spec", "规格", False, "text"),
    ("warehouse", "仓库", False, "text"),
    ("batch", "批次", False, "text"),
    ("stock", "库存", False, "int"),
    ("safe_stock", "安全库存", False, "int"),
    ("unit", "单位", False, "text"),
    ("unit_price", "单价", False, "float"),
    ("supplier", "供应商", False, "text"),
    ("location", "库位", False, "text"),
    ("note", "备注", False, "text"),
]
FIELD_LABELS: dict[str, str] = {field: label for field, label, _, _ in EXTERNAL_FIELDS}

# 自动映射别名（比较时会忽略大小写、空格、下划线、连字符）
FIELD_ALIASES: dict[str, list[str]] = {
    "code": ["code", "编码", "零部件编码", "物料编码", "料号", "零件号", "sku", "item_code", "part_code", "material_code", "物料号"],
    "name": ["name", "名称", "零部件名称", "物料名称", "品名", "零件名称", "item_name", "part_name", "material_name"],
    "spec": ["spec", "规格", "型号", "规格型号", "model", "specification"],
    "warehouse": ["warehouse", "仓库", "仓库名称", "库房", "store", "depot", "warehouse_name"],
    "batch": ["batch", "批次", "批次号", "lot", "lot_no"],
    "stock": ["stock", "库存", "数量", "件数", "库存数量", "库存件数", "qty", "quantity", "on_hand", "onhand", "amount", "inventory"],
    "safe_stock": ["safe_stock", "safestock", "安全库存", "最低库存", "min_stock", "minstock", "safety_stock"],
    "unit": ["unit", "单位", "计量单位", "uom"],
    "unit_price": ["unit_price", "unitprice", "单价", "价格", "price"],
    "supplier": ["supplier", "供应商", "厂商", "vendor", "provider"],
    "location": ["location", "库位", "货位", "储位", "position", "shelf", "bin"],
    "note": ["note", "备注", "说明", "remark", "memo", "comment"],
}


def _normalize_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    for char in (" ", "\t", "_", "-", "（", "）", "(", ")", "：", ":"):
        text = text.replace(char, "")
    return text


def auto_mapping(columns: list[str]) -> dict[str, str]:
    """根据列名猜测 目标字段 -> 来源列 的映射（未识别的字段不出现）。"""
    normalized_columns = [(column, _normalize_key(column)) for column in columns]
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for field, _label, _required, _kind in EXTERNAL_FIELDS:
        aliases = {_normalize_key(alias) for alias in FIELD_ALIASES.get(field, [field])}
        for column, normalized in normalized_columns:
            if column in used:
                continue
            if normalized in aliases:
                mapping[field] = column
                used.add(column)
                break
    return mapping


def clean_mapping(columns: list[str], mapping: Any, auto: bool = True) -> dict[str, str]:
    """校验并整理字段映射：只保留合法目标字段，且来源列必须存在于外部列中。"""
    result: dict[str, str] = auto_mapping(columns) if auto else {}
    if mapping is None:
        mapping = {}
    if not isinstance(mapping, dict):
        raise AppError("mapping 必须是对象：{目标字段: 外部列名}")
    valid_targets = {field for field, _, _, _ in EXTERNAL_FIELDS}
    column_set = set(columns)
    for target, source in mapping.items():
        if target not in valid_targets:
            continue
        source_text = str(source or "").strip()
        if not source_text:
            result.pop(target, None)  # 显式传空字符串表示取消该字段映射
        elif source_text in column_set:
            result[target] = source_text
    missing = [FIELD_LABELS[field] for field in REQUIRED_FIELDS if field not in result]
    if missing:
        raise AppError("字段映射缺少必填项：" + "、".join(missing) + "（请在字段映射里选择对应的外部列）")
    return result


# ---------------------------------------------------------------------------
# SQLite 只读适配器
# ---------------------------------------------------------------------------


def _sqlite_readonly_connect(db_path: str) -> sqlite3.Connection:
    path = Path(str(db_path or "").strip())
    if not str(path) or not path.is_file():
        raise AppError(f"找不到数据库文件：{db_path or '（未填写路径）'}")
    uri = "file:" + quote(path.resolve().as_posix(), safe="/:") + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise AppError("无法以只读方式打开数据库文件") from exc
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return connection


def _sqlite_tables(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    for row in rows:
        name = row[0]
        quoted = '"' + str(name).replace('"', '""') + '"'
        try:
            count = connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            columns = [dict(info)["name"] for info in connection.execute(f"PRAGMA table_info({quoted})").fetchall()]
        except sqlite3.Error:
            count = 0
            columns = []
        tables.append({"name": name, "columns": columns, "row_count": int(count)})
    return tables


def read_sqlite_schema(db_path: str) -> dict[str, Any]:
    connection = _sqlite_readonly_connect(db_path)
    try:
        tables = _sqlite_tables(connection)
        return {"kind": "sqlite", "path": str(Path(db_path)), "tables": tables, "readonly": True}
    except sqlite3.DatabaseError as exc:
        raise AppError("文件不是有效的 SQLite 数据库，或无法读取其结构") from exc
    finally:
        connection.close()


_ALLOWED_QUERY_PREFIXES = ("select", "with")
_FORBIDDEN_QUERY_WORDS = ("attach", "detach", "pragma", "insert", "update", "delete", "drop", "alter", "create", "replace", "vacuum", "reindex")


def _authorizer(action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def _validate_readonly_query(query: str) -> str:
    text = (query or "").strip()
    if not text:
        raise AppError("查询语句不能为空")
    lowered = text.lower()
    if not lowered.startswith(_ALLOWED_QUERY_PREFIXES):
        raise AppError("只允许 SELECT / WITH 开头的只读查询")
    if ";" in text.rstrip(";"):
        raise AppError("一次只能执行一条只读查询语句")
    import re

    for word in _FORBIDDEN_QUERY_WORDS:
        if re.search(rf"\b{word}\b", lowered):
            raise AppError(f"只读查询中不允许出现 {word.upper()} 关键字")
    return text.rstrip(";").strip()


def _row_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return value


def _read_sqlite_rows(db_path: str, table: str = "", query: str = "", limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    connection = _sqlite_readonly_connect(db_path)
    try:
        if query and str(query).strip():
            sql = _validate_readonly_query(str(query))
            connection.set_authorizer(_authorizer)
            cursor = connection.execute(sql)
        else:
            table_name = str(table or "").strip()
            if not table_name:
                tables = _sqlite_tables(connection)
                if not tables:
                    raise AppError("数据库里没有可读取的数据表")
                table_name = tables[0]["name"]
            available = {item["name"] for item in _sqlite_tables(connection)}
            if table_name not in available:
                raise AppError(f"数据表不存在：{table_name}")
            quoted = '"' + table_name.replace('"', '""') + '"'
            cursor = connection.execute(f"SELECT * FROM {quoted} LIMIT ?", (limit + 1,))
        columns = [item[0] for item in (cursor.description or [])]
        fetched = cursor.fetchall()
        truncated = len(fetched) > limit
        rows = [{columns[index]: _row_value(value) for index, value in enumerate(row)} for row in fetched[:limit]]
        return {"columns": columns, "rows": rows, "total": len(rows), "truncated": truncated}
    except sqlite3.DatabaseError as exc:
        message = str(exc)
        if "not authorized" in message.lower():
            raise AppError("只读查询被拒绝：只允许 SELECT 读取，不能修改或附加数据库") from exc
        if "not a database" in message.lower() or "malformed" in message.lower():
            raise AppError("文件不是有效的 SQLite 数据库") from exc
        raise AppError(f"读取 SQLite 失败：{message}") from exc
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# JSON / CSV 适配器
# ---------------------------------------------------------------------------


def _read_json_rows(content: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    text = (content or "").lstrip("\ufeff").strip()
    if not text:
        raise AppError("JSON 内容为空")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AppError(f"JSON 格式不正确：{exc.msg}（第 {exc.lineno} 行）") from exc
    records: Any = data
    if isinstance(data, dict):
        for key in ("records", "items", "parts", "data", "rows", "list"):
            if isinstance(data.get(key), list):
                records = data[key]
                break
        else:
            raise AppError("JSON 需为对象数组，或包含 records / items / parts / data / rows / list 数组字段的对象")
    if not isinstance(records, list):
        raise AppError("JSON 需为对象数组，或包含 records / items / parts / data / rows / list 数组字段的对象")
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(records, start=1):
        if not isinstance(item, dict):
            raise AppError(f"JSON 第 {index} 条不是对象（应为 {字段: 值} 形式）")
        rows.append(item)
    columns: list[str] = []
    for row in rows:
        for key in row.keys():
            if key not in columns:
                columns.append(str(key))
            if len(columns) >= 120:
                break
        if len(columns) >= 120:
            break
    truncated = len(rows) > limit
    return {"columns": columns, "rows": rows[:limit], "total": len(rows[:limit]), "truncated": truncated}


def _read_csv_rows(content: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    text = (content or "").lstrip("\ufeff")
    if not text.strip():
        raise AppError("CSV 内容为空")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise AppError("CSV 内容为空或缺少表头")
    columns = [str(name or "").strip() for name in reader.fieldnames]
    rows: list[dict[str, Any]] = []
    total = 0
    for row in reader:
        if not any((value or "").strip() for value in row.values() if isinstance(value, str)):
            continue
        total += 1
        if len(rows) < limit:
            cleaned = {(str(key or "").strip()): value for key, value in row.items() if key is not None}
            rows.append(cleaned)
    return {"columns": columns, "rows": rows, "total": len(rows), "truncated": total > limit}


def read_raw(kind: str, path: str = "", content: str = "", table: str = "", query: str = "", limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """按来源类型读取原始表格（列名 + 行字典），全过程只读。"""
    normalized_kind = str(kind or "").strip().lower()
    if normalized_kind == "sqlite":
        return _read_sqlite_rows(path, table, query, limit)
    if normalized_kind == "json":
        if content:
            return _read_json_rows(content, limit)
        file_path = Path(str(path or "").strip())
        if str(path or "").strip() and file_path.is_file():
            return _read_json_rows(file_path.read_text(encoding="utf-8-sig", errors="replace"), limit)
        raise AppError("请选择 JSON 文件")
    if normalized_kind == "csv":
        if content:
            return _read_csv_rows(content, limit)
        file_path = Path(str(path or "").strip())
        if str(path or "").strip() and file_path.is_file():
            return _read_csv_rows(file_path.read_text(encoding="utf-8-sig", errors="replace"), limit)
        raise AppError("请选择 CSV 文件")
    raise AppError("不支持的来源类型，仅支持 sqlite / json / csv")


# ---------------------------------------------------------------------------
# 字段映射 + 规范化
# ---------------------------------------------------------------------------


def _parse_int(value: Any, label: str) -> int:
    text = str(value).strip()
    try:
        number = float(text)
    except ValueError as exc:
        raise ValueError(f"{label} 必须是整数（当前值：{text[:30]}）") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{label} 必须是整数（当前值：{text[:30]}）")
    if abs(number - round(number)) > 1e-9:
        raise ValueError(f"{label} 必须是整数（当前值：{text[:30]}）")
    result = int(round(number))
    if result < 0:
        raise ValueError(f"{label} 不能为负数（当前值：{text[:30]}）")
    return result


def _parse_float(value: Any, label: str) -> float:
    text = str(value).strip().replace(",", "")
    try:
        number = float(text)
    except ValueError as exc:
        raise ValueError(f"{label} 必须是数字（当前值：{text[:30]}）") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{label} 必须是数字（当前值：{text[:30]}）")
    if number < 0:
        raise ValueError(f"{label} 不能为负数（当前值：{text[:30]}）")
    return round(number, 2)


def normalize_records(rows: list[dict[str, Any]], mapping: dict[str, str]) -> dict[str, Any]:
    """按映射把外部行转换为本系统字段记录；异常行记入 errors 并跳过。"""
    mapping = clean_mapping(list({key for row in rows for key in row.keys()}) if rows else [], mapping, auto=False)
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    fields = [(field, label, kind) for field, label, _required, kind in EXTERNAL_FIELDS]
    for index, row in enumerate(rows, start=1):
        record: dict[str, Any] = {}
        row_code = ""
        problem: str | None = None
        for field, label, kind in fields:
            source = mapping.get(field)
            if not source:
                continue
            raw = row.get(source)
            if raw is None:
                continue
            text = str(raw).strip()
            if text == "":
                continue
            if field == "code":
                row_code = text
            try:
                if kind == "int":
                    record[field] = _parse_int(raw, label)
                elif kind == "float":
                    record[field] = _parse_float(raw, label)
                else:
                    record[field] = text
            except ValueError as exc:
                problem = f"第 {index} 行" + (f"（编码 {row_code or '未填'}）" if row_code else "") + f"：{exc}"
                break
        if problem:
            errors.append({"row": index, "code": row_code, "message": problem})
            continue
        code = record.get("code", "")
        if not code:
            errors.append({"row": index, "code": "", "message": f"第 {index} 行缺少编码，已跳过"})
            continue
        if code in seen:
            errors.append({"row": index, "code": code, "message": f"第 {index} 行编码重复（{code}），只保留第一条"})
            continue
        if not record.get("name"):
            errors.append({"row": index, "code": code, "message": f"第 {index} 行缺少名称（编码 {code}），已跳过"})
            continue
        seen.add(code)
        records.append(record)
    return {"records": records, "errors": errors, "skipped": len(errors), "total": len(rows)}
