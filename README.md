# 仓库同步系统 · Warehouse Sync v5.14.0（开发版）

> 手机和电脑共用的一套仓库零部件库存系统：任一端登记入库、出库、损耗、调拨或盘点，另一端 2 秒内自动同步。纯 Python 标准库 + SQLite，本地运行，不需要联网、不需要安装数据库。

## v5.14.0 缺货风险与供应商绩效

报表页新增「缺货风险」「供应商绩效」两个只读面板，各带独立明细 CSV。沿用公开报表读取权限与管理员写权限，每次查询在单个 SQLite 只读事务里取一次东八区业务日快照，不刷新效期缓存、不写流水或审计。同时修复 Plus r11 报出的 2 项 P1 与 4 项 P2（见本节末尾）。

| 报表 | JSON | 明细 CSV |
|---|---|---|
| 缺货风险 | `GET /api/analytics/stockout-risk` | `GET /api/export/stockout-risk.csv` |
| 供应商绩效 | `GET /api/analytics/supplier-scorecard` | `GET /api/export/supplier-scorecard.csv` |

JSON 与 CSV 共用同一参数解析：未知、重复、显式空值、非法或越界参数返回 400。CSV 为 UTF-8 无 BOM、CRLF，表头顺序对应 JSON `rows` 字段，空值留空。服务端生成且通过严格十进制格式校验的数值列（`-?digits(.digits)?`）原样输出，不再被当作公式文本加单引号；用户可控文本列（名称、编码、供应商等）继续完整套用公式注入防护。超过 JavaScript 安全整数范围的整数以十进制字符串传输。

### 缺货风险

| 参数 | 默认值 | 范围 |
|---|---|---|
| `days` | 90 | 回看天数 14–365 |
| `alpha` | 0.30 | 0.05–0.95，最多两位小数，严格十进制词法校验 |
| `min_history` | 7 | 最少非零出库天数 2–60 |
| `lead_days` | 7 | 补货提前期 1–180 |
| `review_days` | 14 | 复核周期 1–90 |
| `safety_days` | 3 | 安全天数 0–60 |
| `location_id` | 全库 | 有效且启用的库位 ID，同时限定库存与出库口径 |

出库聚合与需求预测完全同一套口径（活动零件、窗口内有效 `outbound`、按流水去重、按出库切片归属库位）。窗口内无出库的零件列入 `excluded`，原因 `NO_OUTBOUND`。非零出库天数不足 `min_history` 时保留明细并记 `insufficient_history`（`reason=INSUFFICIENT_HISTORY`），`level`、`forecast_daily`、`safety_stock_units`、`reorder_point_units`、`target_units`、`days_covered` 为 null，`suggested_order_units=0`。

设日预测 f = Lₙ（SES 水平，同需求预测），先四舍五入到百分之一件再按整数向上取整：`safety_stock_units=ceil(f×safety_days)`，`reorder_point_units=ceil(f×(lead_days+safety_days))`，`target_units=ceil(f×(lead_days+review_days+safety_days))`，`suggested_order_units=max(0,target_units−当前可用结余)`，`days_covered=floor(stock/f)`（f 为 0 时为 null）。状态判定顺序固定：`stock≤0` → `out_of_stock`；`days_covered≤lead_days` → `critical`；`stock<reorder_point_units` → `warning`；否则 `ok`；不足历史的条目单独为 `insufficient_history`。明细按状态顺序（out_of_stock→critical→warning→ok→insufficient_history）、建议订货量降序、编码升序、ID 升序排列。`summary` 含 `as_of`、窗口、`params`、`warnings`、`product_count`、`status_counts`、`total_suggested_units`、`total_safety_units`、`total_reorder_point_units`。

### 供应商绩效

| 参数 | 默认值 | 范围 |
|---|---|---|
| `days` | 90 | 出库统计窗口 14–365 |
| `top_n` | 不截断 | 可选，1–200 |
| `min_sku` | 1 | 最少 SKU 数 1–1000 |

供应商取 `parts.supplier` 去首尾空白，空值统一归入「未设置」。按供应商聚合活动零件：`sku_count`、`stock_sku_count`（结余>0）、`stock_qty`、`stock_value_cents`（按移动均价逐项取整到分；缺成本或零成本的 SKU 计入 `missing_cost_sku_count` 且金额按 0）、`outbound_qty`（窗口内有效出库总量）、`outbound_sku_count`、`no_outbound_sku_count`（有库存但窗口内无出库）、`stockout_sku_count`（结余≤0）、`last_inbound_date`（截至快照日最近一笔有效入库的业务日，不限于出库窗口）。`sku_share_pct` 与 `value_share_pct` 的分母始终是全部活动零件（或全部供应商库存金额），不受 `min_sku`/`top_n` 影响，以整数万分位四舍五入到两位小数。先用 `min_sku` 过滤，再按 `stock_value_cents` 降序、`sku_count` 降序、供应商名码点升序排序，超过 `top_n` 截断并置 `truncated=true`。`summary` 含 `supplier_count`（过滤后）、`total_sku_count`、`total_stock_qty`、`total_stock_value_cents`、`total_outbound_qty`、`truncated`。

