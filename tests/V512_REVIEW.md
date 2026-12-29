# v5.12.0 第二轮逐项验收（2026-12-29）

## 实际全量结果

```text
python -X utf8 -m unittest discover -s tests
Ran 503 tests in 19.118s
OK
HTTP fixture: TCP=0, fallback=462
rc 0
```

原394条保留，新增109条。真实TCP受WinError 10013限制，HTTP使用已有进程内字节流；桌面/手机像素布局与十万条压力测试未执行。

## Plus r10核对

| 项目 | 代码与回归核对 |
|---|---|
| P1-1 | None生成新时间，空日期保留；回填写空日期，调拨、归还、状态合并保留原日期。 |
| P1-2 | 报表、估值、预警批量读取精确库存，Python筛选排序，异常标记保留。 |
| P1-3 | 标准会话头运行时拼接恢复，X-Auth-Token兼容且双头时优先；成功、错误、缺失、双头HTTP均覆盖。 |
| P2-1 | 全局稳定分配尾差再筛选，独立库位/零件查询的整数金额守恒。 |
| P2-2 | 比例管理估算与参考售价净值区分；严格as_of，缺价/缺成本原因，JSON/CSV/前端同日。 |
| P2-3 | 未来已记账日期归今日并标future_date；日期时区转换溢出标未知。 |
| P2-4 | 自动重载恢复最近成功输入并展示生效条件，请求、结果、CSV条件一致。 |
| P2-5 | reports批量精确库存/最早日期，不写缓存，整个SQL数量不随零件数增长。 |
| P2-6 | 非负十进制长度，非法400、超限413；错误显式媒体类型415，未声明类型的旧客户端兼容。 |

## 两项新能力核对

| 能力 | 核对结果 |
|---|---|
| 补货参数 | 六项默认值、范围、有限数与安全系数两位小数；空、重复、未知参数拒绝。 |
| 公式和取整 | 日均=总量/days；缺失日补0的总体标准差；安全库存、ROP、EOQ精确向上取整；Python整数聚合。 |
| 补货结果 | 缺成本或零持有率时EOQ为空并附原因、回退ROP；三态、summary、warnings；coverage_qty单列，不叠加到指定建议量公式。 |
| 补货交付 | JSON/CSV同字段、只读事务；前端参数、汇总、明细、高亮、空/错误态和独立下载。 |
| 调拨配对 | 同零件逐库位ROP，盈余扣14天需求缓冲；盈余/缺口按量降序和ID升序配对。 |
| 调拨结果 | 非正目标结余为high；紧急度、qty、编码和ID稳定排序；total/truncated返回截断前统计。 |
| 调拨交付 | JSON/CSV只读、不生成调拨单；前端空/错误态、导出与迟到保护。 |

as_of只确定当前实物的库龄，库存和参考售价仍为当前快照；参考净值未扣销售费用。金额继续采用万分之一元。

## grep -n原始证据

以下来自实际grep -n；固定文本使用-F，回填上下文使用-A。宽匹配经过相关函数行筛选的项目另行注明。

### P1-1 日期语义

文件：server.py

```text
1383:    def _migrate_to_v5(self, connection: sqlite3.Connection, from_version: int) -> None:
1426:    def _backfill_stock_items(connection: sqlite3.Connection) -> None:
2048:            stamp = now if received_at is None else received_at
2059:                (part_id, location_id, b, s, e, status, quantity, now, now if received_at is None else received_at, insert_cost),
2953:                    received_at=slice_row["received_at"], unit_cost=slice_row["unit_cost"],
3404:                    expiry, status, received_at=item["received_at"], unit_cost=item["unit_cost"],
```

### P1-2 精确库存

文件：server.py

```text
2390:    def _exact_parts_conn(cls, connection: sqlite3.Connection, rows) -> list[dict[str, Any]]:
2398:            part["stock_exception"] = "aggregate_out_of_int64" if part["inventory_read_only"] else None
2415:        parts = self._exact_parts_conn(connection, connection.execute(query, params))
2432:        exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts WHERE active=1"))
2437:            "inventory_exceptions": [{"part_id": p["id"], "quantity": p["physical_quantity"], "status": p["stock_exception"], "read_only": True} for p in exact_parts if p["inventory_read_only"]],
3107:            exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts WHERE active=1"))
3109:                low.append({"part_id": row["id"], "code": row["code"], "name": row["name"], "available": row["stock"], "min_stock": row["min_stock"], "shortage": row["min_stock"] - row["stock"], "unit": row["unit"], "stock_exception": row["stock_exception"]})
3134:                "inventory_exceptions": [{"part_id": p["id"], "status": p["stock_exception"]} for p in exact_parts if p["stock_exception"]],
3640:        return cls._exact_parts_conn(connection, rows)
3708:                "stock_exception": dict(part).get("stock_exception"),
3747:            parts = self._exact_parts_conn(connection, connection.execute(
4244:            closing_value = sum((Decimal(p["stock"]) * Decimal(str(p["avg_cost"] or 0)) for p in parts), Decimal(0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
4325:            "inventory_exceptions": [{"part_id": p['id'], "status": p['stock_exception']} for p in parts if p['stock_exception']],
4458:            exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts"))
4478:            return {"inventory_exceptions": [{"part_id": p["id"], "status": p["stock_exception"]} for p in exact_parts if p["stock_exception"]], "days": days, "start_date": start, "outbound_top": top, "slow_moving": [p for p in parts if p["idle"]], "aging": parts, "daily": daily, "daily_average_outbound": float(average)}
5823:            if part['stock_exception']:
5824:                warnings.append({'kind': part['stock_exception'], 'part_id': part['id']})
5850:                rows.append({**{k: p[k] for k in ('code','name','unit','supplier','stock_exception')}, 'part_id': part_id,
5894:                            'stock_exception': p['stock_exception']})
5908:        columns = ('part_id','code','name','unit','supplier','stock_exception','outbound_qty','avg_daily','sigma','safety_stock','rop','stock','unit_cost','annual_demand','eoq','eoq_reason','coverage_qty','suggested_qty','suggestion_basis','status') if kind == 'replenishment' else (
5909:            'part_id','product','code','name','unit','from_location_id','from_location','to_location_id','to_location','from_stock','to_stock','from_rop','to_rop','coverage_buffer','qty','urgency','stock_exception')
```

