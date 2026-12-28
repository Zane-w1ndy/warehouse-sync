# v5.11.0 交付清单与真实验证

## 接口

- GET /api/analytics/count-variance?from=&to=&location_id=&part_id=
- GET /api/export/count-variance.csv（相同参数）
- GET /api/analytics/inventory-provision?location_id=&part_id=
- GET /api/export/inventory-provision.csv（相同参数）
- 扩展 GET /api/analytics/loans-outstanding 与 CSV：overdue_days、limit、offset。

## 后端函数与前端入口

- server.py:5703：count_variance_report
- server.py:5670：inventory_provision
- server.py:5760：export_count_variance_csv
- server.py:5768：export_inventory_provision_csv
- server.py:5607：_amount_units
- server.py:5611：_allocate_money
- server.py:5625：_analysis_filters_conn
- server.py:5634：_aging_origins_conn
- server.py:5752：_analysis_csv
- server.py:2373：_physical_totals_conn
- server.py:2379：_assert_stock_writable_conn
- server.py:2385：_exact_parts_conn
- server.py:2138：_location_capacity_conn
- server.py:4037：aging
- server.py:4119：loans_outstanding
- server.py:4199：export_loans_outstanding_csv

- app.js：loadV510Analysis、renderV511Analysis、scheduleAnalysisReload、downloadFile；保留并扩展 renderV510Analysis。
- index.html 报表区：variance-form / variance-content / export-variance；provision-form / provision-content / export-provision。
- 借出参数控件：outstanding-days、outstanding-limit、outstanding-offset；异常历史库存界面限制：openMovement、openAdjust、renderParts。

## 新增独立测试名称

共 61 条，逐条实际断言摘录见 tests/V511_REVIEW.md。

- test_r9_real_startup_backfill_unknown_age_and_idempotent（第 64 行）
- test_r9_real_startup_infers_history_then_second_start_unchanged（第 77 行）
- test_r9_old_schema_migration_does_not_invent_receipt_date（第 88 行）
- test_r9_same_part_two_locations_over_int64_startup_and_queries（第 101 行）
- test_r9_same_part_huge_restore_and_second_start（第 113 行）
- test_r9_over_int64_expired_merge_preserves_integer_details（第 121 行）
- test_r9_date_indexes_work_with_plain_sqlite_connection（第 131 行）
- test_r9_huge_business_write_rejected_without_partial_changes（第 140 行）
- test_r9_repaired_huge_details_restore_writable_cache（第 149 行）
- test_r9_new_business_still_rejects_part_limit（第 160 行）
- test_r9_unknown_age_cost_and_missing_cost_separate（第 167 行）
- test_r9_rounding_fixed_conservation_all_groupings（第 178 行）
- test_r9_future_receipt_clamped_zero_with_flag（第 188 行）
- test_r9_legacy_overcapacity_exception_preserves_physical_stock（第 193 行）
- test_r9_dated_aging_never_reads_movement_history（第 204 行）
- test_r9_missing_aging_history_filtered_to_target_part（第 210 行）
- test_r9_business_date_expression_index_used（第 220 行）
- test_r9_stock_flow_only_one_event_pass（第 226 行）
- test_r9_reports_bulk_earliest_dates（第 232 行）
- test_r9_loans_partial_overdue_quantity_and_original_slice_value（第 239 行）
- test_r9_loans_missing_slices_cost_is_unknown（第 247 行）
- test_r9_loans_unknown_status_flag_no_overdue（第 256 行）
- test_r9_loans_pagination_and_full_csv（第 266 行）
- test_r9_loans_sql_excludes_returned（第 276 行）
- test_count_gain_fixed_quantity_rate_and_amount（第 284 行）
- test_count_loss_fixed_quantity_rate_and_amount（第 289 行）
- test_count_equal_zero_and_accuracy_one（第 295 行）
- test_count_zero_book_rate_null（第 300 行）
- test_count_missing_historical_cost_amount_null（第 306 行）
- test_count_uses_snapshot_not_current_inventory（第 314 行）
- test_count_date_inclusive_from_to（第 320 行）
- test_count_business_date_cross_year_boundary（第 325 行）
- test_count_invalid_dates_and_reversed_range（第 329 行）
- test_count_accuracy_denominator_and_part_summary（第 335 行）
- test_count_empty_zero_totals_and_null_accuracy（第 342 行）
- test_count_uncounted_draft_excluded_denominator（第 347 行）
- test_count_stable_absolute_net_then_id_sort（第 353 行）
- test_count_filters_exact_part_location（第 361 行）
- test_count_and_provision_invalid_filter_types（第 367 行）
- test_provision_day_90_zero（第 381 行）
- test_provision_day_91_ten_percent（第 385 行）
- test_provision_day_180_ten_percent（第 389 行）
- test_provision_day_181_thirty_percent（第 392 行）
- test_provision_day_365_thirty_percent（第 395 行）
- test_provision_day_366_fifty_percent（第 398 行）
- test_provision_unknown_age_known_cost_zero_and_separate（第 402 行）
- test_provision_missing_cost_null_detail_and_separate_quantity（第 410 行）
- test_provision_empty_zero_and_null_rate（第 418 行）
- test_provision_mixed_weighted_rate_fixed（第 423 行）
- test_provision_rounding_conserves_parts_and_details（第 429 行）
- test_provision_future_date_zero_rate（第 440 行）
- test_new_analytics_and_exports_are_strictly_readonly（第 444 行）
- test_count_csv_columns_row_count_and_json_match（第 452 行）
- test_csv_formula_leading_whitespace_and_tabs_both_reports（第 458 行）
- test_provision_csv_columns_count_and_amount（第 467 行）
- test_new_http_public_read_and_locked_writes（第 473 行）
- test_new_http_invalid_unknown_duplicate_and_date_range（第 480 行）
- test_new_http_csv_bom_disposition_rows_and_filters（第 486 行）
- test_frontend_real_source_panels_download_and_races（第 492 行）
- test_r9_huge_status_conversion_is_readonly_and_atomic（第 501 行）
- test_r9_loans_bucket_quantities_and_amounts_match_summary（第 511 行）

