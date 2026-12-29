# v5.13.0 验收清单

## 执行记录

在项目根目录运行全量回归，数据库来自各测试的临时目录。HTTP 夹具本次使用真实 TCP 回环，前端回归使用 Node.js 的 DOM 和请求夹具执行磁盘上的 app.js。

    python -X utf8 -m unittest discover -s tests
    Ran 583 tests in 31.052s
    OK
    HTTP fixture: TCP=544, fallback=0
    rc=0

单独运行本版可用 `python -X utf8 -m unittest discover -s tests -p test_v513.py`。前端事件测试由 Python 提供临时库查询结果，直接执行同一前端夹具得到以下输出。

    v5.13 forecast OK
    v5.13 cyclePlan OK
    v5.13 downloads OK

## 固定结果

- 业务日为 2032-03-15。14 天窗口自 2032-03-02 开始，前 12 天无出库，最后两天出库 4 和 10。α=0.50、最少出库日 2、预测 3 天。倒数第二天水平为 2，末日水平为 6，日预测 6，三日合计 18。一步误差中有 11 个 0、一个 4、一个 8。MAE=bias=12/13≈0.92，RMSE=√(80/13)≈2.48，MAPE=(4/4+8/10)×50%=90%。
- 最后三天均出库 1、其余为零时，末日水平 0.875，日预测 0.88，三日总预测 2.63。总量从未舍入的水平计算。
- ABC 金额 80、15、4、1、0 按既有阈值依次落入 A、A、B、C、C。三类合计分别为 9500、400、100 分。
- 排班示例中，A 类上次过账 2032-03-01，按 7 天间隔于 2032-03-08 到期。基准日逾期 7 天，优先分 24。另一未盘点 C 类于 2032-03-15 到期。排班按原到期日各列 1 件。
- 明细和 CSV 的超大出库合计为 18446744073709551616，盘点结余为 9223372036854775808，金额为 1844674407370955161600 分。

## 新增 80 条测试

以下名称和源码行号取自 [test_v513.py](test_v513.py)，已和 unittest 加载的测试集合核对。

### 预测、回测与参数（31 条）

