# 仓库同步系统 · Warehouse Sync v5.7.0（开发版）

> 手机和电脑共用的一套仓库零部件库存系统：任一端登记入库、出库、损耗、调拨或盘点，另一端 2 秒内自动同步。纯 Python 标准库 + SQLite，本地运行，不需要联网、不需要安装数据库。

## v5.7.0 批次效期预警与 FEFO 出库建议

打开「报表 → 批次效期预警」，选择基准日和预警天数后点击「查询」。五张卡片显示每组的明细条数和数量，表格按效期从早到晚排列。展开「按零部件汇总」或「按库位汇总」可查看最早效期、数量合计和预警数量。这里的窗口独立于报表的 7、30、90 天切换与借出逾期筛选。

点击某一行的「FEFO」可查看该零件在**所有可用库位**的出库建议。也可以直接在「FEFO 出库建议」选择零件并填写需求数量，即使所有批次都未填写效期也能查询。建议按服务器当天计算，预警基准日不会改变出库顺序。查看建议不会预留、扣减库存或登记流水。

手动刷新与自动同步共用仪表盘请求顺序保护，较早请求的迟到响应会被丢弃。同一数据版本重复刷新会保留 FEFO 建议及在途查询。数据版本或数据代际变化、所选零件被停用或删除时，建议会清空，需要重新查询。

### 批次效期接口

- `GET /api/expiry/alerts?as_of=2032-02-29&days=90` 的 `as_of` 默认服务器当天，必须为有效的 `YYYY-MM-DD` 日期。`days` 默认 90，接受 1 至 3650 的整数。空值、非法值、重复指定同一参数都返回 400 和 `error`。日期只用于计算当前库存的剩余天数，无法还原历史库存。
- 仅取启用零件和启用库位中 `stock_items.quantity > 0` 且 `status=available` 的明细。排除 `quarantine` 与 `expired` 状态。借出由 `loans` 的 `open / partial / returned` 记录进度，借出时已经从库存扣减，归还后按实际回库量参与计算。预警跳过空白或无效效期。新接口不调用库存刷新逻辑，已被系统转成 `expired` 状态的库存不会再次计入预警。
- `items` 每个库存单元一行，含零件、规格、库位、批次、序列号、效期、数量、剩余天数 `days_remaining`、分级 `bucket` 和预警标记 `alert`。依次按效期、零件编码、库位编码、库存单元 ID 升序排列。与借出看板一样返回完整清单。
- `buckets` 始终包含下表五组，每组有 `count` 和 `quantity`。`by_part`、`by_location`、`totals` 同时提供总条数、总数量、预警条数 `alert_count` 和预警数量 `alert_quantity`。两个分组列表另含最早效期 `earliest_expiry`。无数据时列表为空，各计数和数量为 0。跨单位合计直接相加，不作单位换算。

| 分级 | 剩余天数（效期减基准日） |
| --- | --- |
| `expired` | 小于 0，表示当前仍标为可用的明细在基准日已过期 |
| `d0_30` | 窗口内的 0 至 30 天，含当天 |
| `d31_60` | 窗口内的 31 至 60 天 |
| `d61_90` | 窗口内的 61 至 90 天 |
| `ok` | 其他明细，包括窗口外和超过 90 天的明细 |

`alert` 在剩余天数小于或等于 `days` 时为真，包含基准日已过期的明细。为保持五组的天数含义固定，窗口超过 90 天时，第 91 天到窗口末日仍归 `ok`，在页面标为「其他 · 窗口内」，计入预警总数。例如 `days=120` 时，第 120 天预警，第 121 天不预警。

### 出库建议与导出

- `GET /api/parts/1/fefo?quantity=5` 的需求量接受 1 至 9007199254740991（JavaScript 最大安全整数）的整数，页面输入框与后端共用此上限。超出范围返回 400 和错误消息“quantity 超出整数范围”。非法 ID 或数量返回 400，零件不存在或已停用返回 404。沿用库存状态筛选，并排除有效日期早于服务器当天的明细。当天到期的仍可建议。有效日期升序，空白或无效日期统一排在最后，异常日期标记 `invalid_expiry=true`，出库前请核对。已隔离的异常明细仍排除。
- 同效期按剩余入库层的时间、库位编码、库存单元 ID 升序，缺失入库时间的排在有时间的之后。分配后将同一库存单元合并为一行。`items` 只列建议量大于 0 的批次，每行含库位、批次、序列号、效期、可用量 `available_quantity` 和建议出库量 `suggested_quantity`。
- 成功计算均返回 HTTP 200。`requested_quantity` 是需求量，`available_quantity` 是该零件全部候选库存量。库存不足时仍给出可满足的方案，`ok=false`，`shortfall` 为缺口。无库存时 `items=[]`，缺口等于需求量。
- `GET /api/export/expiry-alerts.csv` 与预警接口共用查询条件和排序。点击「导出效期 CSV」将按已查询的基准日和天数重新读取库存，含所有分组及「是否预警」列。文件名固定为 `expiry-alerts.csv`，含 UTF-8 BOM，沿用公式防护，对可能触发公式的文本加单引号。
- 三个 GET 与现有库存报表和借出清单一样可在管理锁定时读取。库存写操作沿用原权限校验。