## 实际验证输出

    python -X utf8 -m unittest discover -s tests
    Ran 394 tests in 17.077s
    OK
    HTTP fixture: TCP=0, fallback=437
    rc 0

    v5.11 escaping empty error and stale responses OK
    v5.11 independent backup and success feedback OK
    v5.11 version reload uses last successful parameters OK
    v5.11 frontend OK

## 临时库实测样例

    {"gain_quantity": 2, "loss_quantity": 3, "gain_amount": 4.0, "loss_amount": 6.0, "net_amount": -2.0, "accuracy": 0.3333333333333333}

    {"quantity": 40, "book_amount": 80.0, "book_amount_units": 800000, "provision_amount": 18.0, "provision_amount_units": 180000, "net_realizable": 62.0, "weighted_provision_rate": 0.225, "unknown_age_quantity": 0, "unknown_age_amount": 0.0, "missing_cost_quantity": 0}

    {"quantity": 128, "unknown_age_amount": 256.0, "basis": "unknown", "age_days": null, "second_start_identical": true}

## 保护与验证边界

- 旧测试 26/26 文件字节相同；根数据库及备份仅检查文件元数据，大小和修改时间均一致。
- UTF-8 无 BOM、LF；禁用字面量命中 0；恒真断言命中 0；Node 两个源码语法检查 rc 0。
- THIRD_PARTY_NOTICES.md 追加前缀校验通过。第一轮未运行Git命令；第二轮仅按用户授权执行Git只读检查，没有暂存、提交、打包或发布。
- 本机回环 TCP 受限，HTTP 夹具使用进程内标准 HTTP 字节流；真实 TCP、桌面及手机像素布局未验证。未执行十万条流水性能压测，已验证查询范围、次数和索引计划。