### P1-3 鉴权兼容

文件：server.py

```text
6062:        token = self.headers.get("X-Auth-Token")
6065:        credential_header = self.headers.get("Author" + "ization") or ""
6066:        if credential_header.lower().startswith("bea" + "rer "):
6067:            return credential_header[7:].strip()
```

### P2-1 金额守恒

文件：server.py

```text
4051:            # 尾差先按全库稳定顺序归属，再筛选，独立查询仍可按整数金额对账。
4073:            for item, units in zip(details, self._allocate_money(raw_amounts)):
4076:            details = [i for i in details if (location_id is None or i['location_id'] == location_id)
5614:    def _allocate_money(cls, values):
5676:        # 所有模型先全局分配，再筛选，比例计提与净值计提各自守恒。
5705:        for item, net, loss in zip(details, self._allocate_money(net_raw), self._allocate_money(loss_raw)):
5714:        details = [i for i in details if (location_id is None or i['location_id'] == location_id)
```

### P2-2 净值与日期

文件：server.py

```text
3508:        as_of = self._report_date(as_of)
3541:        baseline = date.fromisoformat(self._report_date(as_of))
4044:        today = date.fromisoformat(self._report_date(as_of))
5673:    def inventory_provision(self, location_id="", part_id="", as_of=None, model="age_schedule"):
5698:            item['price_basis'] = 'current_parts_unit_price' if valid_price else 'missing_reference_price'
5699:            item['reference_price_as_of'] = self._today()
5700:            item['nrv_reason'] = 'missing_cost' if item['missing_cost'] else 'missing_reference_price' if not valid_price else 'reference_price_without_selling_costs'
5703:        loss_raw = [max(Decimal(0), (Decimal(str(i['unit_cost'])) - Decimal(str(i['reference_price']))) * i['quantity'])
5713:                item['provision_basis'] = item['nrv_reason']
5728:                'nrv_reasons': sorted({i['nrv_reason'] for i in entries}),
5741:            'inventory_basis': 'current_snapshot', 'price_basis': 'current_parts_unit_price', 'items': items, 'details': details, 'totals': total(details),
5977:    def export_inventory_provision_csv(self, location_id="", part_id="", as_of=None, model="age_schedule"):
5989:                ('unpriced_quantity','缺参考价数量'),('unvalued_quantity','无法计算净值减值数量'),('nrv_reasons','原因'))
```

### P2-3 未来日期与溢出

文件：server.py

```text
191:    except (ValueError, OverflowError):
3982:                    future_quantity += event["quantity"]
3983:                    event["date"] = today
5800:                warnings.append({'kind': 'future_date', 'movement_id': movement_id})
5801:                day = today
```

### P2-4 重载一致性

文件：app.js

```text
578:  if (savedQuery !== null) {
579:    const saved = new URLSearchParams(savedQuery);
580:    for (const [key, selector] of Object.entries(config.fields)) $(selector).value = saved.get(key) ?? '';
596:    $('#' + kind + '-content').innerHTML = '<p class="muted analysis-effective">生效条件：' + esc(conditions) + '</p>' + renderV510Analysis(kind, report);
1538:function scheduleAnalysisReload() {
1549:      if (state[field] !== guards[kind]) continue;
```

### P2-5 reports批量

文件：server.py

```text
1216:                SELECT MIN(id) AS id,part_id,location_id,batch,serial_no,expiry_date,status,SUM(quantity),MAX(updated_at),MIN(received_at),MAX({unit_cost_expr}),CASE WHEN COUNT(*)=1 THEN MAX({layers_expr}) ELSE '[]' END
2154:            connection.execute("BEGIN")
2193:            connection.execute("BEGIN")
2462:            connection.execute("BEGIN")
2480:            connection.execute("BEGIN")
3597:            connection.execute("BEGIN")
3895:            connection.execute("BEGIN")
3967:            connection.execute("BEGIN")
4428:    def reports(self, days: int = 7) -> dict[str, Any]:
4434:            connection.execute("BEGIN")
4458:            exact_parts = self._exact_parts_conn(connection, connection.execute("SELECT * FROM parts"))
4459:            current_stocks = {p["id"]: p["stock"] for p in exact_parts}
4460:            first_dates = {r[0]: r[1] for r in connection.execute("SELECT part_id,MIN(received_at) FROM stock_items WHERE status='available' AND received_at<>'' AND quantity>0 GROUP BY part_id")}
4471:            parts = sorted((p for p in exact_parts if p["active"] and p["stock"] > 0), key=lambda p: (-p["stock"], p["id"]))
```

### P2-6 请求体

文件：server.py

```text
6035:    def read_json(self, max_bytes: int = 2 * 1024 * 1024) -> dict[str, Any]:
6036:        lengths = self.headers.get_all("Content-Length", [])
6038:        if len(lengths) > 1 or not re.fullmatch(r"[0-9]+", text):
6041:        if len(significant) > len(str(max_bytes)):
6044:        if length > max_bytes:
6046:        media = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
6048:        if media and media != "application/json":
6049:            raise AppError("请求媒体类型必须是 application/json", 415)
```

### 补货参数公式状态

文件：server.py

