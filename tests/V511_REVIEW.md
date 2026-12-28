# v5.11.0 第二轮验收证据

本文件记录当前磁盘实现、真实命令输出与全部新增测试的实际断言。

## 逐项核对

- P1-1：两条真实启动回填均保留空入库日期；缺日期匹配流水推断，仍未知返回unknown/null；有真实启动与二次启动回归。
  实现位置：server.py:1379 _migrate_to_v5；server.py:1422 _backfill_stock_items；server.py:5634 _aging_origins_conn；server.py:4037 aging。
- P1-2：缓存写回显式检查int64，实物整数明细保留；Python精确聚合和异常状态；增减及状态转换均拒绝异常库存；启动、看板、恢复、修复后可写均有固定断言。
  实现位置：server.py:1817 _sync_part_stock_only_conn；server.py:2385 _exact_parts_conn；server.py:2379 _assert_stock_writable_conn；server.py:3143 release_quarantine。
- P1-3：未知库龄金额/缺成本数量单列；统一万分之一元整数单位；稳定累计舍入分配尾差，明细/批次/库位/零件/总计守恒。
  实现位置：server.py:5611 _allocate_money；server.py:4037 aging。
- P2-1：容量计算共用；正常新增超容返回409整单回滚；历史启动/恢复保留已有实物并记录例外告警。
  实现位置：server.py:2138 _location_capacity_conn；server.py:2132 _check_location_capacity_conn；server.py:1422 _backfill_stock_items。
- P2-2：版本变化按最近成功参数自动重载，用户输入可取消待重载；下载仅绑定自身面板，备份检查实际返回值；真实app.js VM覆盖乱序和下载。
- P2-3：完整日期不查历史；缺口只按相关零件批次批取；内置日期表达式索引兼容普通SQLite连接；stock_flow单遍；借出SQL排除已还；reports最早日期批取。
  实现位置：server.py:5634 _aging_origins_conn；server.py:3965 stock_flow；server.py:4119 loans_outstanding；server.py:4428 reports。
- P2-4：借出原切片成本估值，未知成本单列；summary含超期数量/金额，by_bucket五档汇总并在前端展示；分页有上限，CSV全量且保留JSON明细字段。
  实现位置：server.py:4119 loans_outstanding；server.py:4199 export_loans_outstanding_csv。
- P2-5：合法未来入库日期夹为0，默认0-30桶，保留future_received_date并在前端展示异常数量。
  实现位置：server.py:4037 aging。
- v5.11盘点：理论量使用盘点创建快照；东八区日期含两端；差异率理论0为null；历史金额缺口单列；准确率零分母null；零件稳定排序；新查询及CSV只读。
  实现位置：server.py:5703 count_variance_report；server.py:5760 export_count_variance_csv；server.py:5625 _analysis_filters_conn。
- v5.11计提：复用aging当前正结余实物；四档0/10/30/50%；未知库龄0计提且单列，缺成本不计金额；加权比例零分母null；整数单位保证明细与零件总计守恒。
  实现位置：server.py:5670 inventory_provision；server.py:5768 export_inventory_provision_csv；server.py:5611 _allocate_money。
- CSV及权限：复用公式注入防护（含前导空白和制表符）、UTF-8 BOM、CRLF、固定文件名；公开只读报表和原管理员写权限保持。
  实现位置：server.py:5752 _analysis_csv；server.py:5180 _csv_safe_cell。

## 本轮补修

- 先新增状态转换回归，真实失败：AppError not raised，Ran 1 test，FAILED (failures=1)，rc 1；日志 .test-tmp/v511-review-red.log。随后在状态转换入口写入前复用只读异常检查，回归及全量通过。
- 增加by_bucket数量与金额分档汇总及前端展示。固定1/2/3/4件、单价2元分别进入未超期、1-30、31-60、60+档，数量10、超期9、金额20、超期金额18；分页不裁剪汇总。

## grep -n 真实输出