### v5.14.0 同步修复的 Plus r11 问题

- P1-1 补货/缺货参数严格校验：`_suggestion_decimal` 改为对原始字符串做严格十进制词法、有效位与指数范围校验，拒绝 `1e-400` 等下溢为 0 的极小值和 `1_._2` 等脏格式，并校验 Decimal→float→Decimal 可无损回显，回显参数与计算使用同一规范化值。`service_z=1.00000000000000000000000000001`、`service_z=1_._2`、`holding_rate=1e-400`、`order_cost=1e-400` 均返回 400。
- P1-2 旧报表呆滞清单：`reports` 开始固定一次业务日，`first_dates` 与数量查询共用 `AVAILABLE_STOCK_SQL`（`status='available' AND (expiry_date='' OR expiry_date>=?)`），已过期但尚未刷新状态的批次不再污染最早入库日期，仍保持只读事务。
- P2-1 调拨建议容量：批量读取目标库位 `capacity` 与全部正数量实物占用（含隔离等非 available），可调拨量 = min(来源剩余盈余, 目标剩余缺口, 目标剩余容量)，同一目标跨零件共享递减的剩余容量，容量不足的未满足需求写入 `warnings`（`kind=insufficient_capacity`）。
- P2-2 可信数值 CSV：见上文 CSV 说明，负的大数 Bias 与 JSON 完全一致且无前导单引号。
- P2-3 出库索引：`_outbound_days_conn` 把正常日期范围与无法解析日期拆成互斥 `UNION ALL` 分支，生产 SQL 经 `EXPLAIN QUERY PLAN` 验证命中 `(kind, date(created_at,'+8 hours'))` 索引前缀。
- P2-4 净值计提一致性：抽出接收现有连接的 `_aging_conn`，`inventory_provision` 在单个显式只读事务内完成参考售价读取、库龄/成本读取与金额分配。

新增回归见 `tests/test_v514.py` 与 `tests/v514_preview.cjs`。全量命令为 `python -X utf8 -m unittest discover -s tests`。

## v5.13.0 需求预测与循环盘点计划

报表页的两个面板按需查询，分别提供明细 CSV。公开读取沿用报表权限，启用管理员口令后的写入仍需解锁。每次分析在独立的 SQLite 只读事务中读取数据，只取一次东八区业务日期，不刷新库存缓存，不创建盘点单、流水或审计记录。

| 报表 | JSON | 明细 CSV |
|---|---|---|
| 需求预测 | `GET /api/analytics/demand-forecast` | `GET /api/export/demand-forecast.csv` |
| 循环盘点计划 | `GET /api/analytics/cycle-count-plan` | `GET /api/export/cycle-count-plan.csv` |

JSON 与独立 CSV 接受相同的筛选参数。可选项留空时前端省略该参数。接口对未知、重复、显式空值、非法或越界参数返回 400。可选的 `location_id` 必须是有效且启用的正整数库位 ID，仅匹配该库位。两项 CSV 均为 UTF-8 无 BOM、CRLF，表头和顺序对应 JSON 的 `rows` 字段，空值留空，文本单元格沿用公式注入防护。大于 JavaScript 安全整数范围的整数以十进制字符串传输，无法无损回传的预测小数也保留十进制文本。

输入变化会禁用相应下载，过期的查询、错误或下载响应被丢弃。版本变化后自动恢复上次成功的筛选值，页面展示生效条件，失败可重试。盘点面板会把服务端实际使用的基准日填回输入框并用于导出，清空后重新查询即可取新业务日。预测始终使用各次请求的当前业务日，跨日导出前请刷新预测。

### 需求预测和一步回测

| 参数 | 默认值 | 范围 |
|---|---|---|
| `days` | 90 | 历史天数 14–365 |
| `horizon` | 14 | 预测天数 1–90 |
| `alpha` | 0.30 | 0.05–0.95，最多两位小数 |
| `min_history` | 7 | 最少非零出库天数，范围 2–60 |
| `location_id` | 全库 | 按出库库位筛选 |

只统计活动零件在 `[as_of − days + 1, as_of]` 内的 `outbound` 流水。与补货共用出库聚合，独立的调拨、损耗、借还、盘点调整及冲销类型均排除，关联失效盘点单的流水也排除。全库按流水 ID 计一次，库位依出库切片归属，无切片时才看流水上的库位。无法归属或切片合计不符会告警。预测排除未来日期和无法解析的日期并告警。逐日数量用整数累计，缺失日补零。

- 无出库的零件列在 `excluded` 中，原因为 `NO_OUTBOUND`。有出库但非零天数不足时，保留明细并标记 `insufficient_history`，原因为 `INSUFFICIENT_HISTORY`，水平、预测和回测值均为空。其余为 `ok`。
- 设历史为 y₁…yₙ，L₁=y₁。从第二天开始用前一日水平作预测，eₜ=yₜ−Lₜ₋₁，Lₜ=αyₜ+(1−α)Lₜ₋₁。每日预测为 Lₙ，总预测为 Lₙ×horizon，两者各自四舍五入至两位，计算中途保留精度。
- 回测使用第 2 至第 n 天的误差。MAE=平均 |eₜ|，RMSE=平均 eₜ² 的平方根，bias=平均 eₜ，正偏差表示低估。MAPE=平均 |eₜ|/yₜ × 100，只取 yₜ>0 的日期，无分母时为空。
- `summary` 回显日期、窗口、参数、告警和数量。`product_count` 为明细数，等于可预测数加历史不足数。排除数另列。`total_forecast_units` 累加各条可预测明细舍入后的总量。按预测总量降序、编码和 ID 升序排列，历史不足置后。