1. [`test_forecast_default_window_and_params`](test_v513.py#L86)　业务日 2032-03-15，窗口起点 2031-12-17，默认参数 90、14、0.30、7、全库。
2. [`test_forecast_no_outbound_exclusion`](test_v513.py#L92)　有库存无出库时明细为空，P 以 NO_OUTBOUND 排除，排除数 1。
3. [`test_forecast_inactive_parts_absent`](test_v513.py#L99)　停用有出库的零件后，明细和排除表均空，零件数 0。
4. [`test_forecast_outbound_kind_only`](test_v513.py#L106)　混入七种其他流水后，只统计 7 件出库和 1 个非零日。
5. [`test_forecast_invalidated_sheet_movement_excluded`](test_v513.py#L115)　作废及已冲销单据关联的 90、80 件出库均排除，只剩 2 件。
6. [`test_forecast_utc_window_edges`](test_v513.py#L121)　按东八区界定首尾日，合计 9 件、2 天，末日为 2032-03-15。
7. [`test_forecast_future_is_not_clamped`](test_v513.py#L128)　次日零点的出库不并入今日，明细为空，告警 future_date 指向该流水。
8. [`test_forecast_unknown_timestamp_warns`](test_v513.py#L134)　无效时间告警 unknown_date 指向对应流水。
9. [`test_forecast_same_day_is_one_observation`](test_v513.py#L138)　同一天出库 4、8 合并为 12，14 天日均 0.86，仅有 1 个非零日，标记历史不足并给出原因。
10. [`test_forecast_insufficient_null_metrics`](test_v513.py#L146)　只有 2 个非零日且门槛为 3 时，水平、两项预测和四项误差均为空。
11. [`test_ses_daily_and_horizon`](test_v513.py#L152)　最后两天 4、10 时水平和日预测均为 6，三天总量 18，状态 ok 且原因空。
12. [`test_ses_one_step_mae_rmse_bias`](test_v513.py#L158)　一步误差 4 和 8 给出 MAE 0.92、RMSE 2.48、bias 0.92。
13. [`test_ses_mape_skips_zero_days`](test_v513.py#L164)　MAPE 仅使用正需求日，两天百分比均值为 90。
14. [`test_ses_initial_level_and_negative_bias`](test_v513.py#L168)　初值取首日 8，次日 4，随后为零。偏差 −1.23、MAE 1.23、MAPE 100，最近出库 03-03。
15. [`test_ses_no_positive_backtest_denominator`](test_v513.py#L175)　序列 8、0、0 的回测分母全为零，MAPE 为空，偏差 −6。
16. [`test_ses_rounds_total_from_raw_level_half_up`](test_v513.py#L180)　末三天各 1 件，日水平 0.875 取 0.88，三日预测 2.625 取 2.63。
17. [`test_ses_constant_demand_zero_error`](test_v513.py#L186)　连续 14 天每天 8 件，90 天预测 720，四项误差均为 0。
18. [`test_forecast_global_slices_do_not_duplicate`](test_v513.py#L192)　一笔 11 件拆成两个库位切片，全库合计仍为 11。
19. [`test_forecast_location_slices_override_parent`](test_v513.py#L197)　出库切片优先于流水主库位，所选库位合计 10，日预测 4.5。
20. [`test_forecast_missing_location_not_assigned`](test_v513.py#L204)　缺库位的记录不分摊，指定库位明细为空，告警 missing_location。
21. [`test_forecast_rank_total_then_code_null_last`](test_v513.py#L210)　总预测降序，同值编码升序，空预测最后，顺序 Z、A、P、0。
22. [`test_forecast_summary_adds_rounded_rows`](test_v513.py#L217)　明细 3、可预测 2、不足 1、排除 1，逐行舍入后预测和为 2.74。
23. [`test_forecast_single_business_day`](test_v513.py#L226)　业务日方法只调用一次，合计 18。
24. [`test_forecast_int64_json_csv_precision`](test_v513.py#L232)　JSON 和 CSV 精确保留出库总量 18446744073709551616 和三日预测 20752587082923245568.00。
25. [`test_forecast_reject_days`](test_v513.py#L244)　days 为 13、366、14.0 或空值时返回 400，错误含 days。
26. [`test_forecast_reject_horizon`](test_v513.py#L247)　horizon 为 0、91 或 nan 时返回 400，错误含 horizon。
27. [`test_forecast_reject_alpha`](test_v513.py#L250)　CSV 拒绝 0.04、0.96、0.123、NaN 和指数写法，返回 400 并指出 alpha。
28. [`test_forecast_reject_min_history`](test_v513.py#L253)　最少历史天数 1、61、−2 均返回 400 并指出 min_history。
29. [`test_forecast_reject_unknown_and_repeated`](test_v513.py#L256)　预测接口拒绝显式日期、未知空参数及重复 days，均为 400。
30. [`test_forecast_reject_location`](test_v513.py#L259)　CSV 拒绝空、零、非数字和不存在的库位，返回 400 并指出 location_id。
31. [`test_forecast_max_history_and_min_horizon`](test_v513.py#L262)　允许历史 365 天、门槛 60 天、预测 1 天，两日出库仍判历史不足。

### 盘点、排班与参数（38 条）

32. [`test_cycle_default_params_and_business_day`](test_v513.py#L267)　默认业务日只读取一次，间隔 7、14、30，回看 180、计划 30，含未盘点，全库。
33. [`test_cycle_explicit_date_controls_expiry`](test_v513.py#L274)　指定日期不调用当前时钟，效期最后一天可用 8，次日为 0。
34. [`test_cycle_exact_80_and_95_follow_existing_abc`](test_v513.py#L282)　金额 80、15、4、1、0 得 P=A、Q=A、R=B、S=C、T=C，覆盖恰好 80% 和 95%。
35. [`test_cycle_zero_amount_is_c_even_with_stock`](test_v513.py#L287)　100 件、成本零，金额 0 分、类别 C、优先分 1。
36. [`test_cycle_class_counts_and_integer_cents`](test_v513.py#L292)　A、B、C 件种数分别为 2、1、2，金额分别为 9500、400、100 分。
37. [`test_cycle_line_amount_rounds_half_up`](test_v513.py#L298)　3 件乘均价 1.005，整项四舍五入为 302 分。
38. [`test_cycle_never_counted_due_now`](test_v513.py#L302)　未盘点最近日期为空，2032-03-15 当天到期、逾期 0、窗口内，逾期总数 0、未盘点数 1。
39. [`test_cycle_hide_never_preserves_full_classification`](test_v513.py#L309)　隐藏未盘点后只有 R，仍为 B 类、14 天，未盘点汇总为 0。
40. [`test_cycle_active_only`](test_v513.py#L316)　停用 P 后仅保留活动零件 Q。
41. [`test_cycle_empty_no_summary_residue`](test_v513.py#L322)　排除未盘点后，无行、无排班，汇总和全部五项状态计数为 0。
42. [`test_cycle_latest_business_day_ignores_future`](test_v513.py#L330)　按业务日取最近有效过账 2032-03-13，排除未来记录。
43. [`test_cycle_real_post_and_reversal`](test_v513.py#L336)　实际过账使最近盘点为 2032-03-15，执行冲销后变为 never_counted。
44. [`test_cycle_posted_with_reversed_at_ignored`](test_v513.py#L342)　即便单据状态仍为 posted，有冲销时间也忽略，保留 2032-03-08。
45. [`test_cycle_draft_void_and_invalidated_ignored`](test_v513.py#L347)　草稿、作废、待重盘、已冲销均无有效最近盘点日。
46. [`test_cycle_missing_or_invalid_posted_at_ignored`](test_v513.py#L352)　空过账日及 2032-02-30 均判回看期内未盘点。
47. [`test_cycle_lookback_first_day_included`](test_v513.py#L357)　回看 30 天含 2032-02-15。
48. [`test_cycle_lookback_day_before_excluded`](test_v513.py#L361)　回看 30 天时 2032-02-14 已在窗口外，视为未盘点。
49. [`test_cycle_abc_intervals_and_due_dates`](test_v513.py#L365)　A、B、C 各加 7、14、30 天，到期日为 03-22、03-29、04-14。
50. [`test_cycle_leap_day_due_today`](test_v513.py#L373)　2032-02-22 加 7 天为闰日 02-29，当日到期，逾期 0。
51. [`test_cycle_cross_year_custom_intervals`](test_v513.py#L379)　2031-12-30 加 3 天跨年至 2032-01-02，标记 due_soon。
52. [`test_cycle_due_soon_seven_days`](test_v513.py#L384)　距到期恰好 7 天为 due_soon。
53. [`test_cycle_scheduled_eight_days`](test_v513.py#L389)　距到期 8 天为 scheduled。
54. [`test_cycle_window_last_and_first_outside`](test_v513.py#L394)　7 天计划包含 03-21、排除 03-22，窗口只计 1 件且排班只有 03-21。
55. [`test_cycle_priority_and_class_overdue`](test_v513.py#L403)　按分排序为 S 14、R 12、P 9、Q 3、T 1，三类各逾期 1 件。
56. [`test_cycle_priority_cap_and_ties`](test_v513.py#L414)　三件 C 类均封顶 366 分，先按逾期天数再按编码排序为 Z、A、P。
57. [`test_cycle_schedule_aggregates_classes_and_overdue`](test_v513.py#L421)　03-08、03-15、03-22 分别排 1、2、2 件，类别依次为 A、C+C、A+B。
58. [`test_cycle_location_scopes_stock_and_count_lines`](test_v513.py#L431)　指定库位仅保留 P，结余 8、金额 1600 分，最近盘点 03-02。
59. [`test_cycle_location_zero_stock_counted_retained`](test_v513.py#L442)　库位有有效盘点但库存为零，仍保留上次盘点日 03-11。
60. [`test_cycle_empty_location`](test_v513.py#L446)　无实物和有效盘点的库位返回空明细。
61. [`test_cycle_reject_calendar_and_noncanonical_dates`](test_v513.py#L451)　拒绝 2026-02-30、紧凑日期、非补零日期、空日期和时间戳，均为 400。
62. [`test_cycle_reject_interval_order`](test_v513.py#L454)　CSV 拒绝 B 间隔小于 A、C 间隔小于 B，返回 400。
63. [`test_cycle_reject_out_of_range_intervals`](test_v513.py#L457)　间隔 91、181、366、0 或 3.5 触发 400。
64. [`test_cycle_reject_lookback`](test_v513.py#L460)　CSV 回看天数 29、731 返回 400，指出 lookback_days。
65. [`test_cycle_reject_horizon`](test_v513.py#L463)　计划天数 6、181 返回 400，指出 horizon_days。
66. [`test_cycle_reject_bool`](test_v513.py#L466)　未盘点开关 2、yes、空值均返回 400 并指出参数名。
67. [`test_cycle_reject_unknown_or_duplicate`](test_v513.py#L470)　CSV 传未知 horizon 或重复 a_days 均返回 400。
68. [`test_cycle_reject_invalid_location`](test_v513.py#L473)　库位为 0、非数字或不存在时返回 400。
69. [`test_cycle_upper_limits`](test_v513.py#L476)　间隔 90、180、365，回看 730、计划 180 时，C 类到期 2033-03-15，在窗口外。

### CSV、HTTP、只读与前端（11 条）

70. [`test_forecast_csv_matches_json_columns_and_unicode`](test_v513.py#L481)　预测 CSV 固定 18 列，与 JSON 逐字段比对，轴承、个、MAE 0.92 保真。
71. [`test_cycle_csv_matches_json_with_null_and_boolean`](test_v513.py#L493)　盘点 CSV 固定 13 列，与 JSON 逐字段比对，空日期留空，布尔值为 True。
72. [`test_forecast_csv_formula_and_incomplete_row`](test_v513.py#L502)　公式开头的编码、含空白的名称、全角加号单位前加单引号，历史不足的日预测留空。
73. [`test_cycle_csv_formula_and_quoted_newline`](test_v513.py#L510)　制表符减号和加号开头的文本均受保护，逗号与嵌入换行可正确回读。
74. [`test_empty_csv_has_headers_only`](test_v513.py#L517)　两个空表只保留 18 列及 13 列表头。
75. [`test_cycle_huge_stock_json_and_csv`](test_v513.py#L524)　库存 9223372036854775808，金额 1844674407370955161600 分，保留聚合超限告警和 CSV 精度。
76. [`test_locked_public_read_and_denied_writes`](test_v513.py#L536)　启用管理限制后四项 GET 仍可读取，四次未授权的实际写请求均返回 401。
77. [`test_planning_urls_accept_no_mutations`](test_v513.py#L547)　四条分析及导出地址均不提供 POST、PUT、DELETE，返回 404，库内容不变。
78. [`test_all_reports_no_movements_audit_or_other_writes`](test_v513.py#L555)　两次 JSON、两次 CSV 前后流水与审计行数相同，完整数据库转储相同。
79. [`test_planning_single_read_transaction_batch_queries`](test_v513.py#L571)　追踪到只读设置、BEGIN 和 COMMIT，预测与盘点各使用 2 和 4 次 SELECT，返回 5 和 6 行。
80. [`test_panels_real_events_and_downloads`](test_v513.py#L581)　真实 Node.js 子进程返回 0，预测、盘点和下载三项成功标记缺一不可。

## 第二轮复核

两次定向运行和一次全量运行均使用真实 TCP 回环。仅全量复跑临时设置了进程的 PYTHONPATH，用 Python 审计钩子检查 open 和 sqlite3.connect 事件。审计只计数并阻止访问根目录运行库及备份，未改动测试函数、数据库驱动或生产逻辑。计数限于该 Python 进程的受审计事件。

```text
python -X utf8 -m unittest discover -s tests -k v513
Ran 80 tests in 1.970s
OK
HTTP fixture: TCP=82, fallback=0
rc=0

python -X utf8 -m unittest discover -s tests -k v512
Ran 109 tests in 1.905s
OK
HTTP fixture: TCP=25, fallback=0
rc=0

python -X utf8 -m unittest discover -s tests
Ran 583 tests in 21.207s
OK
HTTP fixture: TCP=544, fallback=0
DB audit sqlite_connections=4896 protected_attempts=0
rc=0
```

### 断言与原测试保护

Python 的 80 条测试包含 31 条预测、38 条盘点和 11 条跨接口与前端测试。最后一条启动 Node.js。下表中的 Node.js 断言点按源位置计数，循环执行两次的断言只计一次，不额外计入 unittest 的 80 条。

```text
unittest=80 direct_tests=66 via_reject=14
python_assert_sites=108 same_operands=[] constant_operands=[]
node_assert_sites=47 same_operands=[] constant_operands=[]
identical_multistatement_function_bodies=0
old_test_sources=30 changed_old_tests=[]
```

逐项核对了固定期望值、跨接口一致性和只读前后对比。Python 以语法树检查断言两端同式、纯字面量和多语句函数体完全重复，Node.js 对断言行检查明显同式与字面量首参。14 条参数拒绝测试共用 reject，核对 HTTP 400 和错误原因。原 30 个 Python 和 Node.js 测试源文件按统一换行与 HEAD 对比。

### 带行号的实现证据

下文以 `grep -n -H -E '[^[:space:]]' 文件名` 提取非空行，按实现区间保留文件名、原行号和源码。两个路径名与默认参数共用 PLANNING_DEFAULTS。预测用 Counter 的缺键取值 0 补齐日历。先取误差 actual−level，故预测值就是旧水平。随后 level += alpha × error，展开为 α×实际值+(1−α)×旧水平。

#### 参数、业务日与大整数

```text
server.py:141:MAX_SAFE_INTEGER = 2**53 - 1
server.py:142:MAX_FEFO_QUANTITY = MAX_SAFE_INTEGER
server.py:143:PLANNING_DEFAULTS = {
server.py:144:    "demand-forecast": {"days": 90, "horizon": 14, "alpha": "0.30", "min_history": 7, "location_id": None},
server.py:145:    "cycle-count-plan": {"as_of": None, "a_days": 7, "b_days": 14, "c_days": 30, "lookback_days": 180,
server.py:146:                         "horizon_days": 30, "include_never_counted": True, "location_id": None},
server.py:147:}
server.py:148:PLANNING_PATHS = {path for kind in PLANNING_DEFAULTS
server.py:149:                  for path in (f"/api/analytics/{kind}", f"/api/export/{kind}.csv")}
server.py:150:PLANNING_COLUMNS = {
server.py:151:    "demand-forecast": ("product_id", "code", "name", "unit", "history_days", "nonzero_days", "total_outbound",
server.py:152:                        "avg_daily", "last_outbound_date", "level", "forecast_daily", "forecast_total", "mae",
server.py:153:                        "rmse", "mape_pct", "bias", "status", "reason"),
server.py:154:    "cycle-count-plan": ("product_id", "code", "name", "abc_class", "stock", "amount_cents", "interval_days",
server.py:155:                         "last_count_date", "next_due_date", "overdue_days", "status", "in_window", "priority_score"),
server.py:156:}
server.py:235:def json_safe_numbers(value: Any) -> Any:
server.py:236:    """旧库超大整数以十进制字符串传输，避免浏览器再次舍入。"""
server.py:237:    if type(value) is int and abs(value) > MAX_SAFE_INTEGER:
server.py:238:        return str(value)
server.py:239:    if isinstance(value, dict):
server.py:3522:    def _report_date(self, as_of: str | None) -> str:
server.py:3523:        if as_of is None:
server.py:3524:            return self._today()
server.py:3525:        if not as_of or not self._valid_expiry(as_of):
server.py:3526:            raise AppError("as_of 必须是 YYYY-MM-DD 格式的日期")
server.py:3527:        return as_of
server.py:3872:    def _analysis_limit(value: Any, field: str, maximum: int, minimum: int = 1) -> int:
server.py:3873:        value = as_int(value, field, minimum)
server.py:3874:        if value > maximum:
server.py:3875:            raise AppError(f"{field}不能超过 {maximum}")
server.py:3876:        return value
server.py:5946:    def _planning_params(kind, options):
server.py:5947:        defaults = PLANNING_DEFAULTS[kind]
server.py:5948:        if options.keys() - defaults.keys():
server.py:5949:            raise AppError("分析参数不合法，存在未知参数")
server.py:5950:        return {**defaults, **options}
server.py:5952:    @contextmanager
server.py:5953:    def _planning_snapshot(self, params):
server.py:5954:        with self.connect() as connection:
server.py:5955:            connection.execute("PRAGMA query_only=ON")
server.py:5956:            connection.execute("BEGIN")
server.py:5957:            if params["location_id"] is not None:
server.py:5958:                loc = as_int(params["location_id"], "location_id", 1)
server.py:5959:                self._resolve_location_conn(connection, loc, "location_id", by="id")
server.py:5960:                params["location_id"] = loc
server.py:5961:            yield connection
```

#### 出库流水和库位

```text
server.py:5802:    def _outbound_days_conn(connection, parts, start, today, *, clamp_future):
server.py:5803:        global_days, local_days, warnings = defaultdict(Counter), defaultdict(Counter), []
server.py:5804:        # 正常盘点差异和冲销有独立 kind。兼容旧单据中仍关联普通出库的失效明细。
server.py:5805:        # 一次读取汇总及库位切片；全局需求仅按流水ID计一次，避免多切片重复。
server.py:5806:        rows = connection.execute("""SELECT m.id,m.part_id,m.quantity,m.created_at,m.location_id,
server.py:5807:            i.id AS item_id,i.location_id AS item_location,i.quantity AS item_quantity FROM movements m
server.py:5808:            LEFT JOIN movement_items i ON i.movement_id=m.id AND i.direction='out'
server.py:5809:            WHERE m.kind='outbound' AND (date(m.created_at,'+8 hours')>=? OR date(m.created_at,'+8 hours') IS NULL)
server.py:5810:            AND m.id NOT IN (SELECT l.movement_id FROM count_lines l JOIN count_sheets s ON s.id=l.sheet_id
server.py:5811:                             WHERE l.movement_id IS NOT NULL AND (s.status<>'posted' OR s.reversed_at<>''))
server.py:5812:            ORDER BY m.id,i.id""", (start.isoformat(),))
server.py:5813:        for movement_id, group in groupby(rows, key=lambda r: r['id']):
server.py:5814:            slices = list(group)
server.py:5815:            first = slices[0]
server.py:5816:            if first['part_id'] not in parts:
server.py:5817:                continue
server.py:5818:            day = business_date(first['created_at'])
server.py:5819:            if day is None:
server.py:5820:                warnings.append({'kind': 'unknown_date', 'movement_id': movement_id})
server.py:5821:                continue
server.py:5822:            if day > today:
server.py:5823:                warnings.append({'kind': 'future_date', 'movement_id': movement_id})
server.py:5824:                if not clamp_future:
server.py:5825:                    continue
server.py:5826:                day = today
server.py:5827:            if day < start:
server.py:5828:                continue
server.py:5829:            global_days[first['part_id']][day] += int(first['quantity'])
server.py:5830:            if first['item_id'] is None:
server.py:5831:                if first['location_id'] is None:
server.py:5832:                    warnings.append({'kind': 'missing_location', 'movement_id': movement_id})
server.py:5833:                else:
server.py:5834:                    local_days[(first['part_id'], first['location_id'])][day] += int(first['quantity'])
server.py:5835:            else:
server.py:5836:                if sum(int(r['item_quantity']) for r in slices) != first['quantity']:
server.py:5837:                    warnings.append({'kind': 'location_quantity_mismatch', 'movement_id': movement_id})
server.py:5838:                for item in slices:
server.py:5839:                    if item['item_location'] is None:
server.py:5840:                        warnings.append({'kind': 'missing_location', 'movement_id': movement_id})
server.py:5841:                    else:
server.py:5842:                        local_days[(first['part_id'], item['item_location'])][day] += int(item['item_quantity'])
server.py:5843:        return global_days, local_days, warnings
```

#### 简单指数平滑与回测

```text
server.py:5964:    def _forecast_number(value):
server.py:5965:        if value is None:
server.py:5966:            return None
server.py:5967:        rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
server.py:5968:        # 大数保留两位十进制文本，避免传输时二次舍入。
server.py:5969:        if abs(rounded) > MAX_SAFE_INTEGER or Decimal(str(float(rounded))) != rounded:
server.py:5970:            return str(rounded)
server.py:5971:        return float(rounded) if rounded else 0.0
server.py:5973:    @staticmethod
server.py:5974:    def _ses_backtest(series, alpha, horizon):
server.py:5975:        level = Decimal(series[0])
server.py:5976:        absolute = squared = signed = relative = Decimal(0)
server.py:5977:        positive = 0
server.py:5978:        for actual in series[1:]:
server.py:5979:            error = actual - level
server.py:5980:            absolute += abs(error)
server.py:5981:            squared += error * error
server.py:5982:            signed += error
server.py:5983:            if actual:
server.py:5984:                relative += abs(error) / actual
server.py:5985:                positive += 1
server.py:5986:            level += alpha * error
server.py:5987:        steps = len(series) - 1
server.py:5988:        return {"level": level, "forecast_daily": level, "forecast_total": level * horizon,
server.py:5989:                "mae": absolute / steps, "rmse": (squared / steps).sqrt(),
server.py:5990:                "mape_pct": relative * 100 / positive if positive else None, "bias": signed / steps}
server.py:5992:    def demand_forecast(self, **options):
server.py:5993:        params = self._planning_params("demand-forecast", options)
server.py:5994:        days = params["days"] = self._analysis_limit(params["days"], "days", 365, 14)
server.py:5995:        horizon = params["horizon"] = self._analysis_limit(params["horizon"], "horizon", 90)
server.py:5996:        minimum = params["min_history"] = self._analysis_limit(params["min_history"], "min_history", 60, 2)
server.py:5997:        if not re.fullmatch(r"0?\.[0-9]{1,2}", str(params["alpha"])):
server.py:5998:            raise AppError("alpha 必须是 0.05 到 0.95 之间的数，最多两位小数")
server.py:5999:        alpha = self._suggestion_decimal(params["alpha"], "alpha", Decimal("0.95"), True)
server.py:6000:        if alpha < Decimal("0.05"):
server.py:6001:            raise AppError("alpha 不能小于 0.05")
server.py:6002:        params["alpha"] = float(alpha)
server.py:6003:        with self._planning_snapshot(params) as connection:
server.py:6004:            today = date.fromisoformat(self._today())
server.py:6005:            start = today - timedelta(days=days - 1)
server.py:6006:            parts = {p["id"]: p for p in connection.execute(
server.py:6007:                "SELECT id,code,name,unit FROM parts WHERE active=1 ORDER BY code,id")}
server.py:6008:            daily, local, warnings = self._outbound_days_conn(connection, parts, start, today, clamp_future=False)
server.py:6010:        calendar = [start + timedelta(days=i) for i in range(days)]
server.py:6011:        rows, excluded = [], []
server.py:6012:        count = 0
server.py:6013:        location = params["location_id"]
server.py:6014:        with localcontext() as ctx:
server.py:6015:            # 每步最多增加两位小数。保留未舍入的水平值，预测总量只在最后取整。
server.py:6016:            ctx.prec = 40 + 2 * days
server.py:6017:            total_forecast = Decimal(0)
server.py:6018:            for pid, part in parts.items():
server.py:6019:                buckets = daily.get(pid) if location is None else local.get((pid, location))
server.py:6020:                total = sum(buckets.values()) if buckets else 0
server.py:6021:                if not total:
server.py:6022:                    excluded.append({"product_id": pid, "code": part["code"], "reason": "NO_OUTBOUND"})
server.py:6023:                    continue
server.py:6024:                row = {"product_id": pid, "code": part["code"], "name": part["name"], "unit": part["unit"],
server.py:6025:                       "history_days": days, "nonzero_days": len(buckets), "total_outbound": total,
server.py:6026:                       "avg_daily": self._forecast_number(Decimal(total) / days),
server.py:6027:                       "last_outbound_date": max(buckets).isoformat()}
server.py:6028:                if len(buckets) < minimum or days < 2:
server.py:6029:                    row.update(level=None, forecast_daily=None, forecast_total=None, mae=None, rmse=None,
server.py:6030:                               mape_pct=None, bias=None, status="insufficient_history", reason="INSUFFICIENT_HISTORY")
server.py:6031:                else:
server.py:6032:                    metrics = self._ses_backtest([buckets[d] for d in calendar], alpha, horizon)
server.py:6033:                    row.update({key: self._forecast_number(value) for key, value in metrics.items()})
server.py:6034:                    row.update(status="ok", reason=None)
server.py:6035:                    total_forecast += Decimal(str(row["forecast_total"]))
server.py:6036:                    count += 1
server.py:6037:                rows.append(row)
server.py:6038:            rows.sort(key=lambda r: (r["forecast_total"] is None, -Decimal(str(r["forecast_total"] or 0)),
server.py:6039:                                     r["code"], r["product_id"]))
server.py:6040:            summary = {"as_of": today.isoformat(), "window_start": start.isoformat(), "window_end": today.isoformat(),
server.py:6041:                       "params": params, "product_count": len(rows), "ok_count": count,
server.py:6042:                       "insufficient_count": len(rows) - count, "excluded_count": len(excluded),
server.py:6043:                       "total_forecast_units": self._forecast_number(total_forecast), "warnings": warnings}
server.py:6044:        return {"summary": summary, "rows": rows, "excluded": excluded}
```

#### ABC 和有效盘点

```text
server.py:3724:    def _abc_analysis(cls, parts: list[sqlite3.Row]) -> dict[str, Any]:
server.py:3725:        items = []
server.py:3726:        for part in parts:
server.py:3727:            cents = cls._amount_cents(part, part["stock"])
server.py:3728:            items.append({
server.py:3729:                "id": part["id"], "code": part["code"], "name": part["name"], "quantity": part["stock"],
server.py:3730:                "stock_exception": dict(part).get("stock_exception"),
server.py:3731:                "amount_cents": cents, "amount": cents / 100,
server.py:3732:            })
server.py:3733:        items.sort(key=lambda item: (-item["amount_cents"], item["code"]))
server.py:3734:        total = sum(item["amount_cents"] for item in items)
server.py:3735:        classes = {key: {"sku_count": 0, "quantity": 0, "amount_cents": 0} for key in "ABC"}
server.py:3736:        cumulative = 0
server.py:3737:        for item in items:
server.py:3738:            cents = item["amount_cents"]
server.py:3739:            # 用加入本项前的累计分值判断，恰好达到阈值后仍需包含首个越线项。
server.py:3740:            category = "C"
server.py:3741:            if cents > 0:
server.py:3742:                if cumulative * 100 <= total * 80:
server.py:3743:                    category = "A"
server.py:3744:                elif cumulative * 100 <= total * 95:
server.py:3745:                    category = "B"
server.py:3746:                cumulative += cents
server.py:6047:    def _last_counts_conn(connection, params, as_of):
server.py:6048:        first = date.fromordinal(max(1, as_of.toordinal() - params["lookback_days"] + 1))
server.py:6049:        sql = """SELECT l.part_id, MAX(business_day(s.posted_at)) AS last_day
server.py:6050:                 FROM count_sheets s JOIN count_lines l ON l.sheet_id=s.id
server.py:6051:                 WHERE s.status='posted' AND COALESCE(s.reversed_at,'')='' AND s.posted_at<>''
server.py:6052:                 AND business_day(s.posted_at) BETWEEN ? AND ?"""
server.py:6053:        args = [first.isoformat(), as_of.isoformat()]
server.py:6054:        if params["location_id"] is not None:
server.py:6055:            sql += " AND l.location_id=?"
server.py:6056:            args.append(params["location_id"])
server.py:6057:        return {row[0]: date.fromisoformat(row[1])
server.py:6058:                for row in connection.execute(sql + " GROUP BY l.part_id", args)}
```

#### 盘点到期日、汇总和排班

```text
server.py:6061:    def _cycle_row(item, last, as_of, params):
server.py:6062:        category = item["category"]
server.py:6063:        interval = params[category.lower() + "_days"]
server.py:6064:        try:
server.py:6065:            due = last + timedelta(days=interval) if last else as_of
server.py:6066:        except OverflowError as exc:
server.py:6067:            raise AppError("as_of 和盘点间隔推算的到期日超出日历范围") from exc
server.py:6068:        remaining = (due - as_of).days
server.py:6069:        overdue = max(0, -remaining)
server.py:6070:        if not last:
server.py:6071:            status = "never_counted"
server.py:6072:        elif overdue:
server.py:6073:            status = "overdue"
server.py:6074:        elif remaining == 0:
server.py:6075:            status = "due_today"
server.py:6076:        elif remaining <= 7:
server.py:6077:            status = "due_soon"
server.py:6078:        else:
server.py:6079:            status = "scheduled"
server.py:6080:        weight = {"A": 3, "B": 2, "C": 1}[category]
server.py:6081:        return {"product_id": item["id"], "code": item["code"], "name": item["name"], "abc_class": category,
server.py:6082:                "stock": item["quantity"], "amount_cents": item["amount_cents"], "interval_days": interval,
server.py:6083:                "last_count_date": last.isoformat() if last else None, "next_due_date": due.isoformat(),
server.py:6084:                "overdue_days": overdue, "status": status, "in_window": remaining < params["horizon_days"],
server.py:6085:                "priority_score": weight * (1 + min(overdue, 365))}
server.py:6087:    def cycle_count_plan(self, **options):
server.py:6088:        params = self._planning_params("cycle-count-plan", options)
server.py:6089:        for field, minimum, maximum in (("a_days", 1, 90), ("b_days", 1, 180), ("c_days", 1, 365),
server.py:6090:                                        ("lookback_days", 30, 730), ("horizon_days", 7, 180)):
server.py:6091:            params[field] = self._analysis_limit(params[field], field, maximum, minimum)
server.py:6092:        if not params["a_days"] <= params["b_days"] <= params["c_days"]:
server.py:6093:            raise AppError("盘点间隔必须满足 a_days ≤ b_days ≤ c_days")
server.py:6094:        include = str(params["include_never_counted"]).lower()
server.py:6095:        if include not in ("true", "false", "0", "1"):
server.py:6096:            raise AppError("include_never_counted 必须是 true、false、0 或 1")
server.py:6097:        params["include_never_counted"] = include in ("true", "1")
server.py:6098:        with self._planning_snapshot(params) as connection:
server.py:6099:            params["as_of"] = self._report_date(params["as_of"])
server.py:6100:            as_of = date.fromisoformat(params["as_of"])
server.py:6101:            last_counts = self._last_counts_conn(connection, params, as_of)
server.py:6102:            parts = self._exact_parts_conn(connection, connection.execute(
server.py:6103:                "SELECT id,code,name,avg_cost,unit_price FROM parts WHERE active=1 ORDER BY id"),
server.py:6104:                params["as_of"], params["location_id"])
server.py:6105:        if params["location_id"] is not None:
server.py:6106:            parts = [p for p in parts if p["physical_quantity"] or p["id"] in last_counts]
server.py:6107:        # 先按完整库存范围分级，隐藏未盘点行不会改变其他零件的盘点周期。
server.py:6108:        abc = self._abc_analysis(parts)
server.py:6109:        classes = {k: {"count": 0, "amount_cents": 0} for k in "ABC"}
server.py:6110:        statuses = dict.fromkeys(("overdue", "due_today", "due_soon", "scheduled", "never_counted"), 0)
server.py:6111:        overdue = dict.fromkeys("ABC", 0)
server.py:6112:        schedule = {}
server.py:6113:        rows, warnings = [], []
server.py:6114:        for item in abc["items"]:
server.py:6115:            last = last_counts.get(item["id"])
server.py:6116:            if not last and not params["include_never_counted"]:
server.py:6117:                continue
server.py:6118:            if item["stock_exception"]:
server.py:6119:                warnings.append({"kind": item["stock_exception"], "part_id": item["id"]})
server.py:6120:            row = self._cycle_row(item, last, as_of, params)
server.py:6121:            rows.append(row)
server.py:6122:            category = row["abc_class"]
server.py:6123:            classes[category]["count"] += 1
server.py:6124:            classes[category]["amount_cents"] += row["amount_cents"]
server.py:6125:            statuses[row["status"]] += 1
server.py:6126:            if row["overdue_days"]:
server.py:6127:                overdue[category] += 1
server.py:6128:            if row["in_window"]:
server.py:6129:                due = row["next_due_date"]
server.py:6130:                shift = schedule.setdefault(due, {"date": due, "count": 0, "class_counts": dict.fromkeys("ABC", 0)})
server.py:6131:                shift["count"] += 1
server.py:6132:                shift["class_counts"][category] += 1
server.py:6133:        rows.sort(key=lambda r: (-r["priority_score"], -r["overdue_days"], r["code"], r["product_id"]))
server.py:6134:        summary = {"as_of": params["as_of"], "params": params, "total_products": len(rows),
server.py:6135:                   "class_counts": classes, "status_counts": statuses,
server.py:6136:                   "in_window_count": sum(day["count"] for day in schedule.values()),
server.py:6137:                   "overdue_count": statuses["overdue"], "never_counted_count": statuses["never_counted"],
server.py:6138:                   "by_class_overdue": overdue, "warnings": warnings}
server.py:6139:        return {"summary": summary, "rows": rows, "schedule": [schedule[key] for key in sorted(schedule)]}
```

#### 路由、CSV 与 JSON

```text
server.py:5205:    def _csv_safe_cell(value: Any) -> Any:
server.py:5206:        # CSV 引号只负责分隔字段。表格软件还可能跳过空白、控制字符和 BOM 识别公式。
server.py:5207:        if isinstance(value, str) and re.match(r"[\s\x00-\x1f\ufeff\u200b]*[=+\-@＝＋－＠\t\r\n]", value):
server.py:5208:            return "'" + value
server.py:5209:        return value
server.py:6141:    def export_planning_csv(self, kind, **parameters):
server.py:6142:        report = {"demand-forecast": self.demand_forecast, "cycle-count-plan": self.cycle_count_plan}[kind]
server.py:6143:        return self._analysis_csv(report(**parameters)["rows"], [(key, key) for key in PLANNING_COLUMNS[kind]])
server.py:6194:    def _analysis_csv(self, items, columns):
server.py:6195:        output = io.StringIO()
server.py:6196:        writer = csv.writer(output, lineterminator='\r\n')
server.py:6197:        writer.writerow([label for _, label in columns])
server.py:6198:        for item in items:
server.py:6199:            writer.writerow(self._csv_safe_cell(item.get(key)) for key, _ in columns)
server.py:6200:        return output.getvalue()
server.py:6239:    def send_json(self, payload: Any, status: int = 200) -> None:
server.py:6240:        body = json.dumps(json_safe_numbers(payload), ensure_ascii=False).encode("utf-8")
server.py:6377:            if path in PLANNING_PATHS:
server.py:6378:                kind = path.rsplit("/", 1)[1].removesuffix(".csv")
server.py:6379:                report = self.store.demand_forecast if kind == "demand-forecast" else self.store.cycle_count_plan
server.py:6380:                if path.endswith(".csv"):
server.py:6381:                    report = lambda **p: self.store.export_planning_csv(kind, **p)
server.py:6382:                analysis_routes[path] = (report, PLANNING_DEFAULTS[kind])
server.py:6383:            if path in analysis_routes:
server.py:6384:                report, defaults = analysis_routes[path]
server.py:6385:                csv_kind = path.rsplit('/', 1)[-1] if path in {'/api/analytics/replenishment', '/api/analytics/transfer-suggestions'} else None
server.py:6386:                csv_requested = False
server.py:6387:                if csv_kind and 'format' in query:
server.py:6388:                    formats = query.pop('format')
server.py:6389:                    if len(formats) != 1 or formats[0] not in {'json', 'csv'}:
server.py:6390:                        raise AppError('format 必须是 json 或 csv')
server.py:6391:                    csv_requested = formats[0] == 'csv'
server.py:6392:                if set(query) - set(defaults):
server.py:6393:                    raise AppError("分析参数不合法，存在未知参数")
server.py:6394:                if any(len(values) != 1 for values in query.values()):
server.py:6395:                    raise AppError("分析参数重复")
server.py:6396:                values = {key: query.get(key, [default])[0] for key, default in defaults.items()}
server.py:6397:                if "from" in values:
server.py:6398:                    values["from_date"] = values.pop("from")
server.py:6399:                    values["to_date"] = values.pop("to")
server.py:6400:                result = self.store.export_suggestions_csv(csv_kind, **values) if csv_requested else report(**values)
server.py:6401:                if path.endswith(".csv") or csv_requested:
server.py:6402:                    filename = csv_kind + '.csv' if csv_requested else path.rsplit("/", 1)[1]
server.py:6403:                    encoding = "utf-8" if path in PLANNING_PATHS else "utf-8-sig"
server.py:6404:                    self.send_bytes(result.encode(encoding), "text/csv; charset=utf-8", extra_headers={
server.py:6405:                        "Content-Disposition": f'attachment; filename="{filename}"'})
server.py:6406:                else:
server.py:6407:                    self.send_json(result)
```

#### 表单

```text
index.html:132:          <div class="panel-heading"><div><h2>需求预测</h2><p>按每日出库量做简单指数平滑，缺失日按零计算。由历史逐日预测误差评估可靠性。</p></div></div>
index.html:133:          <form id="forecast-form" class="report-filter">
index.html:134:            <label>历史天数<input id="forecast-days" type="number" min="14" max="365" value="90" required></label>
index.html:135:            <label>预测天数<input id="forecast-horizon" type="number" min="1" max="90" value="14" required></label>
index.html:136:            <label>平滑系数 α<input id="forecast-alpha" type="number" min="0.05" max="0.95" step="0.01" value="0.30" required></label>
index.html:137:            <label>最少出库天数<input id="forecast-min" type="number" min="2" max="60" value="7" required></label>
index.html:138:            <label>库位 ID（可空）<input id="forecast-location" type="number" min="1" placeholder="全部"></label>
index.html:139:            <button class="button button-primary" type="submit">查询需求预测</button>
index.html:140:            <button id="export-forecast" class="button button-ghost" type="button" disabled>下载预测 CSV</button>
index.html:141:          </form>
index.html:142:          <div id="forecast-content" aria-live="polite"><div class="empty-state">查询后显示需求预测与回测指标</div></div>
index.html:143:        </article>
index.html:144:        <article class="panel analysis-panel planning-panel">
index.html:145:          <div class="panel-heading"><div><h2>循环盘点计划</h2><p>按库存金额分为 A、B、C 类。回看期内未盘点的零件当天到期，查询不会创建盘点单。</p></div></div>
index.html:146:          <form id="cyclePlan-form" class="report-filter">
index.html:147:            <label>基准日（默认今天）<input id="cyclePlan-as-of" type="date"></label>
index.html:148:            <label>A 类间隔天数<input id="cyclePlan-a" type="number" min="1" max="90" value="7" required></label>
index.html:149:            <label>B 类间隔天数<input id="cyclePlan-b" type="number" min="1" max="180" value="14" required></label>
index.html:150:            <label>C 类间隔天数<input id="cyclePlan-c" type="number" min="1" max="365" value="30" required></label>
index.html:151:            <label>回看天数<input id="cyclePlan-lookback" type="number" min="30" max="730" value="180" required></label>
index.html:152:            <label>计划天数<input id="cyclePlan-horizon" type="number" min="7" max="180" value="30" required></label>
index.html:153:            <label>盘点记录<select id="cyclePlan-include"><option value="1">含未盘点</option><option value="0">仅已盘点</option></select></label>
index.html:154:            <label>库位 ID（可空）<input id="cyclePlan-location" type="number" min="1" placeholder="全部"></label>
index.html:155:            <button class="button button-primary" type="submit">查询盘点计划</button>
index.html:156:            <button id="export-cyclePlan" class="button button-ghost" type="button" disabled>下载计划 CSV</button>
index.html:157:          </form>
index.html:158:          <div id="cyclePlan-content" aria-live="polite"><div class="empty-state">查询后显示优先顺序和按日排班</div></div>
```

#### 前端查询、错误、重试、下载与重载

```text
app.js:528:  forecast: {path: 'demand-forecast', optional: ['location_id'], fields: {
app.js:529:    days: '#forecast-days', horizon: '#forecast-horizon', alpha: '#forecast-alpha',
app.js:530:    min_history: '#forecast-min', location_id: '#forecast-location'}},
app.js:531:  cyclePlan: {path: 'cycle-count-plan', optional: ['as_of', 'location_id'], fields: {
app.js:532:    a_days: '#cyclePlan-a', b_days: '#cyclePlan-b', c_days: '#cyclePlan-c',
app.js:533:    lookback_days: '#cyclePlan-lookback', horizon_days: '#cyclePlan-horizon',
app.js:534:    include_never_counted: '#cyclePlan-include', location_id: '#cyclePlan-location', as_of: '#cyclePlan-as-of'}},
app.js:580:async function loadV510Analysis(kind, savedQuery = null) {
app.js:581:  const requestId = ++state[kind + 'RequestId'];
app.js:582:  const config = V510_ANALYSIS[kind];
app.js:583:  state[kind + 'Query'] = null;
app.js:584:  $('#export-' + kind).disabled = true;
app.js:585:  if (savedQuery !== null) {
app.js:586:    const saved = new URLSearchParams(savedQuery);
app.js:587:    for (const [key, selector] of Object.entries(config.fields)) $(selector).value = saved.get(key) ?? '';
app.js:588:  }
app.js:589:  const parameters = new URLSearchParams(savedQuery ?? new URLSearchParams(Object.fromEntries(Object.entries(config.fields).map(([key, selector]) => [key, $(selector).value.trim() || (kind === 'outstanding' && key === 'limit' ? '100' : kind === 'outstanding' && key === 'offset' ? '0' : kind === 'provision' && key === 'model' ? 'nrv' : '')]))).toString());
app.js:590:  if (kind === 'provision' && !parameters.get('as_of')) parameters.delete('as_of');
app.js:591:  for (const key of config.optional || []) if (!parameters.get(key)) parameters.delete(key);
app.js:592:  let query = parameters.toString();
app.js:593:  const version = state.version, epoch = state.epoch;
app.js:594:  $('#' + kind + '-content').innerHTML = '<div class="loading-state">正在查询分析…</div>';
app.js:595:  try {
app.js:596:    const report = await api('/api/analytics/' + config.path + '?' + query);
app.js:597:    if (requestId !== state[kind + 'RequestId'] || version !== state.version || epoch !== state.epoch) return;
app.js:598:    if (kind === 'provision' || kind === 'cyclePlan') {
app.js:599:      const asOf = kind === 'cyclePlan' ? report.summary.as_of : report.as_of;
app.js:600:      parameters.set('as_of', asOf);
app.js:601:      $(config.fields.as_of).value = asOf;
app.js:602:      query = parameters.toString();
app.js:603:    }
app.js:604:    const conditions = Array.from(parameters, ([key, value]) => key + '=' + value).join(' · ');
app.js:605:    $('#' + kind + '-content').innerHTML = '<p class="muted analysis-effective">生效条件：' + esc(conditions) + '</p>' + renderV510Analysis(kind, report);
app.js:606:    state[kind + 'Query'] = query;
app.js:607:    state.lastAnalysisQueries[kind] = query;
app.js:608:    $('#export-' + kind).disabled = !(report.items ?? report.rows).length;
app.js:609:  } catch (error) {
app.js:610:    if (requestId === state[kind + 'RequestId'] && version === state.version && epoch === state.epoch) renderLoadError('#' + kind + '-content', error.message);
app.js:1012:async function downloadFile(path, fallbackName) {
app.js:1013:  const id = state.downloadRequestIds[fallbackName] = (state.downloadRequestIds[fallbackName] || 0) + 1;
app.js:1014:  const owner = {'slow-moving.csv': 'slowMovingRequestId', 'stock-flow.csv': 'stockFlowRequestId',
app.js:1015:    'location-utilization.csv': 'utilizationRequestId', 'aging.csv': 'agingRequestId', 'loans-outstanding.csv': 'outstandingRequestId',
app.js:1016:    'count-variance.csv': 'varianceRequestId', 'inventory-provision.csv': 'provisionRequestId',
app.js:1017:    'replenishment.csv': 'replenishmentRequestId', 'transfer-suggestions.csv': 'transferAdviceRequestId',
app.js:1018:    'demand-forecast.csv': 'forecastRequestId', 'cycle-count-plan.csv': 'cyclePlanRequestId'}[fallbackName];
app.js:1019:  const snapshot = [state.version, state.epoch, owner ? state[owner] : ''].join('|');
app.js:1020:  const current = () => state.downloadRequestIds[fallbackName] === id && snapshot ===
app.js:1021:    [state.version, state.epoch, owner ? state[owner] : ''].join('|');
app.js:1022:  const headers = {};
app.js:1364:    const kind = Object.keys(V510_ANALYSIS).find(key => retry.dataset.retry === '#' + key + '-content');
app.js:1365:    if (kind) await loadV510Analysis(kind);
app.js:1384:for (const kind of Object.keys(V510_ANALYSIS)) {
app.js:1385:  $('#' + kind + '-form').addEventListener('submit', event => { event.preventDefault(); return loadV510Analysis(kind); });
app.js:1386:  $('#' + kind + '-form').addEventListener('input', () => clearV510Analysis(kind));
app.js:1387:  $('#export-' + kind).addEventListener('click', () => {
app.js:1388:    if (state[kind + 'Query']) return exportCsv('/api/export/' + V510_ANALYSIS[kind].path + '.csv?' + state[kind + 'Query'], V510_ANALYSIS[kind].path + '.csv');
app.js:1546:function scheduleAnalysisReload() {
app.js:1547:  const generation = ++state.analysisReloadId;
app.js:1548:  const version = state.version, epoch = state.epoch;
app.js:1549:  const saved = {...state.lastAnalysisQueries};
app.js:1550:  const guards = {slow: state.slowMovingRequestId, flow: state.stockFlowRequestId};
app.js:1551:  for (const kind of Object.keys(V510_ANALYSIS)) guards[kind] = state[kind + 'RequestId'];
app.js:1552:  setTimeout(() => {
app.js:1553:    if (generation !== state.analysisReloadId || version !== state.version || epoch !== state.epoch) return;
app.js:1554:    const work = [];
app.js:1555:    for (const [kind, query] of Object.entries(saved)) {
app.js:1556:      const field = kind === 'slow' ? 'slowMovingRequestId' : kind === 'flow' ? 'stockFlowRequestId' : kind + 'RequestId';
app.js:1557:      if (state[field] !== guards[kind]) continue;
app.js:1558:      if (kind === 'slow') {
app.js:1559:        const filters = new URLSearchParams(query);
app.js:1560:        $('#slow-days').value = filters.get('days'); $('#slow-cover-days').value = filters.get('cover_days');
app.js:1561:      } else if (kind === 'flow') $('#flow-months').value = new URLSearchParams(query).get('months');
app.js:1562:      work.push(kind === 'slow' ? loadSlowMoving(query) : kind === 'flow' ? loadStockFlow(query) : loadV510Analysis(kind, query));
app.js:1563:    }
app.js:1564:    Promise.allSettled(work);
```

#### 前端转义、状态及空态

```text
app.js:50:const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]));
app.js:51:const number = (value) => typeof value === 'string' && /^-?[0-9]+$/.test(value)
app.js:52:  ? BigInt(value).toLocaleString('zh-CN') : Number(value || 0).toLocaleString('zh-CN');
app.js:165:function renderLoadError(selector, message) {
app.js:166:  const node = $(selector);
app.js:167:  if (node) node.innerHTML = `<div class="load-error">加载失败：${esc(message)}<button class="button button-ghost" data-retry="${esc(selector)}">重试</button></div>`;
app.js:1607:function planningCards(entries) {
app.js:1608:  return '<div class="planning-cards">' + entries.map(([label, value]) =>
app.js:1609:    `<div>${esc(label)}<strong>${esc(value)}</strong></div>`).join('') + '</div>';
app.js:1610:}
app.js:1612:function renderPlanning(kind, report) {
app.js:1613:  const {summary, rows} = report;
app.js:1614:  const warnings = summary.warnings.length
app.js:1615:    ? '<p class="capacity-risk">数据提示：' + esc([...new Set(summary.warnings.map(w => w.kind))].join('、')) + '</p>' : '';
app.js:1616:  if (kind === 'forecast') {
app.js:1617:    const metric = value => value == null ? '—' : esc(typeof value === 'number' ? value.toFixed(2) : value);
app.js:1618:    const cards = planningCards([['可预测零件', summary.ok_count], ['历史不足', summary.insufficient_count],
app.js:1619:      ['无出库', summary.excluded_count], [`未来 ${summary.params.horizon} 天预测合计`, summary.total_forecast_units]]);
app.js:1620:    const detail = rows.map(item => {
app.js:1621:      const ok = item.status === 'ok';
app.js:1622:      return `<tr>
app.js:1623:        <td>${esc(item.code)}<small>${esc(item.name)} · ${esc(item.unit)}</small></td>
app.js:1624:        <td><span class="badge ${ok ? 'ok' : 'orange'}">${ok ? '可预测' : '历史不足'}</span></td>
app.js:1625:        <td>${number(item.nonzero_days)} / ${number(item.history_days)}<small>最近 ${esc(item.last_outbound_date)}</small></td>
app.js:1626:        <td>${number(item.total_outbound)}<small>日均 ${metric(item.avg_daily)}</small></td>
app.js:1627:        <td>${metric(item.forecast_daily)}</td><td><b>${metric(item.forecast_total)}</b></td>
app.js:1628:        <td>${metric(item.mae)}</td><td>${metric(item.rmse)}</td>
app.js:1629:        <td>${metric(item.mape_pct)}${item.mape_pct == null ? '' : '%'}</td><td>${metric(item.bias)}</td>
app.js:1630:      </tr>`;
app.js:1631:    });
app.js:1632:    const excluded = report.excluded.length ? `<details><summary>无出库的零件（${number(summary.excluded_count)}）</summary>
app.js:1633:      <p class="muted">${esc(report.excluded.map(p => p.code).join('、'))}</p></details>` : '';
app.js:1634:    return `<p class="muted">历史窗口 ${esc(summary.window_start)} 至 ${esc(summary.window_end)}</p>` + cards + warnings +
app.js:1635:      (detail.length ? batchTable('需求预测与回测', ['零件','状态','出库日 / 历史日','出库量','每日预测','预测总量','MAE','RMSE','MAPE','偏差'], detail) +
app.js:1636:        '<p class="muted">MAE 为平均绝对误差，RMSE 为均方根误差。MAPE 只计算有出库的日期。偏差为正表示预测偏低。</p>'
app.js:1637:        : '<div class="empty-state">窗口内暂无出库需求</div>') + excluded;
app.js:1638:  }
app.js:1640:  const cards = planningCards([['零件总数', summary.total_products], ['窗口内到期', summary.in_window_count],
app.js:1641:    ['已逾期', summary.overdue_count], ['今日到期（已盘过）', summary.status_counts.due_today],
app.js:1642:    ['从未盘点', summary.never_counted_count]]);
app.js:1643:  const labels = {overdue: '已逾期', due_today: '今日到期', due_soon: '七天内到期', scheduled: '已排期', never_counted: '从未盘点'};
app.js:1644:  const detail = rows.map(item => {
app.js:1645:    const tone = item.status === 'overdue' ? 'low' : ['due_today', 'never_counted'].includes(item.status) ? 'orange' : 'ok';
app.js:1646:    const color = item.abc_class === 'A' ? 'purple' : item.abc_class === 'B' ? 'blue' : 'ok';
app.js:1647:    return `<tr>
app.js:1648:      <td>${esc(item.code)}<small>${esc(item.name)}</small></td>
app.js:1649:      <td><span class="badge ${color}">${esc(item.abc_class)}</span></td>
app.js:1650:      <td><span class="badge ${tone}">${esc(labels[item.status] || item.status)}</span></td>
app.js:1651:      <td>${number(item.stock)}<small>${number(item.amount_cents)} 分</small></td>
app.js:1652:      <td>${number(item.interval_days)}</td><td>${esc(item.last_count_date || '—')}</td>
app.js:1653:      <td>${esc(item.next_due_date)}<small>${item.in_window ? '窗口内' : '窗口外'}</small></td>
app.js:1654:      <td>${number(item.overdue_days)}</td><td>${number(item.priority_score)}</td>
app.js:1655:    </tr>`;
app.js:1656:  });
app.js:1657:  const shifts = report.schedule.map(day => `<tr><td>${esc(day.date)}</td><td>${number(day.count)}</td>
app.js:1658:    <td>${number(day.class_counts.A)}</td><td>${number(day.class_counts.B)}</td><td>${number(day.class_counts.C)}</td></tr>`);
app.js:1659:  const schedule = shifts.length ? '<details open><summary>按日排班（含逾期原到期日）</summary>' +
app.js:1660:    batchTable('按日排班', ['到期日','零件数','A 类','B 类','C 类'], shifts) + '</details>'
app.js:1661:    : '<p class="muted">计划窗口内暂无到期零件</p>';
app.js:1662:  return cards + warnings + (detail.length ? schedule + batchTable('循环盘点计划',
app.js:1663:    ['零件','类别','状态','库存 / 金额','间隔天数','最近盘点','下次到期','逾期天数','优先分'], detail)
app.js:1664:    : '<div class="empty-state">暂无符合条件的盘点零件</div>');
```

#### 只读与权限实证

```text
tests/test_v513.py:536:    def test_locked_public_read_and_denied_writes(self):
tests/test_v513.py:537:        server = self.start_http(locked=True)
tests/test_v513.py:538:        self.pair()
tests/test_v513.py:539:        for route in (FORECAST, CYCLE):
tests/test_v513.py:540:            self.assertEqual(self.request(server, route)["rows"][0]["code"], "P")
tests/test_v513.py:541:        for route in (FORECAST_CSV, CYCLE_CSV):
tests/test_v513.py:542:            self.assertEqual(self.csv_response(server, route)[1][0]["code"], "P")
tests/test_v513.py:543:        for method, route in (("POST", "/api/parts"), ("POST", "/api/counts"), ("PUT", f"/api/parts/{self.part}"),
tests/test_v513.py:544:                              ("DELETE", f"/api/parts/{self.part}")):
tests/test_v513.py:545:            self.assertIn("管理员", self.request(server, route, 401, method, {})["error"])
tests/test_v513.py:547:    def test_planning_urls_accept_no_mutations(self):
tests/test_v513.py:548:        server = self.start_http(locked=True)
tests/test_v513.py:549:        before = self.dump()
tests/test_v513.py:550:        for route in (FORECAST, CYCLE, FORECAST_CSV, CYCLE_CSV):
tests/test_v513.py:551:            for method in ("POST", "PUT", "DELETE"):
tests/test_v513.py:552:                self.assertIn("不存在", self.request(server, route, 404, method, {})["error"])
tests/test_v513.py:553:        self.assertEqual(self.dump(), before)
tests/test_v513.py:555:    def test_all_reports_no_movements_audit_or_other_writes(self):
tests/test_v513.py:556:        server = self.start_http()
tests/test_v513.py:557:        self.pair()
tests/test_v513.py:558:        self.sheet("2032-03-09")
tests/test_v513.py:559:        def counts():
tests/test_v513.py:560:            with self.store.connect() as conn:
tests/test_v513.py:561:                return tuple(conn.execute("SELECT (SELECT COUNT(*) FROM movements), (SELECT COUNT(*) FROM audit_logs)").fetchone())
tests/test_v513.py:562:        original = self.dump()
tests/test_v513.py:563:        baseline = counts()
tests/test_v513.py:564:        self.request(server, FORECAST + "?min_history=2")
tests/test_v513.py:565:        self.request(server, CYCLE)
tests/test_v513.py:566:        self.csv_response(server, FORECAST_CSV + "?min_history=2")
tests/test_v513.py:567:        self.csv_response(server, CYCLE_CSV)
tests/test_v513.py:568:        self.assertEqual(counts(), baseline)
tests/test_v513.py:569:        self.assertEqual(self.dump(), original)
tests/test_v513.py:571:    def test_planning_single_read_transaction_batch_queries(self):
tests/test_v513.py:572:        for letter in "ABCDE":
tests/test_v513.py:573:            self.pair(self.add_part(letter))
tests/test_v513.py:574:        for action, expected in ((self.forecast, 2), (self.plan, 4)):
tests/test_v513.py:575:            report, trace = self.traced(action)
tests/test_v513.py:576:            self.assertEqual(len(report["rows"]), 5 if action == self.forecast else 6)
tests/test_v513.py:577:            self.assertEqual(trace[:2], ["PRAGMA query_only=ON", "BEGIN"])
tests/test_v513.py:578:            self.assertEqual(trace[-1], "COMMIT")
tests/test_v513.py:579:            self.assertEqual(sum(sql.strip().startswith("SELECT") for sql in trace), expected)
```

#### 请求处理与前端断言

```text
tests/test_v513.py:67:        with closing(http_connection(server)) as client:
tests/test_v513.py:68:            client.request("GET", path)
tests/test_v513.py:69:            response = client.getresponse()
tests/test_v513.py:70:            body = response.read()
tests/test_v513.py:71:            self.assertEqual(response.status, 200, body)
tests/test_v513.py:72:            self.assertEqual(response.getheader("Content-Type"), "text/csv; charset=utf-8")
tests/test_v513.py:73:            name = path.split("?")[0].rsplit("/", 1)[1]
tests/test_v513.py:74:            self.assertEqual(response.getheader("Content-Disposition"), f'attachment; filename="{name}"')
tests/test_v513.py:75:            self.assertFalse(body.startswith(bytes([239, 187, 191])))
tests/test_v513.py:76:            reader = csv.DictReader(io.StringIO(body.decode("utf-8")))
tests/test_v513.py:77:            return reader.fieldnames, list(reader)
tests/test_v513.py:79:    def reject(self, path, queries, reason):
tests/test_v513.py:80:        server = self.start_http()
tests/test_v513.py:81:        for query in queries:
tests/test_v513.py:82:            with self.subTest(query=query):
tests/test_v513.py:83:                error = self.request(server, path + "?" + query, 400)
tests/test_v513.py:84:                self.assertIn(reason, error["error"])
tests/test_v513.py:581:    def test_panels_real_events_and_downloads(self):
tests/test_v513.py:582:        self.pair()
tests/test_v513.py:583:        self.outbound(9, part=self.add_part("Q"))
tests/test_v513.py:584:        self.stock(1)
tests/test_v513.py:585:        self.sheet("2032-03-01")
tests/test_v513.py:586:        samples = {"forecast": self.forecast(), "cyclePlan": self.plan()}
tests/test_v513.py:587:        run = subprocess.run(["node", str(Path(__file__).with_name("v513_preview.cjs"))], input=json.dumps(samples),
tests/test_v513.py:588:                             capture_output=True, encoding="utf-8", timeout=15)
tests/test_v513.py:589:        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
tests/test_v513.py:590:        self.assertIn("v5.13 forecast OK", run.stdout)
tests/test_v513.py:591:        self.assertIn("v5.13 cyclePlan OK", run.stdout)
tests/test_v513.py:592:        self.assertIn("v5.13 downloads OK", run.stdout)
tests/v513_preview.cjs:24:      assert.ok(html.includes('id="' + id + '"'), id);
tests/v513_preview.cjs:47:    assert.equal(req.url, '/api/analytics/' + endpoint + '?' + query);
tests/v513_preview.cjs:48:    assert.equal(download.disabled, true);
tests/v513_preview.cjs:52:    assert.match(content, /生效条件/);
tests/v513_preview.cjs:53:    assert.match(content, /&lt;编码&gt;/);
tests/v513_preview.cjs:54:    assert.match(content, /&lt;名称&gt;&amp;/);
tests/v513_preview.cjs:55:    assert.match(content, /&lt;提示&gt;/);
tests/v513_preview.cjs:56:    assert.doesNotMatch(content, /<编码>|<名称>|<排班日期>|<提示>/);
tests/v513_preview.cjs:57:    assert.match(content, /18,446,744,073,709,551,616/);
tests/v513_preview.cjs:59:      assert.match(content, /&lt;排除项&gt;/);
tests/v513_preview.cjs:60:      assert.match(content, /&lt;单位&gt;/);
tests/v513_preview.cjs:61:      assert.match(content, /历史不足/);
tests/v513_preview.cjs:62:      assert.match(content, /可预测/);
tests/v513_preview.cjs:63:      assert.match(content, /0\.92.*2\.48/s);
tests/v513_preview.cjs:64:      assert.match(content, /90\.00%/);
tests/v513_preview.cjs:65:      assert.match(content, /18\.00/);
tests/v513_preview.cjs:67:      assert.match(content, /&lt;排班日期&gt;/);
tests/v513_preview.cjs:68:      assert.match(content, /按日排班/);
tests/v513_preview.cjs:69:      assert.match(content, /已逾期/);
tests/v513_preview.cjs:70:      assert.match(content, /从未盘点/);
tests/v513_preview.cjs:71:      assert.match(content, /badge purple">A/);
tests/v513_preview.cjs:72:      assert.equal(select('#cyclePlan-as-of').value, '2032-03-15');
tests/v513_preview.cjs:73:      assert.match(content, /as_of=2032-03-15/);
tests/v513_preview.cjs:75:    assert.equal(download.disabled, false);
tests/v513_preview.cjs:78:    assert.equal(target.innerHTML, content);
tests/v513_preview.cjs:83:    assert.equal(state[kind + 'Query'], null);
tests/v513_preview.cjs:84:    assert.match(target.innerHTML, /重新查询/);
tests/v513_preview.cjs:86:    assert.match(target.innerHTML, /暂无/);
tests/v513_preview.cjs:87:    assert.equal(download.disabled, true);
tests/v513_preview.cjs:89:    assert.match(target.innerHTML, /&lt;错误&gt;/);
tests/v513_preview.cjs:90:    assert.equal(download.disabled, true);
tests/v513_preview.cjs:95:    assert.ok(pending.at(-1).url.startsWith('/api/analytics/' + endpoint + '?'));
tests/v513_preview.cjs:98:    assert.match(target.innerHTML, /生效条件/);
tests/v513_preview.cjs:100:    assert.equal(saved, query + (kind === 'cyclePlan' ? '&as_of=2032-03-15' : ''));
tests/v513_preview.cjs:107:    assert.equal(pending.at(-1).url, '/api/analytics/' + endpoint + '?' + saved);
tests/v513_preview.cjs:108:    assert.equal(field.value, original);
tests/v513_preview.cjs:111:    assert.equal(state[kind + 'Query'], saved);
tests/v513_preview.cjs:112:    assert.match(target.innerHTML, kind === 'forecast' ? /days=14/ : /a_days=7/);
tests/v513_preview.cjs:117:    assert.equal(pending.length, requests);
tests/v513_preview.cjs:124:    assert.equal(target.innerHTML, cleared);
tests/v513_preview.cjs:127:    assert.match(pending.at(-1).url, /location_id=1/);
tests/v513_preview.cjs:135:    assert.equal(req.url, '/api/export/' + panel.endpoint + '.csv?' + state[kind + 'Query']);
tests/v513_preview.cjs:136:    assert.match(req.url, /location_id=1/);
tests/v513_preview.cjs:140:    assert.equal(downloads.at(-1).download, panel.endpoint + '.csv');
tests/v513_preview.cjs:146:    assert.equal(downloads.length, before);
tests/v513_preview.cjs:147:    assert.equal(panel.download.disabled, true);
tests/v513_preview.cjs:148:    assert.equal(state[kind + 'Query'], null);
```
