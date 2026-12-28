"""自包含的真实 v4 SQLite 测试夹具。

历史问题：部分测试直接复制仓库根目录的运行库 `warehouse.db` 并假定它仍是 v4 结构。
一旦本机运行过程序（`warehouse.db` 被就地升级到 v5/v5.1），这些测试就会静默跳过 v4→v5
迁移分支而失败。本夹具按 v4 原始 DDL 在临时目录生成确定的 v4 数据库，使迁移测试与
本机运行库版本彻底解耦。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

V4_DDL = """
CREATE TABLE parts (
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
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
    unit TEXT NOT NULL DEFAULT '件',
    unit_price REAL NOT NULL DEFAULT 0,
    supplier TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    part_id INTEGER NOT NULL REFERENCES parts(id),
    kind TEXT NOT NULL CHECK(kind IN ('inbound', 'outbound', 'loss')),
    quantity INTEGER NOT NULL CHECK(quantity > 0),
    reason TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL,
    request_id TEXT UNIQUE,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    payload TEXT NOT NULL,
    operator TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE external_sources (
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
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX idx_parts_active ON parts(active);
CREATE INDEX idx_movements_part ON movements(part_id);
CREATE INDEX idx_audit_version ON audit_logs(version);
"""

V4_PARTS = (
    ("BRG-6204", "深沟球轴承", "20x47x14", "主仓", "B202601", 40, 10, 60, 20, 0, "", "件", 12.5, "供应商甲", "A-01", ""),
    ("BRG-6205", "深沟球轴承", "25x52x15", "主仓", "B202602", 25, 8, 30, 5, 0, "", "件", 18.0, "供应商甲", "A-02", ""),
    ("SEA-25", "骨架油封", "25x40x7", "二仓", "", 15, 5, 15, 0, 0, "", "个", 3.2, "供应商乙", "C-03", "易损件"),
)


def make_v4_database(path: str | Path) -> Path:
    """在指定路径创建一个真实 v4 数据库（无 schema_version 表、含 parts 库存）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    connection = sqlite3.connect(target)
    try:
        connection.executescript(V4_DDL)
        connection.executemany(
            "INSERT INTO meta(key, value) VALUES(?, ?)",
            [("data_version", "0"), ("database_epoch", "1")],
        )
        for row in V4_PARTS:
            keys = (
                "code", "name", "spec", "warehouse", "batch", "stock", "safe_stock",
                "inbound", "outbound", "loss", "loss_reason", "unit", "unit_price",
                "supplier", "location", "note",
            )
            params = dict(zip(keys, row))
            params.update(
                updated_at="2026-12-01T08:00:00", updated_by="seed",
                version=1, created_at="2026-11-01T08:00:00", active=1,
            )
            connection.execute(
                "INSERT INTO parts(code,name,spec,warehouse,batch,stock,safe_stock,inbound,outbound,loss,"
                "loss_reason,updated_at,updated_by,version,created_at,active,unit,unit_price,supplier,location,note) "
                "VALUES(:code,:name,:spec,:warehouse,:batch,:stock,:safe_stock,:inbound,:outbound,:loss,"
                ":loss_reason,:updated_at,:updated_by,:version,:created_at,:active,:unit,:unit_price,:supplier,:location,:note)",
                params,
            )
        connection.execute(
            "INSERT INTO movements(part_id,kind,quantity,reason,operator,request_id,version,created_at,note) "
            "VALUES(1,'inbound',60,'期初入库','seed','v4-seed-1',1,'2026-11-01T08:00:00','v4 历史流水')"
        )
        connection.commit()
    finally:
        connection.close()
    return target