例如 14 天中前 12 天均为 0，最后两天出库 4、10，取 α=0.50、min_history=2、horizon=3。最后两天水平为 2 和 6，预测每天 6，三天合计 18。13 个一步误差中只有 4 和 8 非零，MAE 与 bias 均为 12/13≈0.92，RMSE=√(80/13)≈2.48，MAPE=(100%+80%)/2=90%。

### 循环盘点计划

| 参数 | 默认值 | 范围 |
|---|---|---|
| `as_of` | 当前业务日 | 严格真实日期 YYYY-MM-DD |
| `a_days`、`b_days`、`c_days` | 7、14、30 | 各为 1–90、1–180、1–365，A ≤ B ≤ C |
| `lookback_days` | 180 | 回看天数 30–730，含基准日 |
| `horizon_days` | 30 | 计划天数 7–180，含基准日 |
| `include_never_counted` | true | true、false、1、0 |
| `location_id` | 全库 | 同时限定库存和盘点明细库位 |

全库纳入所有活动零件。指定库位时纳入该处有实物或回看期内有有效盘点记录的活动零件，保留已盘过的零结余。使用当前库存明细及移动均价，基准日决定效期与盘点日历，无法还原历史库存和成本。复用原有 `_abc_analysis`，可用量乘均价后按零件逐项四舍五入到整数分，按金额降序、同额按编码升序排列。正金额按加入本项**之前**的累计占比分级，≤80% 归 A，随后 ≤95% 归 B，其余和零金额归 C。金额 80、15、4、1、0 的类别依次为 A、A、B、C、C。隐藏未盘点行在分类之后执行，保持其他零件的周期稳定。

最近盘点日取回看窗口内包含该零件明细、状态为 `posted` 且未冲销的盘点单中最晚的 `posted_at` 业务日。忽略草稿、作废、无有效过账日、已冲销和未来记录。已盘点时，下次到期日等于最近盘点日加类别间隔。无有效记录时取基准日，单列 `never_counted`，逾期天数为 0。“从未盘点”只指回看期内无有效记录。

| 状态 | 含义 |
|---|---|
| `overdue` | 到期日早于基准日 |
| `due_today` | 已盘过且今天到期 |
| `due_soon` | 距到期 1–7 天 |
| `scheduled` | 距到期超过 7 天 |
| `never_counted` | 回看期内无记录，立即到期 |

逾期天数取基准日减到期日与 0 的较大值。优先分为类别权重（A=3、B=2、C=1）×(1+min(逾期天数,365))，按优先分及逾期天数降序、编码及 ID 升序排序。到期日 ≤ 基准日+horizon_days−1 即为 `in_window`，包含已逾期零件的原到期日。窗口外保留明细。`summary` 按返回行汇总类别数量和金额分、各状态数、窗口内数量、逾期和未盘点数及分级逾期数。`schedule` 按窗口内原到期日升序列出 `date`、`count` 和 A/B/C 各自的 `class_counts`。

新增回归与固定样例见 [v5.13 验收清单](tests/V513_CASES.md)。全量命令为 `python -X utf8 -m unittest discover -s tests`。

## v5.12.0 补货、安全库存与仓间调拨建议（历史版本说明）

报表页新增「补货建议」「调拨建议」，均为只读 JSON / CSV / 前端面板，沿用公开报表读取权限和管理员写权限。查询与下载只绑定所属面板；输入变化作废在途结果和下载，数据版本变化后的自动重载恢复上次成功的输入并展示「生效条件」。

| 接口 | 参数及默认值 |
|---|---|
| GET /api/analytics/replenishment | days=30（1–365），lead_time_days=7（1–180），coverage_days=14（0–180），service_z=1.65（0–4，最多两位小数），order_cost=100（非负有限数），holding_rate=0.2（0–1） |
| GET /api/analytics/transfer-suggestions | days=30（1–365），lead_time_days=7（1–180），service_z=1.65（0–4，最多两位小数），max_suggestions=50（1–200） |

两项接口可加 format=csv；另提供 /api/export/replenishment.csv 与 /api/export/transfer-suggestions.csv，参数和行字段与 JSON 相同。CSV 为 UTF-8 BOM、CRLF，文本单元格沿用公式注入防护；未知、重复、空值、非法和越界参数返回 400。

