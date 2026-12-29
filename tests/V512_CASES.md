# v5.12.0 验证清单（2026-12-29）

## 实际结果

已同步第二轮最新实跑；逐条断言及grep证据见V512_REVIEW.md。

执行命令：python -X utf8 -m unittest discover -s tests。所有夹具使用临时库；进程临时目录位于 .test-tmp，默认数据库环境变量也指向临时目录。

    Ran 503 tests in 19.118s
    OK
    HTTP fixture: TCP=0, fallback=462
    rc 0

新增109条，原394条保留；原28个Python/Node测试文件SHA-256全部相等。根目录verify.db、warehouse.db和备份的文件大小及修改时间保持一致。保护收据：.test-tmp/v512-acceptance.json。这里核对的是文件元数据，没有对正式库执行查询、迁移或备份。

    reports_sql_count=10
    demand_sql_count=8
    v5.12 replenishment escaping empty error stale download reload OK
    v5.12 transferAdvice escaping empty error stale download reload OK
    v5.12 provision as_of JSON CSV DOM aligned OK
    v5.12 frontend OK

全量日志：.test-tmp/v512-full.log；真实前端日志：.test-tmp/v512-frontend.log；样例：.test-tmp/v512-samples.json；完整测试名和SQL证据：.test-tmp/v512-results.json。Node语法检查及git diff --check均返回0。

## 实现入口