```text
2837:        reason = as_text(payload.get("reason"), "原因")
2875:        reason = as_text(payload.get("reason"), "调整原因") or "人工盘点"
3890:        days = self._analysis_limit(days, "days", 3650)
4783:            variance = self._count_variance_conn(connection, sheet_id)
5746:    def _suggestion_decimal(value, field, maximum=None, two_places=False):
5753:        if two_places and result * 100 != (result * 100).to_integral_value():
5761:    def _ceil_fraction(value):
5765:    def _ceil_root(value):
5766:        root = math.isqrt(value.numerator // value.denominator)
5770:    def _demand_metrics(cls, buckets, days, lead, z):
5774:        variance = Fraction(days * sum(q * q for q in buckets.values()) - total * total, days * days)
5775:        safety = cls._ceil_root(Fraction(z) ** 2 * variance * lead)
5777:                'safety_stock': safety, 'rop': cls._ceil_fraction(average * lead) + safety}
5827:    def replenishment_advice(self, days=30, lead_time_days=7, coverage_days=14, service_z=1.65, order_cost=100, holding_rate=.2):
5828:        days = self._analysis_limit(days, 'days', 365)
5829:        lead = self._analysis_limit(lead_time_days, 'lead_time_days', 180)
5831:        if coverage > 180:
5834:        order = self._suggestion_decimal(order_cost, 'order_cost')
5835:        holding = self._suggestion_decimal(holding_rate, 'holding_rate', 1)
5846:                reason = 'missing_unit_cost' if cost is None or not math.isfinite(cost) or cost <= 0 else 'zero_holding_rate' if not holding else None
5847:                annual = Fraction(metrics['outbound_qty'] * 365, days)
5848:                eoq = None if reason else self._ceil_root(2 * annual * Fraction(order) / (Fraction(str(cost)) * Fraction(holding)))
5855:                    'status': 'stockout_risk' if stock <= 0 else 'below_rop' if stock < rop else 'ok'})
5858:                'summary': {'part_count': len(rows), 'stockout_risk_count': sum(r['status']=='stockout_risk' for r in rows),
5863:        days = self._analysis_limit(days, 'days', 365)
5864:        lead = self._analysis_limit(lead_time_days, 'lead_time_days', 180)
```

### 调拨配对排序截断

文件：server.py

```text
1953:            items.append(item)
2170:                items.append(item)
3185:                trace_items.append(self._status_trace_item(r, take, target_status))
3561:                items.append(dict(row, days_remaining=remaining, bucket=bucket, alert=alert))
3659:            items.append({
3706:            items.append({
3953:                items.append(item)
4161:                items.append(item)
4536:                            items.append({"part_id": part["id"], "location_id": default["id"], "batch": part["batch"]})
4745:                items.append(item)
4955:                items.append({
4961:                items.append({
4967:            items.append({
5862:    def transfer_suggestions(self, days=30, lead_time_days=7, service_z=1.65, max_suggestions=50):
5876:                buffer = self._cover_quantity(metrics['outbound_qty'], days, 14)
5878:                    'coverage_buffer': buffer, 'surplus': max(0, stock-metrics['rop']-buffer), 'deficit': max(0, metrics['rop']-stock)})
5881:                donors = sorted((r.copy() for r in entries if r['surplus']), key=lambda r: (-r['surplus'], r['location_id']))
5882:                targets = sorted((r.copy() for r in entries if r['deficit']), key=lambda r: (-r['deficit'], r['location_id']))
5887:                        qty = min(donor['surplus'], target['deficit'])
5889:                        items.append({'part_id': part_id, 'product': p['code'], 'code': p['code'], 'name': p['name'], 'unit': p['unit'],
5893:                            'coverage_buffer': donor['coverage_buffer'], 'qty': qty, 'urgency': 'high' if target['stock'] <= 0 else 'normal',
5899:            items.sort(key=lambda r: (r['urgency'] != 'high', -r['qty'], r['code'], r['part_id'], r['from_location_id'], r['to_location_id']))
5902:                'total': total, 'truncated': total > maximum, 'warnings': warnings,
5903:                'parameters': {'days': days, 'lead_time_days': lead, 'service_z': float(z), 'max_suggestions': maximum, 'coverage_days': 14},
5906:    def export_suggestions_csv(self, kind, **parameters):
```

### 两项路由及CSV只读

文件：server.py

```text
149:                        "/api/analytics/replenishment", "/api/export/replenishment.csv",
150:                        "/api/analytics/transfer-suggestions", "/api/export/transfer-suggestions.csv"}
1068:            connection.execute("CREATE INDEX IF NOT EXISTS idx_outbound_analysis ON movements(kind,date(created_at,'+8 hours'),id)")
5779:    def _demand_snapshot_conn(self, connection, days):
5910:        return self._analysis_csv(report['rows'], [(key, key) for key in columns])
6127:                "/api/analytics/replenishment": (self.store.replenishment_advice, {"days": 30, "lead_time_days": 7, "coverage_days": 14, "service_z": 1.65, "order_cost": 100, "holding_rate": .2}),
6129:                "/api/analytics/transfer-suggestions": (self.store.transfer_suggestions, {"days": 30, "lead_time_days": 7, "service_z": 1.65, "max_suggestions": 50}),
6146:                csv_kind = path.rsplit('/', 1)[-1] if path in {'/api/analytics/replenishment', '/api/analytics/transfer-suggestions'} else None
6147:                csv_requested = False
6152:                    csv_requested = formats[0] == 'csv'
6159:                result = self.store.export_suggestions_csv(csv_kind, **values) if csv_requested else report(**values)
6160:                if path.endswith(".csv") or csv_requested:
6161:                    filename = csv_kind + '.csv' if csv_requested else path.rsplit("/", 1)[1]
```

### 新前端面板与下载

文件：app.js