- 需求只统计窗口内 outbound 流水，起止东八区业务日期均包含；出库总量按 Python 整数累计，不依赖可能溢出的 SQLite 整数结果。全局按流水 ID 只计一次，库位按出库切片归属；无切片旧流水仅使用可靠的流水库位，缺库位告警并不猜测分摊。缺失日需求补 0，使用总体标准差。未来已记账日期归查询当日并返回 future_date 告警；无法表示的时间戳标记 unknown_date。
- 补货仅列有窗口出库需求的活动零件。avg_daily=出库总数/days；safety_stock=ceil(service_z×sigma×sqrt(lead_time_days))；rop=ceil(avg_daily×lead_time_days+safety_stock)；annual_demand=avg_daily×365；eoq=ceil(sqrt(2×annual_demand×order_cost/(unit_cost×holding_rate)))。当前 unit_cost 来源为零件移动加权成本 avg_cost；缺成本或零成本时 eoq=null、eoq_reason=missing_unit_cost，持有率为 0 时原因是 zero_holding_rate。
- suggested_qty=max(0,rop+eoq-当前可用结余)，eoq 无法计算时只使用 rop，suggestion_basis=rop_only。coverage_qty=ceil(avg_daily×coverage_days) 单列供覆盖计划参考，不叠加到用户指定的订货公式。结余≤0 为 stockout_risk；0<结余<rop 为 below_rop；等于 rop 为 ok。summary 返回零件数、两类风险数和参数；rows/items 为相同行列表，warnings 保留异常。安全库存和 EOQ 的向上取整使用精确有理数及整数平方根，避免大数浮点误差。
- 调拨按现有库位模型，在同一零件内使用相同的日需求和 ROP。固定保留 14 天库位需求覆盖缓冲，响应 parameters.coverage_days=14；surplus=max(0,可用结余-rop-coverage_buffer)，deficit=max(0,rop-可用结余)。盈余和缺口分别按数量降序、库位 ID 升序配对；qty 取双方剩余量的较小值，目标结余≤0 为 high，否则 normal。最终按紧急度、qty 降序、零件编码及 ID 稳定排列，total 是截断前条数，truncated 标记是否超过上限。
- 调拨响应每行包含 part_id/product/code/name/unit、来源和目标的库位 ID/编码、双方结余/ROP、来源覆盖缓冲、qty、urgency 和异常标记。这里只建议数量，不创建调拨单，不分配批次；实际执行仍需复核容量、批次及效期。
- 两项新分析使用同一只读事务，批量读取精确库存和一次流水切片 JOIN，不刷新效期、同步缓存、写审计或流水。新增幂等索引 idx_outbound_analysis，未新增表、列或第三方依赖。

### Plus r10 修复与估值口径

- received_at=None 表示新入库可生成时间；空字符串表示历史日期未知，新增、合并、调拨、归还及状态转换都保留其语义。已被以前版本错误写入的日期没有证据时不自动回改。
- reports、估值、旧补货及库存预警使用 _exact_parts_conn 的精确结余再过滤排序；超 int64 返回异常标记。reports 不再刷新或写回缓存，整个查询次数不随零件数增长，出库 Top 列表也按 Python 整数排序。
- 库龄及计提金额先按全库的零件/库位/批次/库存 ID/入库层顺序分配整数尾差，再筛选汇总；金额单位继续为万分之一元，跨库位及跨零件独立查询可对账。
- GET /api/analytics/inventory-provision 新增严格 YYYY-MM-DD 的 as_of 和 model=age_schedule 或 nrv；CSV 接受相同参数。age_schedule 保留旧固定比例管理估算及旧字段。nrv 独立使用当前 parts.unit_price 作为参考售价、库存明细 unit_cost 作为成本，尚无销售费用数据，计算 max(0,成本-参考价)×数量；参考净值为参考价×数量，和比例建议分别输出。
- 无参考价或参考价≤0 时标 missing_reference_price；无成本标 missing_cost。相应明细金额为 null，汇总仅累加已知部分并单列 unpriced_quantity/unvalued_quantity/nrv_reasons。reference_price_as_of 明确当前价格日期；as_of 仅决定库龄日期，不是库存及价格历史快照。前端默认参考净值模型，可切换比例估算，JSON、CSV 和输入框共用同一日期。
- 为保持既有客户端及旧断言，无新增参数的旧计提 CSV 保持原 14 列；传 as_of 或选择 nrv 时增加日期、模型、独立净值、缺口和原因列。旧 net_realizable 在比例模型中只是估算余额，不能作为独立售价净值。
- 库龄、减值和库存流转统一将未来已记账业务日期归今日，保留 future_date，流转计入当月而非伪装成期初缺口。跨越日期上限的时区转换捕获 OverflowError 并标未知。
- 恢复标准 HTTP 管理员会话头读取，兼容 X-Auth-Token；两者同时出现时自定义头优先。JSON 写入前校验非负十进制 Content-Length，非法或重复长度 400、超 2 MiB 返回 413；显式媒体类型必须 application/json（可带 charset），错误类型 415，未声明类型的旧客户端继续兼容。

本轮新增109条独立回归，原394条保留；真实全量输出 Ran 503 tests in 19.118s、OK、rc=0。完整测试名见 tests/V512_CASES.md，第二轮逐条断言及grep原文见 tests/V512_REVIEW.md；命令输出、旧测试保护结果与验证边界见 HANDOFF.md 顶部。