## v5.6.0 借出逾期看板

打开「报表 → 借出逾期看板」，设置基准日和最少逾期天数，点击「查询」。按借用人展开催还清单可查看单号、零件、到期日、原库位和未还批次。点击「导出催还 CSV」按当前查询条件重新读取未还量，每张借出单一行。看板独立于库存报表的 7、30、90 天窗口。

- `GET /api/loans/overdue?as_of=2026-12-28&days=1` 返回借出单 `items`、借用人汇总 `by_borrower`、总计 `totals` 和口径 `formula`。每单的 `items` 只含仍有余额的实物明细。
- `GET /api/export/loans-overdue.csv` 接受相同参数。文件名固定为 `loans-overdue.csv`，带 UTF-8 BOM，对可能被表格软件当作公式的文本加单引号。两个读取接口的权限与 `GET /api/loans` 一致。
- 基准日默认服务器当天，格式为 `YYYY-MM-DD`。逾期天数等于基准日减预计归还日，最少天数默认为 1，填 0 还会列出当日到期单。非法日期、负数和非整数返回 400。
- 基准日只用于判断日期，余额始终取当前未还数量。已还清、未约定归还日和未到期的单据不列入。没有实物明细的旧单按单据余额显示，已有明细与单据余额不符时返回 409，需先核对。

## v5.1.0 进度与 Plus 复审修复

- **Plus P0/P1 修复已闭环**：
  - 调拨按实际扣减的 `stock_items` 明细逐行原样转入，保留批次、序列号、效期、成本与状态；前端调拨可选具体库存明细并携带序列号/效期。
  - `stock_items` 唯一键纳入 `status`（含旧库建新表安全迁移，幂等且保留数据），普通入库绝不覆盖隔离行；隔离放行走单独接口 `POST /api/stock/release` 并写审计。
  - 过期状态刷新、`parts.stock` 合计与版本更新在同一事务内完成；启动对账不一致时自动修复并记 `reconcile` 审计日志，不再抛异常阻断启动。
  - 盘点明细按完整维度（零件+库位+批次+序列号+效期+状态）建行，去掉 `INSERT OR IGNORE`，重复维度显式报错；账面数量与 `part_version` 快照由服务端生成，过账版本不一致返回 `409`。
  - 运费按 6 位小数分摊并单独持久化 `line_freight`、`line_cost`（行落库成本金额），校验各行运费之和等于总运费，均价与出库成本由精确行金额计算。
  - 合法 `avg_cost=0` 不再回退参考单价（仅初始化 `NULL`）；显式传无效/停用库位返回 `400` 且不跨库位扣货；周转天数按各零件窗口出库分别计算（无出库标为「无周转/呆滞」）；库龄只统计 `quantity>0` 明细，清零后再入库重置首次入库时间。