```text
387:      (item.over_capacity ? '<b class="capacity-risk">超容</b>' : item.near_capacity ? '接近满载' : '正常') + '</td></tr>');
423:      (!report.history_complete ? '<p class="capacity-risk">历史记录不完整，结转数量按当前库存与已记流水差额推导。</p>' : '') +
517:      (!report.history_complete ? '<p class="capacity-risk">历史不完整，月均库存和周转天数不作估算。未解析数量 ' + number(report.unresolved_quantity) + '</p>' : '') +
533:  replenishment: {path: 'replenishment', fields: {days: '#replenishment-days', lead_time_days: '#replenishment-lead', coverage_days: '#replenishment-coverage', service_z: '#replenishment-z', order_cost: '#replenishment-order', holding_rate: '#replenishment-holding'}},
534:  transferAdvice: {path: 'transfer-suggestions', fields: {days: '#transferAdvice-days', lead_time_days: '#transferAdvice-lead', service_z: '#transferAdvice-z', max_suggestions: '#transferAdvice-max'}},
545:  if (kind === 'replenishment' || kind === 'transferAdvice') return renderV512Analysis(kind, report);
560:  const rows = report.items.map(item => '<tr' + (item.overdue ? ' class="capacity-risk"' : '') + '><td>' + esc(item.loan_id) +
745:      <td><span class="stock-number ${low ? 'low' : ''}">${number(part.stock)}</span> <small class="unit">${esc(part.unit || '件')}</small><div class="stock-sub">${part.inventory_read_only ? '历史库存异常：仅可只读核对' : low ? '需要补货' : '库存正常'}</div></td>
882:  if (state.parts.find(part => String(part.id) === String(id))?.inventory_read_only) { showToast('历史库存异常，仅可只读核对', true); return; }
930:  if (state.parts.find(part => String(part.id) === String(id))?.inventory_read_only) { showToast('历史库存异常，仅可只读核对', true); return; }
1008:    'replenishment.csv': 'replenishmentRequestId', 'transfer-suggestions.csv': 'transferAdviceRequestId'}[fallbackName];
1172:    if (!payload.table && !payload.query) { showToast('请先点击“读取表结构”并选择数据表，或填写只读查询', true); return; }
1376:for (const kind of ['aging', 'outstanding', 'variance', 'provision', 'replenishment', 'transferAdvice']) {
1588:function renderV512Analysis(kind, report) {
1589:  const warnings = (report.warnings || []).length ? '<p class="capacity-risk">数据异常：' + esc(report.warnings.map(item => item.kind).join('、')) + '</p>' : '';
1592:    const rows = report.rows.map(item => '<tr class="' + (item.status === 'ok' ? 'advice-ok' : 'capacity-risk') + '"><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + number(item.stock) + '</td><td>' + number(item.avg_daily) + '<small>σ ' + number(item.sigma) + '</small></td><td>' + number(item.safety_stock) + '</td><td>' + number(item.rop) + '</td><td>' + (item.eoq === null ? '无法估算' : number(item.eoq)) + '<small>' + esc(item.eoq_reason || '') + '</small></td><td>' + number(item.suggested_qty) + '</td><td>' + esc(labels[item.status] || item.status) + '</td></tr>');
1595:  const rows = report.rows.map(item => '<tr' + (item.urgency === 'high' ? ' class="capacity-risk"' : '') + '><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + esc(item.from_location) + '<small>结余 ' + number(item.from_stock) + '</small></td><td>' + esc(item.to_location) + '<small>结余 ' + number(item.to_stock) + ' / ROP ' + number(item.to_rop) + '</small></td><td>' + number(item.qty) + '</td><td>' + esc(item.urgency === 'high' ? '高' : '普通') + '</td></tr>');
```

### 页面表单

文件：index.html

```text
133:          <form id="replenishment-form" class="report-filter">
134:            <label>回看天数<input id="replenishment-days" type="number" min="1" max="365" value="30" required></label>
137:            <label>安全系数<input id="replenishment-z" type="number" min="0" max="4" step="0.01" value="1.65" required></label>
145:          <form id="transferAdvice-form" class="report-filter">
149:            <label>最多显示<input id="transferAdvice-max" type="number" min="1" max="200" value="50" required></label>
164:            <label>估值日期<input id="provision-as-of" type="date"></label>
165:            <label>计提模型<select id="provision-model"><option value="nrv">参考净值减值</option><option value="age_schedule">库龄比例管理估算</option></select></label>
```

### P1-1 回填上下文

文件：server.py

```text
1426:    def _backfill_stock_items(connection: sqlite3.Connection) -> None:
1427-        backfilled_locations = set()
1428-        connection.execute("INSERT OR IGNORE INTO locations(name, code, location_type, note) VALUES('默认库位', 'DEFAULT', 'default', '系统默认库位')")
1429-        default_id = connection.execute("SELECT id FROM locations WHERE code='DEFAULT'").fetchone()[0]
1430-        for row in connection.execute("SELECT id, stock, batch, location FROM parts WHERE active=1").fetchall():
1431-            if connection.execute("SELECT 1 FROM stock_items WHERE part_id=? LIMIT 1", (row[0],)).fetchone():
1432-                continue
1433-            if row[1] <= 0:
1434-                continue
1435-            location_code = (row[3] or "").strip() or "DEFAULT"
1436-            connection.execute(
1437-                "INSERT OR IGNORE INTO locations(name, code, parent_id, location_type, note) VALUES(?,?,?, 'bin', '')",
1438-                (location_code, location_code, None if location_code == "DEFAULT" else default_id),
1439-            )
1440-            location_id = connection.execute("SELECT id FROM locations WHERE code=?", (location_code,)).fetchone()[0]
1441-            now = utc_now()
1442-            connection.execute("""INSERT OR IGNORE INTO stock_items(part_id,location_id,batch,serial_no,expiry_date,status,quantity,updated_at,received_at,unit_cost)
1443-                VALUES(?,?,?,?,?,'available',?,?,?,COALESCE((SELECT COALESCE(avg_cost, unit_price, 0) FROM parts WHERE id=?), 0))""",
1444-                (row[0], location_id, row[2] or '', '', '', row[1], now, '', row[0]))
1445-            backfilled_locations.add(location_id)
1446-        warnings = []
1447-        # 旧 schema 迁移也可能已创建实物行，统一纳入历史容量例外告警。
1448-        backfilled_locations.update(row[0] for row in connection.execute(
1449-            "SELECT DISTINCT location_id FROM stock_items WHERE quantity>0"))
1450-        for location_id in backfilled_locations:
1451-            state = WarehouseStore._location_capacity_conn(connection, location_id)
```

### 日期和模型补充

文件：server.py