## v5.11.0 盘点差异、减值计提建议及 Plus r9 修复（历史版本说明）

「报表 → 盘点差异」支持开始日期、结束日期、库位 ID 和零件 ID；逐行显示理论量、实盘量、差异率与盘盈盘亏，另列按零件汇总和准确率。「报表 → 减值计提建议」按当前正结余实物的库龄及成本给出建议金额。两块面板均有空态、错误重试、CSV、请求序号和窄屏横向表格。

### 新增接口与只读口径

- GET /api/analytics/count-variance?from=&to=&location_id=&part_id= 和 GET /api/export/count-variance.csv。实际数据表为 count_sheets/count_lines；理论量沿用创建盘点单时完整库存维度的 book_quantity 快照，不使用今天的库存重算。差异量为实盘减理论，理论为 0 时 difference_rate=null。
- 业务日期采用盘点单 snapshot_at 的东八区日期，from/to 两端包含，允许单边或不限制；非法日期、颠倒区间、非法类型、重复或未知参数返回 400，ID 不存在返回 404。单据所有状态保留并输出 sheet_status，冲销记录可辨识；未录实盘的明细仅计入 uncounted_lines，不进入准确率分母。
- items 为明细，by_part 为零件汇总，totals 为总计。零件盘盈/盘亏数量和金额均为正值，net_amount=盘盈金额−盘亏金额；准确率为零差异明细数除以已盘明细数，零分母 null。按净差异金额绝对值降序、零件 ID 升序；缺成本组按已知净金额排序。
- 差异金额沿用盘点已保存的 unit_cost/amount，其中 amount 为历史过账金额，不拿当前均价伪造历史成本。缺少可靠快照时金额 null、cost_basis=unknown，差异数量计入 missing_cost_quantity；已知部分金额可汇总，零差异金额为 0。JSON 与 CSV 使用相同明细数据，CSV 列名使用中文，顺序记录在新测试及交接清单中。
- GET /api/analytics/inventory-provision?location_id=&part_id= 和 GET /api/export/inventory-provision.csv。按修复后的 aging 获取全部状态、全部零件的当前正结余入库层；ID 参数规则同上，其他参数返回 400。默认固定比例为：0–90 天 0%，91–180 天 10%，181–365 天 30%，超过 365 天 50%。合法未来日期按 0 天、0% 处理并保留异常标记。
- 计提 items 按零件汇总，含 book_amount、按已知账面金额加权的名义比例 weighted_provision_rate、provision_amount、net_realizable=book_amount−provision_amount，以及未知库龄数量/金额和缺成本数量；details 保留逐层依据。未知库龄按 0 计提且单列，缺成本明细金额 null 并从金额汇总中排除；空库列表为空、金额为 0、加权比例为 null。此为固定规则的管理建议值。
- 金额最小精度为万分之一元。库龄先对稳定顺序的原金额累计舍入，再将相邻累计值之差分配给明细；顺序为零件 ID、库位 ID、批次、库存 ID、较新入库层优先。库龄 details/by_batch/by_location/by_part/items/totals 全部累加同一整数 amount_units，未知库龄金额单列。计提按稳定身份顺序累计舍入，零件与总计只累加整数；响应同时提供金额整数单位，便于精确对账，避免客户端浮点加法误差。
- 新分析及 CSV 全部只读，不调用库存同步、状态刷新、审计或流水写入；权限沿用现有公开报表，原写入及备份接口继续校验管理员会话。CSV 沿用 _csv_safe_cell、UTF-8 BOM、CRLF、固定文件名和既有下载响应头。

### r9 修复、兼容与工程决策

- 两条旧库回填路径只写 updated_at，无证据的 received_at 留空；按匹配零件和批次的最早入库/精确期初审计推断，否则 basis=unknown、age_days=null。重复启动不重新生成入库日期。合法未来入库日期夹为 0 天，默认 0-30 桶，future_received_date=true，前端展示异常数量。
- 单零件跨批次/库位聚合超过 int64 时保留每条 INTEGER 实物及原缓存，不截断、不转 REAL，不进行会溢出的过期合并。查询用 Python 精确聚合，返回 inventory_read_only/stock_exception/physical_quantity，概览附 inventory_exceptions，界面明确只读；业务增减库存和隔离状态转换均返回 409。新业务仍执行单零件 1000000000 上限。修复原明细后再次启动可恢复正常缓存与操作。
- 容量共用 _location_capacity_conn。正常入库严格拒绝超容并整单回滚；历史启动/恢复保留已存在实物是明确例外，统一写 legacy_capacity_warnings 并展示 legacy_over_capacity。该例外的专项测试名称包含 legacy_overcapacity_exception_preserves_physical_stock，原 r8 测试保持不变。
- 先查筛选范围内库存，仅日期缺口按相关零件和批次批取入库历史；完整日期不读历史。流转一次遍历同时累计完整性与月份；reports 批取最早入库日期。日期窗口使用 SQLite 内置 date(时间戳,'+8 hours') 表达式索引及同一表达式，支持纯日期、UTC 和显式偏移时间；不依赖连接注册自定义函数，普通 SQLite 完整性检查和旧脚本保持可用。
- 借出增加 limit（默认 100、1–500）和 offset（默认 0、0–1000000），前端同名参数；CSV 验证参数但完整导出。SQL 过滤 returned 和零余额，未知状态保留数量、标记 unknown_status 且不推测超期。金额使用实际未还借出切片 loan_items.unit_cost 原成本，缺切片、余额不符或缺成本单列。为兼容原有完整相等断言，旧 totals/top_parts 保持原结构，扩展金额、overdue_quantity/overdue_amount 和缺口计入 summary；by_bucket按未超期、1-30、31-60、60+、unknown五档返回完整数量和金额汇总，前端显示且不受分页裁剪；不改动旧测试。
- 下载绑定自身序号、自己的面板请求和数据版本；备份不绑定分析面板参数，只有实际创建下载才提示成功。版本或 epoch 变化后作废旧请求，并自动用最近成功参数重载；定时重载前若用户已改参数则放弃该次重载，避免覆盖用户输入。同版本刷新不重载。

