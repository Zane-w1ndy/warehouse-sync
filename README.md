# 仓库同步系统 · Warehouse Sync v5.0.0

> 手机和电脑共用的一套仓库零部件库存系统：任一端登记入库、出库、损耗、调拨或盘点，另一端 2 秒内自动同步。纯 Python 标准库 + SQLite，本地运行，不需要联网、不需要安装数据库。

## v5.0.0 新增能力

- v4 数据库自动事务迁移到 v5，升级前自动保留 `.bak-v5-时间戳`，迁移后逐零件校验旧库存与库存单元合计。
- 库位树和库存单元支持库位、批次、序列号、效期与 `available / quarantine / expired` 状态。
- 调拨单、批量入库单、整单运费按金额或数量分摊、加权平均成本和出库成本结转。
- 盘点单支持账面快照、实盘过账和一次性冲销，旧盘点调整接口继续兼容。
- 预警中心支持低库存、过期/30 天内到期和关注清单。扫码支持零件编码与 `LOC:库位编码`。
- 报表支持 7、30、90 天出库排行、周转天数、呆滞库存、库龄和每日快照。

本版本参考 InvenTree（MIT）、openstock（MIT）和 GreaterWMS（Apache-2.0）的设计思路，代码独立编写，未复制代码。

---

## 一、完全新手三步上手

### 第 1 步：启动

- **最简方式**：解压一键版压缩包 → 双击 **`一键启动.bat`** → 浏览器会自动打开操作页面（`http://127.0.0.1:8765/`）。
- **代码方式**：在本目录执行 `python server.py`，然后打开 `http://127.0.0.1:8765/`。
- 双击后会弹出一个黑色窗口，**这个窗口不要关**，关掉它就等于停止了服务。

### 第 2 步：登记零部件

打开页面后，点右上角 **「＋ 新增零部件」**，填写编码、名称、库存数量、单位、安全库存等，点 **保存资料**。
（第一次打开若没有数据，页面会显示 3 步引导，也可以点「载入示例数据」先体验。）

### 第 3 步：日常入库 / 出库 / 损耗

1. 在表格里找到对应零部件，点这一行的 **「↕」**。
2. 在弹出的窗口里点大按钮 **「入库」「出库」「损耗」** 之一。
3. 用 **＋ / −** 调整数量，选择原因，点 **确认提交**。
4. 库存会自动更新；其他设备上的页面会在 2 秒内自动刷新。

**手机使用**：手机和电脑连接同一个 Wi-Fi，打开页面上的 **「手机访问」** 区域，直接用手机 **扫描二维码**（或复制地址在手机浏览器打开）。

---

## 二、功能一览（v5）

- **库存总览**：零部件种类、当前库存、库存预警、累计损耗、库存总金额（库存 × 单价）。
- **零部件管理**：编码、名称、规格、仓库、批次、单位、单价、安全库存、供应商、库位、备注；搜索 / 按仓库 / 按预警状态筛选。
- **入库 / 出库 / 损耗**：页面内大按钮 + 数量加减 + 原因下拉 + 备注，不用手输英文代码；每次变更都写入流水和审计日志。
- **库存保护**：编辑资料时 **不能直接改库存**；盘点对不上时使用 **「盘点调整…」**，自动生成一笔入库/出库流水并写审计。
- **删除**：行内 🗑 删除（二次确认，审计保留记录）。
- **完整审计日志**：「查看完整记录」分页加载（每页 20 条），可按类型筛选（新增 / 更新 / 删除 / 出入库损耗 / 盘点调整 / 导入 / 恢复）。
- **手机访问**：页面显示局域网地址 + **本地生成二维码**（不请求任何外网 CDN）、一键复制、全部地址列表。
- **数据导入导出**：
  - 导出零部件清单 CSV、出入库流水 CSV（带 UTF-8 BOM，Excel 直接打开不乱码）；
  - 导入 CSV（按编码新增 / 更新资料，库存不一致自动按盘点调整写入审计）；
  - 下载 SQLite 数据库备份；从备份文件恢复（带完整性校验）。
- **公司本地数据库对比（v4）**：右上角「⇄ 外部库对比」读取本地 SQLite / JSON / CSV（只读），自动字段映射，查看「一致 / 有差异 / 仅外部有 / 仅本地有」差异并勾选后人工确认导入；可保存映射配置。
- **库位与库存单元**：库存页签查看库位、库位码、批次、效期和隔离状态，所有可用量由服务端汇总。
- **调拨与盘点**：作业页签支持源库位到目标库位的调拨，盘点单可录入实盘、过账并冲销。
- **预警与报表**：预警页签显示缺口和效期，报表页签切换 7/30/90 天窗口。
- **条码与标签**：搜索框回车可输入零件码或 `LOC:库位码` 定位，设置页可生成 A4 标签并调用浏览器打印。
- **管理员口令（可选）**：防止同 Wi-Fi 下其他人随意修改数据。
- **关于 / 帮助**：页面右上角「？怎么用」「关于」。