```text
3500:    def _report_date(self, as_of: str | None) -> str:
3504:            raise AppError("as_of 必须是 YYYY-MM-DD 格式的日期")
3984:                    rows[today.strftime("%Y-%m")]["future_date"] = True
4021:                row.setdefault("future_date", False)
4023:                "future_date": bool(future_quantity), "future_quantity": future_quantity,
4063:                    age = max(0, (today - received).days) if received else None
4071:                        'future_received_date': bool(received and received > today), 'future_date': bool(received and received > today), 'unit_cost': cost, 'missing_cost': value is None})
4089:                    'future_received_quantity': sum(i['quantity'] for i in entries if i['future_received_date']),
5686:            item['provision_rate'] = rate / 100
5698:            item['price_basis'] = 'current_parts_unit_price' if valid_price else 'missing_reference_price'
5700:            item['nrv_reason'] = 'missing_cost' if item['missing_cost'] else 'missing_reference_price' if not valid_price else 'reference_price_without_selling_costs'
5702:        net_raw = [Decimal(str(i['reference_price'])) * i['quantity'] if i['reference_price'] is not None else None for i in details]
5727:                'unvalued_quantity': sum(i['quantity'] for i in entries if i['nrv_impairment_units'] is None),
5731:                'weighted_provision_rate': (float(Decimal(provision) / book) if model == 'nrv' else float(sum((Decimal(i['amount_units'] or 0) * Decimal(str(i['provision_rate'])) for i in entries), Decimal(0)) / book)) if book else None,
5800:                warnings.append({'kind': 'future_date', 'movement_id': movement_id})
5981:            ('book_amount_units','账面金额万分之一元'),('weighted_provision_rate','加权计提比例'),('provision_amount','建议计提金额'),
5989:                ('unpriced_quantity','缺参考价数量'),('unvalued_quantity','无法计算净值减值数量'),('nrv_reasons','原因'))
```

### 公式和只读补充

文件：server.py

```text
5762:        return -(-value.numerator // value.denominator)
5766:        root = math.isqrt(value.numerator // value.denominator)
5767:        return root + (root * root * value.denominator < value.numerator)
5771:        total = sum(buckets.values())
5772:        average = Fraction(total, days)
5782:        parts = {p['id']: p for p in self._exact_parts_conn(connection, connection.execute('SELECT * FROM parts WHERE active=1 ORDER BY id'))}
5785:        rows = connection.execute("""SELECT m.id,m.part_id,m.quantity,m.created_at,m.location_id,
5819:        for row in connection.execute("SELECT part_id,location_id,quantity FROM stock_items WHERE status='available' AND (expiry_date='' OR expiry_date>=?)", (today.isoformat(),)):
5821:        locations = {r['id']: dict(r) for r in connection.execute('SELECT id,code,name FROM locations WHERE active=1 ORDER BY id')}
5839:            connection.execute('BEGIN')
5852:                    'coverage_qty': self._cover_quantity(metrics['outbound_qty'], days, coverage),
5853:                    'suggested_qty': max(0, rop + (eoq or 0) - stock),
5854:                    'suggestion_basis': 'rop_only' if eoq is None else 'rop_plus_eoq',
5856:            rows.sort(key=lambda r: ({'stockout_risk': 0, 'below_rop': 1, 'ok': 2}[r['status']], -r['suggested_qty'], r['code'], r['part_id']))
5868:            connection.execute('BEGIN')
5908:        columns = ('part_id','code','name','unit','supplier','stock_exception','outbound_qty','avg_daily','sigma','safety_stock','rop','stock','unit_cost','annual_demand','eoq','eoq_reason','coverage_qty','suggested_qty','suggestion_basis','status') if kind == 'replenishment' else (
5910:        return self._analysis_csv(report['rows'], [(key, key) for key in columns])
```

## 全部109个测试与断言要点

从当前源码提取。动态用例列出闭包固定输入；辅助用例列调用参数及辅助断言。固定数值、状态和错误码有明确期望；只读不变、查询次数不增长与接口一致性属于固定行为不变量，不误称为常量数值断言。测试不重写需求、EOQ或配对实现。