新增回归在 tests/test_v511.py 和 tests/v511_preview.cjs，包含真实启动/恢复、金额守恒、边界日期、HTTP、CSV、权限及磁盘真实前端函数执行。本轮实跑新增 61 条，全量 Ran 394 tests in 17.077s、OK，rc=0。实测记录和完整测试名称见 HANDOFF 顶部与 tests/V511_CASES.md；旧版本测试数字为历史记录。

## v5.10.0 库龄与借出未还分析及 r8 修复（历史版本说明）

在「报表 → 库龄分析」填写逗号分隔的桶上界，可按库位 ID、零件 ID 筛选，选择按零件或按零件和库位分组。在「报表 → 借出未还与超期分析」设置借出天数阈值，查看当前未还量与超期分档。两个面板都有 CSV、空态、错误态和独立请求序号。

### 库龄分析

- GET /api/analytics/aging?buckets=30,60,90&location_id=&part_id= 和 GET /api/export/aging.csv 共用查询。可选 group_by=part（默认）或 location（按零件和库位）；空 ID 表示不筛选，非法 ID 返回 400，不存在的 ID 返回 404。读取包含停用零件、停用库位及全部状态的实物。
- buckets 接受 1 至 5 个严格递增正整数。默认桶为 0-30、31-60、61-90、90+，各有限桶包含上界，最后一桶严格大于 90，因此 30 属于首桶、31 属于第二桶、90 属于第三桶、91 属于末桶。
- 按剩余 receipt_layers 分开计算库龄及数量，basis=receipt_layer。缺少入库日期时采用匹配零件批次的最早入库或精确期初审计，basis=earliest_inbound_inferred。仍无日期时 basis=unknown，库龄为 null，数量另计 unknown_age_quantity，不参与平均库龄的分母。
- 金额使用库存明细 unit_cost，沿用现有四位小数金额口径。缺失或负成本的明细 amount=null，缺失数量单列，不计金额总额。部分成本已知时分组金额为已知部分合计，并明确返回 missing_cost_quantity；全组成本缺失时组金额为 null；空库总金额为 0。
- items 按已知金额降序、零件 ID 升序、库位 ID 升序稳定排列。details 返回各入库层的批次、库位、状态、数量、日期、来源、库龄、桶和金额，CSV 导出这些明细。加权平均库龄仅按日期已知的数量加权，分母为 0 返回 null。

### 借出未还与超期

- GET /api/analytics/loans-outstanding?overdue_days=30 和 GET /api/export/loans-outstanding.csv 共用查询，overdue_days 默认 30，接受 1 至 3650。
- 使用 loans.quantity − returned_quantity 计算剩余量，仅列剩余量大于 0 且状态非 returned 的记录。部分归还只统计未还量，查询不修改借出状态。
- 借出天数按业务日期减 loan_date，缺日期时回退 created_at。严格超过阈值才超期，超期天数为 max(0, 借出天数 − 阈值)。未超期、超期1-30天、31-60天、60天以上分别为 not_overdue、1-30、31-60、60+。此处分析长期借出持有量，与预计归还日催还看板独立。
- 返回明细 items、totals（笔数、未还数量、超期笔数）及按未还数量降序、零件 ID 升序的 top_parts，固定最多 10 项。无未还记录时列表为空、汇总为 0。所有新 GET 公开只读，写入权限沿用原规则。CSV 沿用安全单元格、UTF-8 BOM 和既有文件名格式。

### Plus r8 修复及兼容决策