来源：.test-tmp/v511-review-r9-grep.log

    1062:            connection.execute("CREATE INDEX IF NOT EXISTS idx_movements_business_date ON movements(date(created_at,'+8 hours'),part_id,id)")
    1100:                if 0 <= new_stock < 2**63 and new_stock != int(row[1] or 0):
    1417:                    VALUES(?,?,?,?,?,'available',?,?,?)""", (row[0], default_id, row[2] or '', '', '', row[1], now, ''))
    1440:                (row[0], location_id, row[2] or '', '', '', row[1], now, '', row[0]))
    1447:            state = WarehouseStore._location_capacity_conn(connection, location_id)
    1825:        if 0 <= stock < 2**63:
    2027:            self._check_location_capacity_conn(connection, location_id, quantity)
    2132:    def _check_location_capacity_conn(connection: sqlite3.Connection, location_id: int, added: int) -> None:
    2133:        state = WarehouseStore._location_capacity_conn(connection, location_id, added)
    2138:    def _location_capacity_conn(connection: sqlite3.Connection, location_id: int, added: int = 0) -> dict[str, Any]:
    2392:            part["inventory_read_only"] = physical.get(part["id"], 0) >= 2**63
    2393:            part["stock_exception"] = "aggregate_out_of_int64" if part["inventory_read_only"] else None
    2444:            "inventory_exceptions": [{"part_id": p["id"], "quantity": p["physical_quantity"], "status": p["stock_exception"], "read_only": True} for p in exact_parts if p["inventory_read_only"]],
    4063:                        received, basis = origins.get((row['part_id'], row['batch'])), 'earliest_inbound_inferred'
    4064:                    age = max(0, (today - received).days) if received else None
    4072:                        'future_received_date': bool(received and received > today), 'unit_cost': cost, 'missing_cost': value is None})
    4075:                item['amount_units'] = units
    4080:                units = sum(i['amount_units'] or 0 for i in entries)
    4084:                    'amount_units': units, 'amount': units / 10000 if qty > missing or not qty else None,
    4086:                    'unknown_age_amount': sum(i['amount_units'] or 0 for i in unknown) / 10000,
    4088:                    'future_received_quantity': sum(i['quantity'] for i in entries if i['future_received_date']),
    4112:            totals['amount'] = totals['amount_units'] / 10000
    4113:            items.sort(key=lambda i: (-i['amount_units'], i['part_id'], i['location_id'] or 0))
    4114:            details.sort(key=lambda i: (-(i['amount_units'] or 0), i['part_id'], i['location_id'], i['batch'], i['stock_item_id'], i['layer_index']))
    4132:                WHERE lo.status<>'returned' AND lo.quantity>lo.returned_quantity ORDER BY lo.id,i.id''')
    4150:                units = self._amount_units(raw)
    4157:                    'amount_units': units, 'amount': units/10000 if remaining>missing else None,
    4168:                'amount': sum(i['amount_units'] for i in items)/10000,
    4169:                'overdue_amount': sum(i['amount_units'] for i in items if i['overdue'])/10000,
    4174:            by_bucket = []
    4177:                amount_units = sum(item['amount_units'] for item in entries)
    4178:                overdue_units = sum(item['amount_units'] for item in entries if item['overdue'])
    4179:                by_bucket.append({'bucket': key, 'count': len(entries),
    4181:                    'amount_units': amount_units, 'amount': amount_units / 10000,
    4183:                    'overdue_amount_units': overdue_units, 'overdue_amount': overdue_units / 10000,
    4186:                'totals': totals, 'summary': summary, 'by_bucket': by_bucket, 'limit': limit, 'offset': offset, 'has_more': offset+limit<len(items),
    4206:            ('cost_basis','成本依据'),('amount_units','未还金额万分之一元')))
    5607:    def _amount_units(value):
    5611:    def _allocate_money(cls, values):
    5619:            rounded = cls._amount_units(cumulative)
    5679:            raw.append(Decimal(item['amount_units']) / 10000 * Decimal(rate) / 100 if item['amount_units'] is not None else None)
    5683:            item['net_realizable'] = (item['amount_units'] - units) / 10000 if units is not None else None
    5685:            book = sum(i['amount_units'] or 0 for i in entries)
    5688:                'book_amount_units': book, 'provision_amount': provision / 10000, 'provision_amount_units': provision,
    5690:                'weighted_provision_rate': float(sum((Decimal(i['amount_units'] or 0) * Decimal(str(i['provision_rate'])) for i in entries), Decimal(0)) / book) if book else None,
    5692:                'unknown_age_amount': sum(i['amount_units'] or 0 for i in entries if i['age_days'] is None) / 10000,
    5698:        items.sort(key=lambda i: (-i['provision_amount_units'],i['part_id']))
    5725:                units = self._amount_units(abs(row['amount'])) if not missing else None
    5732:                    'amount': units / 10000 if units is not None else None, 'amount_units': units,
    5736:                gain = sum(i['amount_units'] or 0 for i in entries if i['difference'] > 0)
    5737:                loss = sum(i['amount_units'] or 0 for i in entries if i['difference'] < 0)
    5741:                    'net_amount_units': gain-loss, 'equal_lines': sum(i['difference'] == 0 for i in entries),
    5748:            by_part.sort(key=lambda i: (-abs(i['net_amount_units']),i['part_id']))
    5766:            ('unit_cost','单位成本'),('amount','差异金额'),('net_amount','净差异金额'),('missing_cost','成本缺失'),('cost_basis','成本依据'),('amount_units','差异金额万分之一元')))
    5771:            ('book_amount_units','账面金额万分之一元'),('weighted_provision_rate','加权计提比例'),('provision_amount','建议计提金额'),
    5772:            ('provision_amount_units','计提金额万分之一元'),('net_realizable','净可变现估值'),('unknown_age_quantity','未知库龄数量'),
    5773:            ('unknown_age_amount','未知库龄金额'),('missing_cost_quantity','缺成本数量')))

来源：.test-tmp/v511-review-grep.log

    146:                        "/api/analytics/count-variance", "/api/export/count-variance.csv",
    147:                        "/api/analytics/inventory-provision", "/api/export/inventory-provision.csv"}
    2179:            writer.writerow(map(self._csv_safe_cell, [item["code"], item["name"], item["capacity"], item["quantity"],
    4196:            writer.writerow(map(self._csv_safe_cell, [item[k] for k in ("code", "name", "batch", "location_code", "status", "quantity", "received_date", "basis", "age_days", "bucket", "unit_cost", "amount", "missing_cost")]))
    4214:            writer.writerow(map(self._csv_safe_cell, [item[k] for k in ("code", "name", "batch", "category", "idle_days", "last_outbound_date", "quantity", "reasonable_quantity", "excess_quantity", "basis")]))
    4224:            writer.writerow(map(self._csv_safe_cell, values + [",".join(item["unknown_kinds"]), item["unresolved_quantity"]]))
    4252:                rate = 0.0
    5180:    def _csv_safe_cell(value: Any) -> Any:
    5199:            writer.writerow(map(self._csv_safe_cell, [
    5215:            writer.writerow(map(self._csv_safe_cell, [
    5676:            rate = 0 if age is None or age <= 90 else 10 if age <= 180 else 30 if age <= 365 else 50
    5687:            return {'quantity': sum(i['quantity'] for i in entries), 'book_amount': book / 10000,
    5688:                'book_amount_units': book, 'provision_amount': provision / 10000, 'provision_amount_units': provision,
    5690:                'weighted_provision_rate': float(sum((Decimal(i['amount_units'] or 0) * Decimal(str(i['provision_rate'])) for i in entries), Decimal(0)) / book) if book else None,
    5698:        items.sort(key=lambda i: (-i['provision_amount_units'],i['part_id']))
    5723:                difference = row['counted_quantity'] - row['book_quantity']
    5730:                    'difference_rate': difference / row['book_quantity'] if row['book_quantity'] else None,
    5731:                    'classification': 'gain' if difference > 0 else 'loss' if difference < 0 else 'equal',
    5741:                    'net_amount_units': gain-loss, 'equal_lines': sum(i['difference'] == 0 for i in entries),
    5742:                    'accuracy': sum(i['difference'] == 0 for i in entries) / len(entries) if entries else None,
    5748:            by_part.sort(key=lambda i: (-abs(i['net_amount_units']),i['part_id']))
    5752:    def _analysis_csv(self, items, columns):
    5757:            writer.writerow(self._csv_safe_cell(item.get(key)) for key, _ in columns)
    5765:            ('counted_quantity','实盘数量'),('difference','差异数量'),('difference_rate','差异率'),('classification','分类'),
    5771:            ('book_amount_units','账面金额万分之一元'),('weighted_provision_rate','加权计提比例'),('provision_amount','建议计提金额'),
    5772:            ('provision_amount_units','计提金额万分之一元'),('net_realizable','净可变现估值'),('unknown_age_quantity','未知库龄数量'),
    5899:                "/api/analytics/count-variance": (self.store.count_variance_report, {"from": "", "to": "", "location_id": "", "part_id": ""}),
    5900:                "/api/export/count-variance.csv": (self.store.export_count_variance_csv, {"from": "", "to": "", "location_id": "", "part_id": ""}),
    5901:                "/api/analytics/inventory-provision": (self.store.inventory_provision, {"location_id": "", "part_id": ""}),
    5902:                "/api/export/inventory-provision.csv": (self.store.export_inventory_provision_csv, {"location_id": "", "part_id": ""}),
    36:  lastAnalysisQueries: {},
    154:  if (dataChanged) scheduleAnalysisReload();
    485:    state.lastAnalysisQueries.slow = query;
    515:    state.lastAnalysisQueries.flow = query;
    555:  const bucketRows = (report.by_bucket || []).map(item => '<tr><td>' + esc(labels[item.bucket] || item.bucket) +
    561:      (bucketRows.length ? batchTable('借出数量与金额分档', ['分档', '未还量', '已知金额', '超期数量', '超期已知金额', '缺成本数量'], bucketRows) : '');
    577:    state.lastAnalysisQueries[kind] = query;
    702:  const current = select.value;
    984:  const owner = {'slow-moving.csv': 'slowMovingRequestId', 'stock-flow.csv': 'stockFlowRequestId',
    988:  const current = () => state.downloadRequestIds[fallbackName] === id && snapshot ===
    1471:$('#backup-db').addEventListener('click', async () => { try { if (await downloadFile('/api/backup.db', 'warehouse-backup.db')) showToast('备份文件已开始下载'); } catch (error) { showToast(error.message, true); } });
    1514:function scheduleAnalysisReload() {
    1517:  const saved = {...state.lastAnalysisQueries};
    1532:function renderV511Analysis(kind, report) {

## 全部新增测试名与断言要点

最终静态核验：原有26个测试文件哈希全部相等，61条新增测试包含127处断言调用点；常量断言、同式断言、与生产函数完全相同的测试体命中均为0。根数据库及备份文件名、大小和修改时间一致，NOTICES前缀完整保留；12个交付文件UTF-8无BOM及LF，禁用字面量命中0，两个Node语法检查rc 0。完整收据：.test-tmp/v511-review-acceptance.json。

真实临时库JSON/CSV明细字段集合核对：盘点26/26、计提14/14、借出21/21，缺列与额外列均为空；完整记录：.test-tmp/v511-review-fields.json。只对照同一查询结果与导出列定义，不另造业务实现。

共61条。setUp复用既有V510/V59临时库夹具：TemporaryDirectory内analysis.db，固定业务日2032-03-15。辅助count/age_stock/loan通过正式接口建立数据；旧库异常场景只在该临时库直接构造。前端用Node VM执行磁盘真实app.js，不复制渲染或请求实现。

以下逐条摘录当前测试中的实际断言表达式；固定期望、空值、数据库快照和查询计划断言均指向运行结果。

### test_r9_real_startup_backfill_unknown_age_and_idempotent

tests/test_v511.py:64；断言调用点4个。

    self.assertEqual((row['basis'], row['age_days'], row['received_date']), ('unknown', None, None))
    self.assertEqual((first['totals']['unknown_age_quantity'], first['totals']['unknown_age_amount']), (128, 256))
    self.assertEqual(self.store.aging(), first)
    self.assertEqual(conn.execute('SELECT received_at FROM stock_items').fetchone()[0], '')

### test_r9_real_startup_infers_history_then_second_start_unchanged

tests/test_v511.py:77；断言调用点2个。

    self.assertEqual((report['details'][0]['basis'], report['details'][0]['age_days']), ('earliest_inbound_inferred', 91))
    self.assertEqual(self.store.aging(), report)

### test_r9_old_schema_migration_does_not_invent_receipt_date

tests/test_v511.py:88；断言调用点4个。

    self.assertEqual((report['details'][0]['basis'], report['details'][0]['age_days']), ('unknown', None))
    self.assertEqual(report['totals']['unknown_age_amount'], 14)
    self.assertTrue(self.store.location_utilization()['items'][0]['legacy_over_capacity'])
    self.assertEqual(self.store.aging(), report)

### test_r9_same_part_two_locations_over_int64_startup_and_queries

tests/test_v511.py:101；断言调用点6个。

    self.assertEqual(report['summary']['total_stock'], 9223372036854775808)
    self.assertEqual(report['parts'][0]['stock'], 9223372036854775808)
    self.assertEqual(report['summary']['inventory_exceptions'][0]['status'], 'aggregate_out_of_int64')
    self.assertEqual(self.store.summary()['total_stock'], 2 ** 63)
    self.assertEqual(conn.execute('SELECT typeof(stock) FROM parts WHERE id=?', (self.part,)).fetchone()[0], 'integer')
    self.assertEqual([r[0] for r in conn.execute('SELECT quantity FROM stock_items ORDER BY id')], [2 ** 62, 2 ** 62])

### test_r9_same_part_huge_restore_and_second_start

tests/test_v511.py:113；断言调用点2个。

    self.assertEqual(self.store.list_parts()[0]['physical_quantity'], 2 ** 63)
    self.assertTrue(self.store.list_parts()[0]['inventory_read_only'])

### test_r9_over_int64_expired_merge_preserves_integer_details

tests/test_v511.py:121；断言调用点2个。

    self.assertEqual(rows, [(2 ** 62, 'integer', 'available'), (2 ** 62, 'integer', 'expired')])
    self.assertEqual(self.store.aging()['totals']['quantity'], 2 ** 63)

### test_r9_date_indexes_work_with_plain_sqlite_connection

tests/test_v511.py:131；断言调用点1个。

    self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

### test_r9_huge_business_write_rejected_without_partial_changes

tests/test_v511.py:140；断言调用点3个。

    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 409)
    self.assertEqual(self.dump(), before)

### test_r9_repaired_huge_details_restore_writable_cache

tests/test_v511.py:149；断言调用点3个。

    self.assertEqual(self.store.list_parts()[0]['stock'], 4)
    self.assertFalse(self.store.list_parts()[0]['inventory_read_only'])
    self.assertEqual(self.store.list_parts()[0]['stock'], 5)

### test_r9_new_business_still_rejects_part_limit

tests/test_v511.py:160；断言调用点3个。

    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 409)
    self.assertEqual(self.store.aging()['totals']['quantity'], 10 ** 9)

### test_r9_unknown_age_cost_and_missing_cost_separate

tests/test_v511.py:167；断言调用点1个。

    self.assertEqual((totals['unknown_age_quantity'], totals['unknown_age_amount'], totals['unknown_age_missing_cost_quantity']), (5, 6, 2))

### test_r9_rounding_fixed_conservation_all_groupings

tests/test_v511.py:178；断言调用点4个。

    self.assertEqual([r['amount'] for r in sorted(report['details'], key=lambda i: i['age_days'])], [1.0001, 1.0])
    self.assertEqual(report['totals']['amount'], 2.0001)
    self.assertEqual(sum((Decimal(str(i['amount'] or 0)) for i in report[field])), Decimal('2.0001'), field)
    self.assertEqual(sum((b['amount_units'] for b in report['items'][0]['buckets'])), 20001)

### test_r9_future_receipt_clamped_zero_with_flag

tests/test_v511.py:188；断言调用点1个。

    self.assertEqual((row['received_date'], row['age_days'], row['bucket'], row['future_received_date']), ('2032-03-16', 0, '0-30', True))

### test_r9_legacy_overcapacity_exception_preserves_physical_stock

tests/test_v511.py:193；断言调用点3个。

    self.assertEqual((row['quantity'], row['capacity'], row['legacy_over_capacity']), (128, 1, True))
    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 409)

### test_r9_dated_aging_never_reads_movement_history

tests/test_v511.py:204；断言调用点2个。

    self.assertEqual(report['totals']['quantity'], 1)
    self.assertEqual([q for q in queries if 'FROM movements' in q or 'FROM audit_logs' in q], [])

### test_r9_missing_aging_history_filtered_to_target_part

tests/test_v511.py:210；断言调用点3个。

    self.assertEqual(report['details'][0]['age_days'], 10)
    self.assertEqual(len(history), 1)
    self.assertIn('m.part_id IN (' + str(self.part) + ')', history[0])

### test_r9_business_date_expression_index_used

tests/test_v511.py:220；断言调用点2个。

    self.assertIn('idx_movements_business_date', str(plan))
    self.assertNotIn('SCAN movements', str(plan))

### test_r9_stock_flow_only_one_event_pass

tests/test_v511.py:226；断言调用点2个。

    self.assertEqual(report['items'][0]['closing_quantity'], 5)
    self.assertEqual(len([q for q in queries if 'FROM movements m' in q]), 1)

### test_r9_reports_bulk_earliest_dates

tests/test_v511.py:232；断言调用点3个。

    self.assertEqual(report['aging'][0]['earliest_inbound_at'], '2032-03-05T12:00:00Z')
    self.assertEqual(len([q for q in queries if 'MIN(received_at)' in q]), 1)
    self.assertIn('GROUP BY part_id', next((q for q in queries if 'MIN(received_at)' in q)))

### test_r9_loans_partial_overdue_quantity_and_original_slice_value

tests/test_v511.py:239；断言调用点2个。

    self.assertEqual((report['summary']['overdue_quantity'], report['summary']['overdue_amount']), (6, 120))
    self.assertEqual((report['items'][0]['amount'], report['items'][0]['cost_basis']), (120, 'loan_item_unit_cost'))

### test_r9_loans_missing_slices_cost_is_unknown

tests/test_v511.py:247；断言调用点2个。

    self.assertIsNone(report['items'][0]['amount'])
    self.assertEqual(report['summary']['overdue_missing_cost_quantity'], 3)

### test_r9_loans_unknown_status_flag_no_overdue

tests/test_v511.py:256；断言调用点2个。

    self.assertEqual((report['summary']['unknown_status_quantity'], report['summary']['overdue_quantity']), (3, 0))
    self.assertEqual(report['items'][0]['bucket'], 'unknown')

### test_r9_loans_pagination_and_full_csv

tests/test_v511.py:266；断言调用点3个。

    self.assertEqual((len(report['items']), report['totals']['count'], report['has_more']), (1, 3, True))
    self.assertEqual(len(rows), 3)
    self.assertEqual((rows[0]['单位'], rows[0]['状态'], rows[0]['超期']), ('个', 'open', 'True'))

### test_r9_loans_sql_excludes_returned

tests/test_v511.py:276；断言调用点2个。

    self.assertEqual(report['items'], [])
    self.assertIn("lo.status<>'returned'", next((q for q in queries if 'FROM loans lo' in q)))

### test_count_gain_fixed_quantity_rate_and_amount

tests/test_v511.py:284；断言调用点1个。

    self.assertEqual((row['book_quantity'], row['counted_quantity'], row['difference'], row['difference_rate'], row['classification'], row['amount']), (10, 12, 2, 0.2, 'gain', 4))

### test_count_loss_fixed_quantity_rate_and_amount

tests/test_v511.py:289；断言调用点2个。

    self.assertEqual((report['items'][0]['difference'], report['items'][0]['classification'], report['items'][0]['net_amount']), (-3, 'loss', -6))
    self.assertEqual((report['totals']['loss_quantity'], report['totals']['loss_amount']), (3, 6))

### test_count_equal_zero_and_accuracy_one

tests/test_v511.py:295；断言调用点1个。

    self.assertEqual((report['items'][0]['amount'], report['items'][0]['classification'], report['totals']['accuracy']), (0, 'equal', 1))

### test_count_zero_book_rate_null

tests/test_v511.py:300；断言调用点2个。

    self.assertIsNone(row['difference_rate'])
    self.assertEqual((row['book_quantity'], row['difference']), (0, 2))

### test_count_missing_historical_cost_amount_null

tests/test_v511.py:306；断言调用点2个。

    self.assertIsNone(report['items'][0]['amount'])
    self.assertEqual((report['items'][0]['cost_basis'], report['totals']['missing_cost_quantity']), ('unknown', 1))

### test_count_uses_snapshot_not_current_inventory

tests/test_v511.py:314；断言调用点1个。

    self.assertEqual((row['sheet_id'], row['book_quantity'], row['difference']), (sheet['id'], 5, 1))

### test_count_date_inclusive_from_to

tests/test_v511.py:320；断言调用点2个。

    self.assertEqual(self.store.count_variance_report('2032-03-15', '2032-03-15')['totals']['line_count'], 1)
    self.assertEqual(self.store.count_variance_report('2032-03-14', '2032-03-14')['items'], [])

### test_count_business_date_cross_year_boundary

tests/test_v511.py:325；断言调用点1个。

    self.assertEqual(self.store.count_variance_report('2032-01-01', '2032-01-01')['items'][0]['count_date'], '2032-01-01')

### test_count_invalid_dates_and_reversed_range

tests/test_v511.py:329；断言调用点2个。

    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 400)

### test_count_accuracy_denominator_and_part_summary

tests/test_v511.py:335；断言调用点2个。

    self.assertEqual(report['totals']['accuracy'], 1 / 3)
    self.assertEqual((report['by_part'][0]['gain_amount'], report['by_part'][0]['loss_amount'], report['by_part'][0]['net_amount']), (2, 2, 0))

### test_count_empty_zero_totals_and_null_accuracy

tests/test_v511.py:342；断言调用点2个。

    self.assertEqual((report['items'], report['by_part'], report['totals']['net_amount']), ([], [], 0))
    self.assertIsNone(report['totals']['accuracy'])

### test_count_uncounted_draft_excluded_denominator

tests/test_v511.py:347；断言调用点2个。

    self.assertEqual((report['uncounted_lines'], report['totals']['line_count']), (1, 0))
    self.assertIsNone(report['totals']['accuracy'])

### test_count_stable_absolute_net_then_id_sort

tests/test_v511.py:353；断言调用点1个。

    self.assertEqual([i['part_id'] for i in self.variance()['by_part']], [third, self.part, second])

### test_count_filters_exact_part_location

tests/test_v511.py:361；断言调用点2个。

    self.assertEqual(self.store.count_variance_report(location_id=other)['items'], [])
    self.assertEqual(self.store.count_variance_report(part_id=self.part, location_id=self.location)['totals']['gain_quantity'], 1)

### test_count_and_provision_invalid_filter_types

tests/test_v511.py:367；断言调用点4个。

    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 400)
    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 404)

### test_provision_day_90_zero

tests/test_v511.py:381；断言调用点1个。

    self.assertEqual((r['totals']['book_amount'], r['totals']['provision_amount'], r['totals']['net_realizable']), (20, 0, 20))

### test_provision_day_91_ten_percent

tests/test_v511.py:385；断言调用点1个。

    self.assertEqual((r['totals']['weighted_provision_rate'], r['totals']['provision_amount']), (0.1, 2))

### test_provision_day_180_ten_percent

tests/test_v511.py:389；断言调用点1个。

    self.assertEqual(self.provision_at(180)['totals']['provision_amount'], 2)

### test_provision_day_181_thirty_percent

tests/test_v511.py:392；断言调用点1个。

    self.assertEqual(self.provision_at(181)['totals']['provision_amount'], 6)

### test_provision_day_365_thirty_percent

tests/test_v511.py:395；断言调用点1个。

    self.assertEqual(self.provision_at(365)['totals']['provision_amount'], 6)

### test_provision_day_366_fifty_percent

tests/test_v511.py:398；断言调用点1个。

    self.assertEqual((r['totals']['provision_amount'], r['totals']['net_realizable']), (10, 10))

### test_provision_unknown_age_known_cost_zero_and_separate

tests/test_v511.py:402；断言调用点2个。

    self.assertEqual((r['totals']['unknown_age_quantity'], r['totals']['unknown_age_amount'], r['totals']['provision_amount']), (3, 6, 0))
    self.assertEqual(r['details'][0]['provision_basis'], 'unknown_age')

### test_provision_missing_cost_null_detail_and_separate_quantity

tests/test_v511.py:410；断言调用点2个。

    self.assertEqual((r['totals']['book_amount'], r['totals']['provision_amount'], r['totals']['missing_cost_quantity']), (0, 0, 3))
    self.assertIsNone(r['details'][0]['provision_amount'])

### test_provision_empty_zero_and_null_rate

tests/test_v511.py:418；断言调用点2个。

    self.assertEqual((r['items'], r['totals']['book_amount'], r['totals']['net_realizable']), ([], 0, 0))
    self.assertIsNone(r['totals']['weighted_provision_rate'])

### test_provision_mixed_weighted_rate_fixed

tests/test_v511.py:423；断言调用点1个。

    self.assertEqual((r['totals']['book_amount'], r['totals']['weighted_provision_rate'], r['totals']['provision_amount']), (40, 0.25, 10))

### test_provision_rounding_conserves_parts_and_details

tests/test_v511.py:429；断言调用点4个。

    self.assertEqual((r['totals']['book_amount'], r['totals']['provision_amount']), (2.0001, 0.2))
    self.assertEqual(sum((i['provision_amount_units'] for i in r['items'])), 2000)
    self.assertEqual(sum((i['provision_units'] or 0 for i in r['details'])), 2000)
    self.assertEqual(sum((Decimal(str(i['net_realizable'])) for i in r['items'])), Decimal('1.8001'))

### test_provision_future_date_zero_rate

tests/test_v511.py:440；断言调用点1个。

    self.assertEqual((r['details'][0]['future_received_date'], r['totals']['provision_amount']), (True, 0))

### test_new_analytics_and_exports_are_strictly_readonly

tests/test_v511.py:444；断言调用点1个。

    self.assertEqual(self.dump(), before)

### test_count_csv_columns_row_count_and_json_match

tests/test_v511.py:452；断言调用点2个。

    self.assertEqual(rows[0], ['盘点ID', '明细ID', '单号', '盘点日期', '单据状态', '零件ID', '编码', '名称', '单位', '库位ID', '库位', '批次', '序列号', '效期', '库存状态', '理论数量', '实盘数量', '差异数量', '差异率', '分类', '单位成本', '差异金额', '净差异金额', '成本缺失', '成本依据', '差异金额万分之一元'])
    self.assertEqual((len(rows), rows[1][17], rows[1][21]), (2, '1', '2.0'))

### test_csv_formula_leading_whitespace_and_tabs_both_reports

tests/test_v511.py:458；断言调用点1个。

    self.assertEqual(rows[0]['名称'], "'" + prefix + 'N')

### test_provision_csv_columns_count_and_amount

tests/test_v511.py:467；断言调用点2个。

    self.assertEqual(rows[0], ['零件ID', '编码', '名称', '单位', '数量', '账面金额', '账面金额万分之一元', '加权计提比例', '建议计提金额', '计提金额万分之一元', '净可变现估值', '未知库龄数量', '未知库龄金额', '缺成本数量'])
    self.assertEqual((len(rows), rows[1][5], rows[1][8]), (2, '4.0', '1.2'))

### test_new_http_public_read_and_locked_writes

tests/test_v511.py:473；断言调用点2个。

    self.assertEqual(self.request(server, '/api/analytics/' + path)['items'], [])
    self.assertEqual(self.request(server, '/api/export/' + path + '.csv'), [])

### test_new_http_invalid_unknown_duplicate_and_date_range

tests/test_v511.py:480；断言调用点1个。

    self.assertIn('error', self.request(server, '/api/analytics/' + path, 400))

### test_new_http_csv_bom_disposition_rows_and_filters

tests/test_v511.py:486；断言调用点2个。

    self.assertEqual(len(self.request(server, '/api/export/count-variance.csv?from=2032-03-15&to=2032-03-15')), 1)
    self.assertEqual(len(self.request(server, '/api/export/inventory-provision.csv?part_id=' + str(self.part))), 1)

### test_frontend_real_source_panels_download_and_races

tests/test_v511.py:492；断言调用点2个。

    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
    self.assertIn('v5.11 frontend OK', run.stdout)

### test_r9_huge_status_conversion_is_readonly_and_atomic

tests/test_v511.py:501；断言调用点3个。

    self.assertRaises(AppError)
    self.assertEqual(error.exception.status, 409)
    self.assertEqual(self.dump(), before)

### test_r9_loans_bucket_quantities_and_amounts_match_summary

tests/test_v511.py:511；断言调用点4个。

    self.assertEqual([(i['bucket'], i['quantity'], i['amount'], i['overdue_quantity']) for i in report['by_bucket']], [('not_overdue', 1, 2, 0), ('1-30', 2, 4, 2), ('31-60', 3, 6, 3), ('60+', 4, 8, 4), ('unknown', 0, 0, 0)])
    self.assertEqual((report['summary']['quantity'], report['summary']['overdue_quantity'], report['summary']['overdue_amount']), (10, 9, 18))
    self.assertEqual(sum((i['amount_units'] for i in report['by_bucket'])), 200000)
    self.assertEqual(sum((i['overdue_amount_units'] for i in report['by_bucket'])), 180000)

## 全量真实复跑

执行前清空CODEBUDDY_TOOL_CALL_ID和CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR；TEMP/TMP/TMPDIR与WAREHOUSE_DB指向工作区隔离目录。

    python -X utf8 -m unittest discover -s tests
    Ran 394 tests in 17.077s
    OK
    HTTP fixture: TCP=0, fallback=437
    rc 0

日志：.test-tmp/v511-review-full.log。

## git status --short

     M README.md
     M THIRD_PARTY_NOTICES.md
     M VERSIONS.md
     M app.js
     M index.html
     M server.py
     M styles.css
    ?? tests/V511_CASES.md
    ?? tests/V511_REVIEW.md
    ?? tests/test_v511.py
    ?? tests/v511_preview.cjs

rc 0

## git diff --stat

     README.md              |  30 ++-
     THIRD_PARTY_NOTICES.md |   6 +
     VERSIONS.md            |  10 +
     app.js                 | 116 ++++++++--
     index.html             |  19 +-
     server.py              | 595 +++++++++++++++++++++++++++++++++++--------------
     styles.css             |   4 +
     7 files changed, 583 insertions(+), 197 deletions(-)

rc 0

## git diff --check



rc 0

stat仅含已跟踪文件；新增测试和验收清单以status中的未跟踪条目列示。Git给出未来换行转换提示；本轮未执行写入Git操作，磁盘文件仍由后续静态检查确认为LF。