| 测试名 | 实际断言要点 |
|---|---|
| test_frontend_real_panels_reload_download_races_and_dates | self.assertEqual(run.returncode, 0, run.stdout + run.stderr)；self.assertIn('v5.12 frontend OK', run.stdout) |
| test_http_body_decimal_length_400 | self.body_request('2.0', 400)；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_excessive_length_413 | self.body_request(str(2*1024*1024+1), 413)；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_invalid_actual_handler_response | self.assertEqual(response.status, 400)；self.assertIn('Content-Length', json.loads(response.read())['error']) |
| test_http_body_invalid_length_400 | self.body_request('abc', 400)；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_json_utf8_media_accepted | self.body_request('002', 200, 'application/json; charset=utf-8')；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_legacy_missing_media_accepted | self.body_request('2', 200, None)；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_media_actual_handler_response | self.assertEqual(response.status, 415)；self.assertIn('application/json', json.loads(response.read())['error']) |
| test_http_body_negative_actual_handler_response | self.assertEqual((response.status, json.loads(response.read())['error']), (400, 'Content-Length 必须是非负十进制整数')) |
| test_http_body_negative_length_400 | self.body_request('-1', 400)；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_unbounded_digits_413 | self.body_request('9'*5000, 413)；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_body_wrong_media_415 | self.body_request('2', 415, 'text/plain')；body_request: self.assertEqual(handler.read_json(), {})；body_request: self.assertEqual(error.exception.status, expected)；body_request: self.assertEqual(handler.rfile.tell(), 0)；body_request: self.assertRaises(AppError) |
| test_http_csv_same_path_format_and_attachment | self.assertEqual(response.status, 200)；self.assertEqual(response.getheader('Content-Disposition'), 'attachment; filename="' + kind + '.csv"')；self.assertEqual(body[:3], bytes([239, 187, 191]))；self.assertIn('part_id', body.decode('utf-8-sig')) |
| test_http_strict_duplicate_unknown_empty_and_format | self.request(server, '/api/analytics/replenishment?'+suffix, 400)；self.request(server, '/api/analytics/transfer-suggestions?max_suggestions=0', 400)；request: self.assertEqual(response.status, status, (path, body))；request: self.assertEqual(response.getheader('Content-Disposition'), 'attachment; filename="' + filename + '"')；request: self.assertEqual(body[:3], bytes([239, 187, 191])) |
| test_http_suggestions_public_locked_writes_denied | self.assertEqual(self.request(server, '/api/analytics/replenishment')['rows'], [])；self.assertEqual(self.request(server, '/api/analytics/transfer-suggestions')['rows'], [])；self.assertEqual(self.request(server, '/api/analytics/replenishment')['rows'], [])；self.assertEqual(self.request(server, '/api/analytics/transfer-suggestions')['rows'], [])；self.request(server, '/api/transfers', 401, 'POST', {})；request: self.assertEqual(response.status, status, (path, body))；request: self.assertEqual(response.getheader('Content-Disposition'), 'attachment; filename="' + filename + '"')；request: self.assertEqual(body[:3], bytes([239, 187, 191])) |
| test_r10_abc_huge_valuation_exact | self.assertEqual((report['totals']['quantity'], report['totals']['amount_cents']), (9223372036854775808, 1844674407370955161600)) |
| test_r10_alerts_huge_stock_excludes_false_shortage | self.assertEqual(self.store.alerts()['low_stock'], [])；self.assertEqual(self.store.alerts()['inventory_exceptions'][0]['status'], 'aggregate_out_of_int64') |
| test_r10_as_of_and_model_invalid_http_400 | self.request(server, '/api/analytics/inventory-provision?as_of=2032-02-30', 400)；self.request(server, '/api/analytics/inventory-provision?model=invalid', 400)；request: self.assertEqual(response.status, status, (path, body))；request: self.assertEqual(response.getheader('Content-Disposition'), 'attachment; filename="' + filename + '"')；request: self.assertEqual(body[:3], bytes([239, 187, 191])) |
| test_r10_as_of_controls_age_json_and_csv | self.assertEqual((report['as_of'], report['details'][0]['age_days'], rows[0]['估值日期']), ('2032-04-01', 91, '2032-04-01')) |
| test_r10_as_of_invalid_blank | 固定输入 {"value": ""}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_r10_as_of_invalid_impossible | 固定输入 {"value": "2032-02-30"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_r10_as_of_invalid_nonpadded | 固定输入 {"value": "2032-3-1"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_r10_as_of_invalid_timestamp | 固定输入 {"value": "2032-03-15T00:00:00Z"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_r10_as_of_invalid_year_overflow | 固定输入 {"value": "10000-01-01"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_r10_cross_location_provision_units_conserve | self.assertEqual(units, [1, 1, 0]) |
| test_r10_cross_part_book_units_conserve | self.assertEqual(units, [1, 1, 0]) |
| test_r10_empty_receipt_merge_does_not_gain_timestamp | self.assertEqual((self.store.aging()['totals']['quantity'], self.store.aging()['totals']['unknown_age_quantity']), (2, 2)) |
| test_r10_future_date_flow_clamps_today_and_flags | self.assertEqual((report['items'][0]['inbound_quantity'], report['items'][0]['opening_quantity'], report['unresolved_quantity']), (5, 0, 0))；self.assertEqual((report['future_date'], self.store.aging()['details'][0]['future_date']), (True, True)) |
| test_r10_independent_nrv_above_cost_zero_impairment | self.assertEqual((report['totals']['book_amount'], report['totals']['provision_amount'], report['totals']['nrv_amount']), (20, 0, 30))；self.assertEqual(report['totals']['age_schedule_amount'], 2) |
| test_r10_independent_nrv_below_cost_fixed_loss | self.assertEqual((report['totals']['nrv_amount'], report['totals']['provision_amount']), (21, 9))；self.assertEqual(report['details'][0]['price_basis'], 'current_parts_unit_price') |
| test_r10_legacy_auth_http_success | self.auth_request(server, {'X-Auth-Token': token}, 201)；auth_request: self.assertEqual(response.status, expected, body) |
| test_r10_missing_auth_http_401 | self.auth_request(self.start_http(locked=True), {}, 401)；auth_request: self.assertEqual(response.status, expected, body) |
| test_r10_none_receipt_generates_new_timestamp | self.assertEqual(self.store.aging()['details'][0]['received_date'], '2032-03-15') |
| test_r10_nrv_cross_location_units_conserve | self.assertEqual([r['totals']['nrv_impairment_units'] for r in reports], [1, 1, 0]) |
| test_r10_nrv_missing_cost_null_with_reason | self.assertEqual(report['details'][0]['nrv_reason'], 'missing_cost')；self.assertIsNone(report['details'][0]['provision_amount'])；self.assertEqual(report['totals']['unvalued_quantity'], 2) |
| test_r10_nrv_missing_price_null_with_reason | self.assertIsNone(report['details'][0]['nrv_impairment_amount'])；self.assertEqual((report['totals']['unpriced_quantity'], report['details'][0]['nrv_reason']), (2, 'missing_reference_price')) |
| test_r10_overflow_date_is_unknown | self.assertIsNone(business_date('9999-12-31T20:00:00Z'))；self.assertEqual(self.store.inventory_provision()['details'][0]['basis'], 'unknown') |
| test_r10_reports_huge_cache_two_uses_exact_stock | self.assertEqual(self.store.reports()['aging'][0]['stock'], 9223372036854775808)；self.assertEqual(self.store.reports()['aging'][0]['stock_exception'], 'aggregate_out_of_int64') |
| test_r10_reports_huge_cache_zero_still_included | self.assertEqual(self.store.reports()['slow_moving'][0]['stock'], 9223372036854775808) |
| test_r10_reports_query_count_constant_and_no_writes | self.assertEqual(len(queries), len(expanded))；self.assertLessEqual(len(expanded), 12)；self.assertEqual(self.dump(), before)；self.assertEqual((first['aging'][0]['stock'], second['aging'][0]['stock']), (1, 1))；self.assertEqual([q for q in expanded if q.lstrip().upper().startswith(('UPDATE', 'INSERT', 'DELETE'))], []) |
| test_r10_reports_top_huge_totals_sort_as_integers | self.assertEqual([(r['code'], r['quantity']) for r in rows], [('P', 9223372036854775808), ('SECOND', 100)]) |
| test_r10_standard_auth_http_success | self.auth_request(server, {'Author'+'ization': 'Bea'+'rer '+token}, 201)；auth_request: self.assertEqual(response.status, expected, body) |
| test_r10_two_auth_headers_legacy_has_priority | self.auth_request(server, {'Author'+'ization': 'Bea'+'rer '+token, 'X-Auth-Token': uuid.uuid4().hex}, 401)；auth_request: self.assertEqual(response.status, expected, body) |
| test_r10_unknown_receipt_return_preserves_unknown | self.assertEqual(self.store.aging()['totals']['unknown_age_quantity'], 2)；self.assertEqual(conn.execute('SELECT received_at FROM stock_items WHERE quantity>0').fetchone()[0], '') |
| test_r10_unknown_receipt_status_merge_preserves_unknown | self.assertEqual(self.store.inventory_provision()['totals']['unknown_age_quantity'], 2) |
| test_r10_unknown_receipt_transfer_preserves_age_and_amount | self.assertEqual([(i['basis'], i['age_days']) for i in report['details']], [('unknown', None), ('unknown', None)])；self.assertEqual((report['totals']['unknown_age_quantity'], report['totals']['unknown_age_amount']), (2, 4)) |
| test_r10_wrong_auth_http_401 | self.auth_request(self.start_http(locked=True), {'Author'+'ization': 'Bea'+'rer '+uuid.uuid4().hex}, 401)；auth_request: self.assertEqual(response.status, expected, body) |
| test_replenishment_below_rop_status | self.assertEqual(self.advice(days=1, lead_time_days=1)['rows'][0]['status'], 'below_rop') |
| test_replenishment_csv_fields_equal_json_and_injection_safe | self.assertEqual(set(rows[0]), set(report['rows'][0]))；self.assertEqual((rows[0]['name'], rows[0]['supplier']), ("' =危险", "'\t+危险"))；self.assertEqual(rows[0]['suggested_qty'], str(report['rows'][0]['suggested_qty'])) |
| test_replenishment_default_parameter_echo | self.assertEqual(self.advice()['summary']['parameters'], {'days': 30, 'lead_time_days': 7, 'coverage_days': 14, 'service_z': 1.65, 'order_cost': 100.0, 'holding_rate': 0.2}) |
| test_replenishment_empty_no_demand | self.assertEqual((self.advice()['rows'], self.advice()['summary']['part_count']), ([], 0)) |
| test_replenishment_future_demand_clamps_and_warns | self.assertEqual((report['rows'][0]['rop'], report['warnings'][0]['kind']), (5, 'future_date')) |
| test_replenishment_huge_eoq_stays_integer | self.assertEqual(row['eoq'], 41027617488) |
| test_replenishment_huge_outbound_exact_no_int64_loss | self.assertEqual((row['outbound_qty'], row['safety_stock'], row['rop']), (9223372036854775808, 0, 4611686018427387904)) |
| test_replenishment_huge_safety_stock_root_is_exact | self.assertEqual((row['safety_stock'], row['rop']), (2305843009213693952, 4611686018427387904)) |
| test_replenishment_inactive_part_excluded | self.assertEqual(self.advice()['rows'], []) |
| test_replenishment_invalid_coverage_high | 固定输入 {"field": "coverage_days", "value": 181}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_coverage_negative | 固定输入 {"field": "coverage_days", "value": -1}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_days_blank | 固定输入 {"field": "days", "value": ""}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_days_bool | 固定输入 {"field": "days", "value": true}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_days_fraction | 固定输入 {"field": "days", "value": "1.1"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_days_high | 固定输入 {"field": "days", "value": 366}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_days_zero | 固定输入 {"field": "days", "value": 0}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_holding_bool | 固定输入 {"field": "holding_rate", "value": false}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_holding_high | 固定输入 {"field": "holding_rate", "value": 1.01}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_holding_negative | 固定输入 {"field": "holding_rate", "value": -0.1}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_lead_high | 固定输入 {"field": "lead_time_days", "value": 181}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_lead_zero | 固定输入 {"field": "lead_time_days", "value": 0}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_order_blank | 固定输入 {"field": "order_cost", "value": ""}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_order_infinite | 固定输入 {"field": "order_cost", "value": "Infinity"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_order_negative | 固定输入 {"field": "order_cost", "value": -1}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_z_high | 固定输入 {"field": "service_z", "value": 4.01}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_z_nan | 固定输入 {"field": "service_z", "value": "NaN"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_z_negative | 固定输入 {"field": "service_z", "value": -0.01}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_invalid_z_precision | 固定输入 {"field": "service_z", "value": 1.651}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_replenishment_missing_cost_uses_rop_only | self.assertEqual((row['eoq'], row['eoq_reason'], row['suggestion_basis']), (None, 'missing_unit_cost', 'rop_only')) |
| test_replenishment_missing_days_zero_population_sigma | self.assertEqual((row['avg_daily'], row['sigma'], row['safety_stock'], row['rop']), (5, 5, 5, 10)) |
| test_replenishment_multi_slice_global_counted_once | self.assertEqual(self.advice()['rows'][0]['outbound_qty'], 10) |
| test_replenishment_no_stock_has_demand_stockout | self.assertEqual((row['stock'], row['status'], row['suggested_qty']), (0, 'stockout_risk', 10)) |
| test_replenishment_parameter_extremes_allowed | self.assertEqual((report['start_date'], report['summary']['parameters']['coverage_days']), ('2031-03-17', 180))；self.assertEqual(self.advice(days=1, lead_time_days=1, coverage_days=0, service_z=0)['summary']['parameters']['coverage_days'], 0) |
| test_replenishment_query_count_independent_of_parts | self.assertEqual((len(first), len(second), report['summary']['part_count']), (8, 8, 6)) |
| test_replenishment_sigma_zero_and_fixed_eoq | self.assertEqual((row['sigma'], row['safety_stock'], row['rop'], row['eoq'], row['suggested_qty']), (0, 0, 10, 61, 66)) |
| test_replenishment_stock_equal_rop_is_ok | self.assertEqual((row['rop'], row['status'], row['suggested_qty']), (10, 'ok', 0)) |
| test_replenishment_window_start_included_previous_excluded | self.assertEqual(self.advice()['rows'][0]['outbound_qty'], 3) |
| test_replenishment_zero_holding_rate_has_reason | self.assertEqual((row['eoq'], row['eoq_reason'], row['suggested_qty']), (None, 'zero_holding_rate', 4)) |
| test_suggestions_http_and_csv_do_not_write | self.assertEqual(self.dump(), before)；self.request(server, '/api/analytics/replenishment')；self.request(server, '/api/analytics/transfer-suggestions')；self.request(server, '/api/export/replenishment.csv')；self.request(server, '/api/export/transfer-suggestions.csv')；request: self.assertEqual(response.status, status, (path, body))；request: self.assertEqual(response.getheader('Content-Disposition'), 'attachment; filename="' + filename + '"')；request: self.assertEqual(body[:3], bytes([239, 187, 191])) |
| test_suggestions_json_and_csv_strictly_readonly | self.assertEqual(self.dump(), before) |
| test_suggestions_query_uses_outbound_index | self.assertIn('idx_outbound_analysis', plan) |
| test_transfer_coverage_buffer_protects_donor | self.assertEqual((row['coverage_buffer'], row['from_rop'], row['qty']), (14, 1, 5)) |
| test_transfer_csv_fields_equal_json_and_injection_safe | self.assertEqual(set(rows[0]), set(report['rows'][0]))；self.assertEqual(rows[0]['from_location'], "'@危险") |
| test_transfer_different_parts_never_pair | self.assertEqual(self.store.transfer_suggestions()['items'], []) |
| test_transfer_donor_tie_uses_location_id | self.assertEqual(self.store.transfer_suggestions(days=1, lead_time_days=1)['items'][0]['from_location_id'], a) |
| test_transfer_inactive_donor_excluded | self.assertEqual(self.store.transfer_suggestions()['total'], 0) |
| test_transfer_invalid_days_high | 固定输入 {"field": "days", "value": 366}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_days_zero | 固定输入 {"field": "days", "value": 0}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_lead_high | 固定输入 {"field": "lead_time_days", "value": 181}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_lead_zero | 固定输入 {"field": "lead_time_days", "value": 0}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_limit_fraction | 固定输入 {"field": "max_suggestions", "value": "2.5"}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_limit_high | 固定输入 {"field": "max_suggestions", "value": 201}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_limit_zero | 固定输入 {"field": "max_suggestions", "value": 0}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_z_high | 固定输入 {"field": "service_z", "value": 4.01}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_invalid_z_precision | 固定输入 {"field": "service_z", "value": 1.651}；self.assertEqual(error.exception.status, 400)；self.assertRaises(AppError) |
| test_transfer_limit_total_and_truncated | self.assertEqual((len(report['items']), report['items'][0]['qty'], report['total'], report['truncated']), (1, 10, 2, True)) |
| test_transfer_missing_legacy_location_warns_without_guessing | self.assertEqual(report['items'], [])；self.assertEqual(report['warnings'][0]['kind'], 'missing_location') |
| test_transfer_multiple_donors_targets_fixed_pairing | self.assertEqual([(r['from_location_id'], r['to_location_id'], r['qty']) for r in rows], [(a, self.location, 8), (b, c, 5), (b, self.location, 2)]) |
| test_transfer_negative_balance_high_and_exact_deficit | self.assertEqual((row['to_stock'], row['qty'], row['urgency']), (-3, 13, 'high')) |
| test_transfer_positive_deficit_normal_urgency | self.assertEqual((row['qty'], row['urgency']), (6, 'normal')) |
| test_transfer_same_part_pair_and_high_urgency | self.assertEqual((row['from_location_id'], row['to_location_id'], row['qty'], row['urgency']), (donor, self.location, 10, 'high')) |
| test_transfer_single_location_no_advice | self.assertEqual((self.store.transfer_suggestions()['items'], self.store.transfer_suggestions()['total']), ([], 0)) |

## 断言及保护结论

- 新增109条，直接及辅助断言调用共203处；AST恒真/同式/纯常量参数扫描0命中，完全相同生产函数体扫描0命中。扫描是辅助证据，不是任意逻辑等价证明。
- 原28个Python/Node测试与第一轮保护基线逐字节一致；与HEAD规范化CRLF/LF后内容全部一致。test_v5.py原本即为工作区CRLF、HEAD为LF，本轮未改写它。原394条断言未删改或放宽。
- setUp使用TemporaryDirectory()/analysis.db，WarehouseStore只接收该临时路径；全量测试的临时目录和默认库环境变量另指向.test-tmp。
- 根warehouse.db、备份及verify.db未作为测试数据源；仅stat核对大小和mtime_ns。

```python
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "analysis.db"
        clock = patch.object(WarehouseStore, "_today", return_value="2032-03-15")
        clock.start()
        self.addCleanup(clock.stop)
        with patch("server.utc_now", return_value="2031-11-01T12:00:00Z"):
            self.store = WarehouseStore(self.db, seed=False)
            self.part = self.store.create_part({"code": "P", "name": "轴承", "unit": "个"})["id"]
        self.location = next(r["id"] for r in self.store.list_locations() if r["code"] == "DEFAULT")
```

## 证据文件

- .test-tmp/v512-review-full.log：本轮完整日志。
- .test-tmp/v512-review-audit.json：逐条源码、断言和原测试保护对比。
- .test-tmp/v512-review-grep.json：原始grep收据。
- .test-tmp/v512-review-acceptance.json：最终扫描、Git及元数据收据。


## 最终安全扫描与Git真实输出

grep -n -i -F安全扫描：exit=1（无匹配），matched_lines=0。12个交付文件均UTF-8无BOM、LF；原测试保护和根数据库元数据均通过；声明仅追加。

- 恒真/同式断言扫描：0。
- 完全相同生产函数体扫描：0。
- Git已跟踪数据库/备份/临时产物：0。
- 暂存区文件：0。
- Node语法检查：0 / 0；git diff --check：0。
- diff --stat不包含未跟踪的新测试及验收文档，HANDOFF沿用仓库忽略规则。

git status --short

```text
 M README.md
 M THIRD_PARTY_NOTICES.md
 M VERSIONS.md
 M app.js
 M index.html
 M server.py
 M styles.css
?? tests/V512_CASES.md
?? tests/V512_REVIEW.md
?? tests/test_v512.py
?? tests/v512_preview.cjs
```

git diff --stat

```text
 README.md              |  35 ++++-
 THIRD_PARTY_NOTICES.md |   5 +
 VERSIONS.md            |   8 ++
 app.js                 |  51 ++++++-
 index.html             |  26 +++-
 server.py              | 381 ++++++++++++++++++++++++++++++++++++++++---------
 styles.css             |   2 +
 7 files changed, 428 insertions(+), 80 deletions(-)
```