- 示例载入使用正式期初入账路径，库存明细立即可见，容量冲突以 409 整单回滚。旧库启动回填仅恢复已有实物，不按新增业务拒绝；历史超容写入 meta 的 legacy_capacity_warnings，利用率逐库位返回 legacy_over_capacity，保留普通 over_capacity 标记。
- 继续存储 UTC 时间戳。business_date 将带时区时间戳转换到东八区，无时区旧时间戳按 UTC 兼容，纯日期保持原义。今日、入库分层、流水分析、期初审计、补货和旧报表窗口统一使用这一业务日期。
- 库存版本或 epoch 变化时清空分析内容、查询快照并作废在途请求，提示重新查询；同版本刷新保留结果。CSV 使用独立下载序号、查询序号及版本快照，在解析文件后再次检查，过期下载不会保存或提示成功。为兼容既有下载入口和断言，保留原固定文件名。
- 默认借出归还也检查原库位 active，停用时拒绝并提示选择新库位，整单回滚。
- 旧汇总没有批次明细时不强行分摊。追溯返回 unresolved_quantity、balance_discrepancy 和 history_complete，不再构造负期初事件；已知流水结余可能与当前量不同，差额被明确标记。正的历史期初仍保留 inferred 标记。呆滞分析无法确认历史的批次归 unresolved，合理持有量与超储量为 null，前端显示历史不完整。
- 新业务数量及单零件实物总量上限为 1000000000，FEFO 的纯查询需求量上限保持原值。超大旧库汇总使用 Python 整数累计，包括 SQLite 分组聚合使用的 ExactSum；全库实物量按 Python 分组统计。JSON 中超过 JavaScript 安全整数的旧值以十进制字符串传输，前端用 BigInt 格式化保留数字。
- 无新增表或列，新增 movements(part_id,created_at,id) 与 movements(created_at,id) 幂等索引。追溯用一次 JOIN 批取明细；分析取消不需要的排序并流式分组；库存流转分开累计历史完整性和查询展示月份，避免内存保存全历史。已验证查询计划使用复合索引，未做十万条规模压测。

全量实测 Ran 333 tests in 15.365s、OK，rc=0，新增 38 条测试，既有 295 条保持通过。真实 TCP 和桌面、手机布局未验证，HTTP 使用进程内字节流夹具。前端真实源码回归输出 r8 frontend OK、v5.10 frontend OK。测试名称清单与证据路径见 HANDOFF 顶部。

## v5.9.0 呆滞超储与库存流转趋势（历史版本说明）

在「报表 → 呆滞与超储分析」输入滞留天数和合理覆盖天数，按分类筛选零件批次并下载 CSV。在「报表 → 库存流转趋势」选择 1 至 24 个月，查看自然月入库、出库、其他净变化、期末结余、月均库存与周转天数。首次打开自动查询，也可提交表单重新查询。参数输入变化立即作废在途结果和导出地址，迟到成功或错误响应均不能覆盖新结果，CSV 使用最近成功查询的参数并导出全部分类。

### 呆滞与超储口径

- GET /api/analytics/slow-moving?days=90&cover_days=30，两个参数都接受 1 至 3650 的整数，默认分别为 90 和 30。GET /api/export/slow-moving.csv 接受相同参数、复用同一查询，文件名为 slow-moving.csv。
- 每行聚合一个零件和批次的当前全部状态实物，跨库位、序列号和效期合计，包含停用零件，数量为零的批次不列入。当前数量直接来自 stock_items，保持与 v5.8 全部状态实物口径一致。
- 需求消耗沿用 replenishment 的 outbound 口径，仅计出库方向明细。损耗、借出和调拨不计需求消耗。窗口从今天往前 N−1 天至今天，两端包含。合理持有量共用 _cover_quantity，等于 ceil(窗口出库量 × cover_days / days)，不加最低库存。零消耗对应合理持有量 0，超储量取 max(0, 当前结余 − 合理持有量)，跨零时截为 0。
- 最近出库日期作为滞留起点。无出库时采用最早入库或精确期初审计日期，缺少流水时回退到剩余入库层日期、零件创建日期。basis 分别为 last_outbound、earliest_inbound、initial_stock、receipt_layer、part_created，日期均缺失时为 unknown，滞留天数为 null。
- 决策及理由为先按滞留天数是否达到 days 分类，达到时历史从未出库归 dead，历史曾有出库归 slow。最近出库已经满 N 天与近 N 天内仍有出库无法同时成立，因此以历史出库区分 dead / slow，另行输出窗口消耗量。未达到滞留阈值时，超储量大于 0 归 overstock，否则归 normal。边界为大于等于 days，历史曾有出库的判断不另设主观数量阈值。
- 响应含 items、totals、as_of、start_date 和 formula。每行含 category、idle_days、last_outbound_date、quantity、reasonable_quantity、excess_quantity、outbound_qty、history_outbound_qty、basis 和 basis_date。空库返回 items=[]，四分类计数、数量与超储汇总均为 0。

### 库存流转口径