---

## 三、管理员口令

启动时加 `--password`，或设置环境变量 `WAREHOUSE_PASSWORD`：

```powershell
python server.py --password 你的口令
```

- 设置后：**读数据仍然公开**；新增、编辑、删除、出入库、损耗、盘点、导入、恢复、下载备份都需要先在页面右上角点 **「🔒 解锁管理」** 输入口令。
- 口令只在解锁时提交一次，服务端用 HMAC-SHA256 签发 12 小时有效的令牌（`X-Auth-Token`），之后的请求不再携带明文口令。
- 不设置口令时保持免密（兼容旧用法），页面会提示「未设口令」。
- 如果在内网以外使用，请在前面套一层 HTTPS 反向代理（如 Caddy / Nginx）。

---

## 四、启动参数

```powershell
python server.py --host 0.0.0.0 --port 8765 --db .\warehouse.db --password 你的口令
```

| 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--host` | `WAREHOUSE_HOST` | `0.0.0.0` | 监听地址；`0.0.0.0` 表示允许同局域网设备访问 |
| `--port` | `WAREHOUSE_PORT` | `8765` | 端口 |
| `--db` | `WAREHOUSE_DB` | 程序同目录 `warehouse.db` | SQLite 数据库文件 |
| `--password` | `WAREHOUSE_PASSWORD` | 空（免密） | 管理员口令 |

启动窗口会打印本机所有可访问地址、手机访问说明、口令状态和数据库路径。
默认数据库位置：**打包后的 exe 放在哪个文件夹，`warehouse.db` 就在哪个文件夹**。

---

## 五、数据安全与备份

- 所有数据保存在一个 SQLite 文件里，默认 `warehouse.db`。**复制这个文件就是完整备份**，也可以直接点页面上的「备份」下载。
- 换电脑：把 `warehouse.db` 放到新电脑程序同目录，或在页面点「恢复」选择备份文件。
- 每次写操作都会递增全局数据版本并写审计记录；两台设备同时改同一条数据时，后提交的一方会收到「数据已被其他设备更新」提示，不会静默覆盖。
- 首次升级会自动为旧数据库补齐新字段，不会丢数据。

---

## 六、开发者：测试与 API

```powershell
python -m py_compile .\server.py .\external_db.py .\tests\test_app.py .\tests\test_external.py
python -m unittest discover -s tests -v
```

主要 API：

- `GET /api/health` 服务状态与数据版本
- `GET /api/summary` 库存概览（含 `total_value` 库存总金额、`epoch` 数据代际）
- `GET /api/dashboard` 同一快照返回概览 + 零部件列表 + 最近审计（前端仪表盘使用）
- `GET /api/parts` 查询零部件（`search` / `warehouse` / `status=low`）
- `POST /api/parts`、`PUT /api/parts/{id}`、`DELETE /api/parts/{id}?version=N`（删除校验版本）
- `POST /api/parts/{id}/movements` 登记入库 / 出库 / 损耗（支持 `request_id` 幂等）
- `POST /api/parts/{id}/adjust` 盘点调整
- `GET /api/locations`、`POST /api/locations` 库位树
- `GET /api/stock` 库存单元分布
- `POST /api/transfers`、`GET /api/transfers` 调拨与最近记录
- `POST /api/inbound/batch` 批量入库和运费分摊
- `GET /api/counts`、`POST /api/counts`、`GET /api/counts/{id}`、`POST /api/counts/{id}/post`、`POST /api/counts/{id}/reverse` 盘点单
- `GET /api/alerts`、`POST /api/watch-list`、`DELETE /api/watch-list/{part_id}` 预警与关注清单
- `GET /api/scan?code=...` 扫码解析
- `GET /api/reports?days=7|30|90` 经营报表
- `GET /api/audit?limit=20&offset=0&action=` 分页 + 按类型筛选的审计日志
- `GET /api/sync?since_version=0`、`POST /api/sync` 增量同步（返回 `epoch`，恢复备份后前端自动全量刷新）
- `POST /api/compare` 外部数据库 JSON 记录的只读差异对比（返回缺失 / 多出 / 字段差异）
- `GET /api/export/parts.csv`（含版本列）、`GET /api/export/movements.csv`、`POST /api/import/parts`（`{csv, apply_stock}`，逐行原子导入）
- `GET /api/backup.db`、`POST /api/restore`
- `GET /api/qr.svg?text=...` 本地生成二维码 SVG
- `GET /api/auth/status`、`POST /api/auth/login` 口令状态与解锁
- `GET /api/about` 版本、数据文件路径、访问地址
- `POST /api/external/schema`、`POST /api/external/read`、`POST /api/external/apply` 外部数据库只读读取、对比与人工确认导入
- `GET/POST /api/external/sources`、`DELETE /api/external/sources/{id}` 保存的映射配置