| 项目 | 入口 |
|---|---|
| _exact_parts_conn | server.py:2390 |
| reports( | server.py:4428 |
| inventory_provision( | server.py:5673 |
| _demand_metrics | server.py:5770 |
| _demand_snapshot_conn | server.py:5779 |
| replenishment_advice | server.py:5827 |
| transfer_suggestions | server.py:5862 |
| export_suggestions_csv | server.py:5906 |
| read_json | server.py:6035 |
| token( | server.py:6061 |
| 新面板渲染 | app.js:1588 |
| 重载条件同步 | app.js:573 |

## 验证边界与决策

- 真实TCP连接受WinError 10013限制，462次HTTP请求走既有进程内字节流；没有把它记作真实网络验证。桌面/手机像素布局和十万条压力测试未执行。
- 补货coverage_days单列coverage_qty，不叠加到明确指定的订货公式；调拨覆盖缓冲固定14天并回显。总体标准差按缺失日补0。
- 新只读建议在一个事务内批量读库存与流水，不写审计、流水、版本或调拨单。reports取消读取时缓存同步。
- 缺价或缺成本的净值明细为空并带原因，汇总只表示已知部分；as_of决定当前实物的库龄，库存与参考价仍是当前快照。
- 自动重载恢复上次成功筛选并显示生效条件；输入变化和版本变化均作废在途结果及所属下载。
- 原394条回归和原有测试文件未改动。开发中纠正过一个本轮新写EOQ用例的手算期望，已用独立整数平方上下界核实，不涉及放宽既有断言。

## 新增109个独立测试名称

- test_frontend_real_panels_reload_download_races_and_dates
- test_http_body_decimal_length_400
- test_http_body_excessive_length_413
- test_http_body_invalid_actual_handler_response
- test_http_body_invalid_length_400
- test_http_body_json_utf8_media_accepted
- test_http_body_legacy_missing_media_accepted
- test_http_body_media_actual_handler_response
- test_http_body_negative_actual_handler_response
- test_http_body_negative_length_400
- test_http_body_unbounded_digits_413
- test_http_body_wrong_media_415
- test_http_csv_same_path_format_and_attachment
- test_http_strict_duplicate_unknown_empty_and_format
- test_http_suggestions_public_locked_writes_denied
- test_r10_abc_huge_valuation_exact
- test_r10_alerts_huge_stock_excludes_false_shortage
- test_r10_as_of_and_model_invalid_http_400
- test_r10_as_of_controls_age_json_and_csv
- test_r10_as_of_invalid_blank
- test_r10_as_of_invalid_impossible
- test_r10_as_of_invalid_nonpadded
- test_r10_as_of_invalid_timestamp
- test_r10_as_of_invalid_year_overflow
- test_r10_cross_location_provision_units_conserve
- test_r10_cross_part_book_units_conserve
- test_r10_empty_receipt_merge_does_not_gain_timestamp
- test_r10_future_date_flow_clamps_today_and_flags
- test_r10_independent_nrv_above_cost_zero_impairment
- test_r10_independent_nrv_below_cost_fixed_loss
- test_r10_legacy_auth_http_success
- test_r10_missing_auth_http_401
- test_r10_none_receipt_generates_new_timestamp
- test_r10_nrv_cross_location_units_conserve
- test_r10_nrv_missing_cost_null_with_reason
- test_r10_nrv_missing_price_null_with_reason
- test_r10_overflow_date_is_unknown
- test_r10_reports_huge_cache_two_uses_exact_stock
- test_r10_reports_huge_cache_zero_still_included
- test_r10_reports_query_count_constant_and_no_writes
- test_r10_reports_top_huge_totals_sort_as_integers
- test_r10_standard_auth_http_success
- test_r10_two_auth_headers_legacy_has_priority
- test_r10_unknown_receipt_return_preserves_unknown
- test_r10_unknown_receipt_status_merge_preserves_unknown
- test_r10_unknown_receipt_transfer_preserves_age_and_amount
- test_r10_wrong_auth_http_401
- test_replenishment_below_rop_status
- test_replenishment_csv_fields_equal_json_and_injection_safe
- test_replenishment_default_parameter_echo
- test_replenishment_empty_no_demand
- test_replenishment_future_demand_clamps_and_warns
- test_replenishment_huge_eoq_stays_integer
- test_replenishment_huge_outbound_exact_no_int64_loss
- test_replenishment_huge_safety_stock_root_is_exact
- test_replenishment_inactive_part_excluded
- test_replenishment_invalid_coverage_high
- test_replenishment_invalid_coverage_negative
- test_replenishment_invalid_days_blank
- test_replenishment_invalid_days_bool
- test_replenishment_invalid_days_fraction
- test_replenishment_invalid_days_high
- test_replenishment_invalid_days_zero
- test_replenishment_invalid_holding_bool
- test_replenishment_invalid_holding_high
- test_replenishment_invalid_holding_negative
- test_replenishment_invalid_lead_high
- test_replenishment_invalid_lead_zero
- test_replenishment_invalid_order_blank
- test_replenishment_invalid_order_infinite
- test_replenishment_invalid_order_negative
- test_replenishment_invalid_z_high
- test_replenishment_invalid_z_nan
- test_replenishment_invalid_z_negative
- test_replenishment_invalid_z_precision
- test_replenishment_missing_cost_uses_rop_only
- test_replenishment_missing_days_zero_population_sigma
- test_replenishment_multi_slice_global_counted_once
- test_replenishment_no_stock_has_demand_stockout
- test_replenishment_parameter_extremes_allowed
- test_replenishment_query_count_independent_of_parts
- test_replenishment_sigma_zero_and_fixed_eoq
- test_replenishment_stock_equal_rop_is_ok
- test_replenishment_window_start_included_previous_excluded
- test_replenishment_zero_holding_rate_has_reason
- test_suggestions_http_and_csv_do_not_write
- test_suggestions_json_and_csv_strictly_readonly
- test_suggestions_query_uses_outbound_index
- test_transfer_coverage_buffer_protects_donor
- test_transfer_csv_fields_equal_json_and_injection_safe
- test_transfer_different_parts_never_pair
- test_transfer_donor_tie_uses_location_id
- test_transfer_inactive_donor_excluded
- test_transfer_invalid_days_high
- test_transfer_invalid_days_zero
- test_transfer_invalid_lead_high
- test_transfer_invalid_lead_zero
- test_transfer_invalid_limit_fraction
- test_transfer_invalid_limit_high
- test_transfer_invalid_limit_zero
- test_transfer_invalid_z_high
- test_transfer_invalid_z_precision
- test_transfer_limit_total_and_truncated
- test_transfer_missing_legacy_location_warns_without_guessing
- test_transfer_multiple_donors_targets_fixed_pairing
- test_transfer_negative_balance_high_and_exact_deficit
- test_transfer_positive_deficit_normal_urgency
- test_transfer_same_part_pair_and_high_urgency
- test_transfer_single_location_no_advice