- GET /api/analytics/stock-flow?months=6，months 默认 6、范围 1 至 24，包含当前月并按自然月升序返回。GET /api/export/stock-flow.csv 接受同参数，文件名为 stock-flow.csv。
- 入库数量包含 inbound、return 的入方向，出库数量包含 outbound、loss、loan 的出方向。transfer、adjustment、reversal、精确期初审计 initial_stock 和未知类型归「其他」，净变化全部按 movement_items 的 in / out 符号计入。内部调拨分别统计出入明细，其净变化为 0。状态转换不改变实物，数量流转不重复累计。
- 旧汇总缺少明细时只推导已知类型方向，调拨按等量出入处理。未知类型有明细时计入其他数量、其他净变化及 unknown_kinds。未知类型没有方向时计入 other_quantity、unresolved_quantity，并令 history_complete=false，禁止猜测其符号。无效日期或未来流水也计入响应顶层 unresolved_quantity，避免静默漏算。
- net_change = inbound_quantity − outbound_quantity + other_net_quantity。最后一行期末等于当前全部状态实物，从后往前逐月减去净变化得到期初与期末，历史缺口以 opening_residual 显式返回。缺失月份数量活动补 0、has_data=false，已知库存余额正常结转。
- 月均采用 (期初 + 期末) / 2 的端点均值，沿用已有 analytics 的均值算法，单位为数量。周转天数为月均库存 × period_days / 出库数量，完整月份用自然月天数，当前月用已过天数。出库为 0、月均为 0、余额为负或历史缺失时周转天数为 null，历史缺失或负余额时月均也为 null。返回空值不伪造周转活动。
- 无 schema 变更。新 GET 和 CSV 均公开只读，沿用现有读取权限、400 中文错误及 CSV 安全单元格函数。未知、空值和重复查询参数返回 400，CSV 为 UTF-8 BOM，列首为月份或编码等身份字段。

本版新增 39 条回归，使用临时 SQLite 和既有 HTTP 夹具，旧测试文件保持原样。全量实测 Ran 295 tests in 14.572s、OK，rc=0，无失败、错误或跳过。测试名称清单记录在 HANDOFF 顶部。本机 HTTP 使用进程内字节流，真实 TCP 与浏览器布局未验证。

## v5.8.0 库位容量、利用率与批次追溯

在「库存 → 库位利用率」查看每个库位的容量、全部状态实物数量、利用率、接近满载和超容标记，并可下载 CSV。容量表单留空表示不限制，填写时接受 1 至 1000000000 的整数。修改容量后点击保存，查询面板也可手动刷新。利用率达到 90% 标为接近满载，数量严格大于容量才标为超容。数量按本库位统计，包含 available、quarantine、expired 状态及停用零件的实物，不含子库位。不同零件的数量直接合计，容量的单位由仓库统一约定。

在「报表 → 批次 / 序列号追溯」选择零件和查询方式，输入批次或序列号，查看期初库存、入库、调拨转出与转入、出库、损耗、盘点与冲销、借还及状态转换。每行显示数量变化、累计结余、单号、库位和单位成本。查询不会扣库存，也不会刷新过期状态。

- POST /api/locations 和 PUT /api/locations/{id} 新增 capacity 字段。JSON null 表示不限制，整数范围为 1 至 1000000000，字符串、布尔、小数和越界值返回 400。新建未传时默认 null，修改未传时保留原值。列表和树接口均返回 capacity。容量降低到现有数量以下仍可保存，用于识别既有超容。
- 超容新增返回 409 及中文 error，复用现有冲突错误格式。校验覆盖期初库存、入库、批量入库、调拨转入、盘盈、盘点冲销补回、CSV 库存调整及借出归还。库存、流水、审计、版本和幂等记录在同一事务中回滚。CSV 容量冲突会回滚整份文件，其他 CSV 行错误仍沿用原有逐行处理。
- 出库、借出、移出和纯状态转换不新增实物，既有超容时仍可操作。容量为 null 时保持原有行为。
- GET /api/analytics/location-utilization 不接受查询参数，返回 items、unlimited_locations、totals。每行含 capacity、quantity、utilization（比例）、utilization_pct（百分比）、over_capacity、near_capacity。无容量时两个利用率字段均为 null。统计包含已停用库位，避免遗留实物遗漏。
- GET /api/export/location-utilization.csv 共用相同口径，不接受查询参数，文件名为 location-utilization.csv，UTF-8 BOM，沿用已有 CSV 公式注入防护。
- GET /api/parts/{id}/trace?batch=X 或 ?serial=Y 只能指定其中一个非空参数且不能重复。未知参数、两者同时出现或空值返回 400，不存在的零件返回 404，空结果返回 200 和 items=[]。接口可查停用零件的历史。
- 追溯 items 包含时间、流水 ID、单号、类型、方向、来源和目标库位、批次、序列号、效期、数量变化、累计结余与单位成本。调拨拆成转出和转入两行，状态转换数量变化为 0，当前数量包含所有状态。流水严格按时间、流水 ID 和明细顺序排列，审计用版本定位到同秒已发生流水之后。
- v5.8 起，期初库存和状态变更在现有审计中保存精确维度。旧库原先缺少的明细无法还原，接口通过 history_complete=false 标示，opening_balance 明确标为推导结转，opening_quantity 为当前实物减已记流水净变化，禁止将其当作原始业务流水。前端会提示历史不完整。
- 新增查询与现有只读报表采用相同访问权限，容量设置沿用现有库位写接口权限。locations.capacity 在启动和旧备份恢复时幂等迁移，不改变既有库存状态枚举和成本算法。

v5.8 全量实测 Ran 256 tests in 13.372s、OK，退出码 0。新增 33 条临时库回归及真实 app.js 的 Node 事件测试，既有 223 条测试保持通过。真实 TCP 和桌面、手机浏览器布局未验证，本机 HTTP 夹具使用进程内字节流。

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