- **v5.1 已完成并测试通过的功能**：库位父子树与路径/子树筛选（后端与接口）、Code128 一维码 + 二维码标签页 `/labels`（预设尺寸、批量队列、浏览器打印）、盘点范围（库位子树/批次）与盘盈盘亏调整单生成/冲销、零件 JSON 自定义属性模板与 CSV 导入导出校验、借出/归还单与逾期预警、补货建议、周转率与库龄分布接口 `/api/analytics`。
- **补货建议公式**：`建议采购量 = max(0, minimum_stock + ceil(近N天出库总量 / N × 覆盖天数) − 当前可用库存)`。
- **v5.1 尚未完成项（如实说明）**：主 SPA（`index.html`/`app.js`）尚未接入库位树展开/收起交互、自定义属性模板配置页、借出/归还操作面板及周转/库龄看板卡片（对应后端 API 已可用）；条码标签请直接访问独立页 `http://127.0.0.1:8765/labels`。本轮未重打包 EXE 与发布 zip（发布包内仍为 v5.0.0 构建产物）。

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
python -X utf8 -m py_compile .\server.py .\external_db.py .\tests\test_app.py .\tests\test_external.py .\tests\test_v5.py .\tests\test_v51.py .\tests\test_v5_plus_fixes.py
python -X utf8 -m unittest discover -s tests
```

v5.7.0 全量实测 `Ran 210 tests`，结果 `OK`。新增的 `tests/test_expiry.py` 使用临时 SQLite 库，前端交互测试通过 Node.js 运行 `tests/expiry_preview.cjs`。本次环境的回环连接被拒绝，HTTP 夹具改用进程内字节流。可在允许回环连接的环境设置 `WAREHOUSE_REQUIRE_TCP=1` 验证真实 TCP。

成本与库位口径约定：
- 零件移动加权均价按**全部实物在库数量与总成本**（含隔离/过期实物）计算；`quarantine` 与 `available` 之间的纯状态转换不改变零件均价和总价值；普通出库只扣 `available` 数量、按当前均价结转成本。`stock_items` 同维度异价合并按数量加权计算行 `unit_cost`（保留浮点精度），过期合并、调拨合并均保证 `quantity*unit_cost` 总价值守恒；期初明细与旧表迁移/存量 `unit_cost` 为 NULL 的明细均写入或回填有效成本：启动回填按零件采用残值法 `(avg_cost*stock - 已知明细总成本) / 缺失明细总数量`（残值为负的异常数据回退非负均价并记审计），保证明细总价值与零件账面总价值一致；合并遇 NULL 时同样按零件当前移动加权均价参与加权，绝不直接套用另一方单价。
- 库位入参严格区分字段名：`location_id` 只按 ID，`location_code` 只按编码，`location` 仅在传 int 时按 ID、字符串一律按编码（数字编码如 `'1'` 不会误命中 `id=1`）。
- 运费分摊采用最大余数法按 `1e-6` 整数单位分配，保证每行非负且总和精确等于总运费。

主要 API：

- `GET /api/health` 服务状态与数据版本
- `GET /api/summary` 库存概览（含 `total_value` 库存总金额、`epoch` 数据代际）
- `GET /api/dashboard` 同一快照返回概览 + 零部件列表 + 最近审计（前端仪表盘使用）
- `GET /api/parts` 查询零部件（`search` / `warehouse` / `status=low`）
- `POST /api/parts`、`PUT /api/parts/{id}`、`DELETE /api/parts/{id}?version=N`（删除校验版本）
- `POST /api/parts/{id}/movements` 登记入库 / 出库 / 损耗（支持 `request_id` 幂等）
- `POST /api/parts/{id}/adjust` 盘点调整
- `GET /api/locations`、`POST /api/locations` 库位树
- `GET /api/stock` 库存单元分布（支持 `location` 与 `include_children` 子树筛选）
- `POST /api/stock/release` 隔离库存放行 / `quarantine` 与 `available` 状态转换（单独接口，写审计）
- `POST /api/transfers`、`GET /api/transfers` 调拨（支持 `stock_item_id`/`stock_item_ids` 指定明细，原样保留批次/序列号/效期/成本/状态）
- `POST /api/inbound/batch` 批量入库和运费分摊（返回 `line_freight`、`line_cost` 精确行运费/行成本）
- `GET /api/locations/tree`、`PUT /api/locations/{id}` 库位树节点与重命名/移动
- 标签与条码：`/labels` 打印页、`GET /api/label-presets`、`GET /api/barcode.svg?text=...`、`POST /api/labels/render`
- 自定义属性：`GET/PUT /api/attr-template`（或 `POST /api/attr-template`），零件字段 `custom_fields` 与 CSV 属性列
- 借出归还：`POST /api/loans`、`POST /api/loans/{id}/return`、`GET /api/loans`（`status`/`overdue=1`）
- 盘点差异与调整单：`GET /api/counts/{id}/variance`、`POST /api/counts/{id}/adjust`、`GET /api/adjustments`、`POST /api/adjustments/{id}/reverse`
- 看板与补货：`GET /api/analytics?days=30`（周转率与库龄分布）、`GET /api/replenishment?days=30&cover_days=30`
- `GET /api/counts`、`POST /api/counts`、`GET /api/counts/{id}`、`POST /api/counts/{id}/post`、`POST /api/counts/{id}/reverse` 盘点单
- `GET /api/alerts`、`POST /api/watch-list`、`DELETE /api/watch-list/{part_id}` 预警与关注清单
- `GET /api/expiry/alerts`、`GET /api/export/expiry-alerts.csv` 批次效期预警与导出，`GET /api/parts/{id}/fefo?quantity=N` 先到期先出建议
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
