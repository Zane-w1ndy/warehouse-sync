"""Plus r9 与 v5.11 固定期望回归；全部复用独立临时数据库夹具。"""
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
import csv
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from server import WarehouseStore, AppError
if __package__:
    from . import test_v510 as previous
else:
    import test_v510 as previous


class V511Tests(unittest.TestCase):
    setUp = previous.V510Tests.setUp
    dump = previous.V510Tests.dump
    move = previous.V510Tests.move
    age_stock = previous.V510Tests.age_stock
    loan = previous.V510Tests.loan
    start_http = previous.V510Tests.start_http
    request = previous.V510Tests.request

    def count(self, book, counted, stamp='2032-03-15T12:00:00Z', part=None, batch=None):
        part = part or self.part
        with self.store.connect() as conn:
            serial = conn.execute('SELECT COUNT(*) FROM count_sheets').fetchone()[0]
        batch = batch or 'COUNT' + str(serial)
        if book:
            self.store.add_movement(part, {'kind': 'inbound', 'quantity': book, 'batch': batch, 'unit_cost': 2})
        with patch('server.utc_now', return_value=stamp):
            sheet = self.store.create_count_sheet({'ref_no': 'C'+str(serial), 'lines': [
                {'part_id': part, 'location_id': self.location, 'batch': batch}]})
            self.store.post_count_sheet(sheet['id'], {'lines': [{'line_id': sheet['lines'][0]['id'], 'counted_quantity': counted}]})
        return sheet

    def variance(self):
        return self.store.count_variance_report()

    def huge(self):
        self.age_stock(1, batch='A')
        target = self.store.create_location({'code':'HUGE'})['id']
        self.store.add_movement(self.part, {'kind':'inbound','quantity':1,'location_id':target,'batch':'B','unit_cost':2})
        with self.store.connect() as conn:
            conn.execute('UPDATE stock_items SET quantity=?,receipt_layers=\'[]\'',(2**62,))

    def traced(self, action):
        queries = []
        original = self.store.connect
        @contextmanager
        def connect():
            with original() as conn:
                conn.set_trace_callback(queries.append)
                yield conn
        with patch.object(self.store,'connect',connect):
            result = action()
        return result, queries

    def test_r9_real_startup_backfill_unknown_age_and_idempotent(self):
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET stock=128,avg_cost=2 WHERE id=?',(self.part,))
        self.store.initialize()
        first = self.store.aging()
        row = first['details'][0]
        self.assertEqual((row['basis'],row['age_days'],row['received_date']),('unknown',None,None))
        self.assertEqual((first['totals']['unknown_age_quantity'],first['totals']['unknown_age_amount']),(128,256))
        self.store.initialize()
        self.assertEqual(self.store.aging(),first)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT received_at FROM stock_items').fetchone()[0],'')

    def test_r9_real_startup_infers_history_then_second_start_unchanged(self):
        self.age_stock(91,3)
        with self.store.connect() as conn:
            conn.execute('DELETE FROM stock_items')
            conn.execute('UPDATE parts SET batch=\'B\' WHERE id=?',(self.part,))
        self.store.initialize()
        report = self.store.aging()
        self.assertEqual((report['details'][0]['basis'],report['details'][0]['age_days']),('earliest_inbound_inferred',91))
        self.store.initialize()
        self.assertEqual(self.store.aging(),report)

    def test_r9_old_schema_migration_does_not_invent_receipt_date(self):
        with self.store.connect() as conn:
            conn.execute('UPDATE schema_version SET version=4')
            conn.execute('UPDATE parts SET stock=7,avg_cost=2 WHERE id=?',(self.part,))
            conn.execute('UPDATE locations SET capacity=1 WHERE id=?',(self.location,))
        self.store.initialize()
        report=self.store.aging()
        self.assertEqual((report['details'][0]['basis'],report['details'][0]['age_days']),('unknown',None))
        self.assertEqual(report['totals']['unknown_age_amount'],14)
        self.assertTrue(self.store.location_utilization()['items'][0]['legacy_over_capacity'])
        self.store.initialize()
        self.assertEqual(self.store.aging(),report)

    def test_r9_same_part_two_locations_over_int64_startup_and_queries(self):
        self.huge()
        self.store.initialize()
        report = self.store.dashboard()
        self.assertEqual(report['summary']['total_stock'],9223372036854775808)
        self.assertEqual(report['parts'][0]['stock'],9223372036854775808)
        self.assertEqual(report['summary']['inventory_exceptions'][0]['status'],'aggregate_out_of_int64')
        self.assertEqual(self.store.summary()['total_stock'],2**63)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT typeof(stock) FROM parts WHERE id=?',(self.part,)).fetchone()[0],'integer')
            self.assertEqual([r[0] for r in conn.execute('SELECT quantity FROM stock_items ORDER BY id')],[2**62,2**62])

    def test_r9_same_part_huge_restore_and_second_start(self):
        self.huge()
        data = self.db.read_bytes()
        self.store.restore_from_bytes(data)
        self.store.initialize()
        self.assertEqual(self.store.list_parts()[0]['physical_quantity'],2**63)
        self.assertTrue(self.store.list_parts()[0]['inventory_read_only'])

    def test_r9_over_int64_expired_merge_preserves_integer_details(self):
        self.huge()
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET location_id=?,batch='SAME',expiry_date='2030-01-01',status=CASE WHEN batch='A' THEN 'available' ELSE 'expired' END",(self.location,))
        self.store.initialize()
        with self.store.connect() as conn:
            rows=[tuple(r) for r in conn.execute('SELECT quantity,typeof(quantity),status FROM stock_items ORDER BY id')]
        self.assertEqual(rows,[(2**62,'integer','available'),(2**62,'integer','expired')])
        self.assertEqual(self.store.aging()['totals']['quantity'],2**63)

    def test_r9_date_indexes_work_with_plain_sqlite_connection(self):
        import sqlite3
        from contextlib import closing
        self.age_stock(10)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE movements SET created_at='2032-03-01T16:00:00Z'")
            conn.commit()
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0],'ok')

    def test_r9_huge_business_write_rejected_without_partial_changes(self):
        self.huge()
        before = self.dump()
        for kind in ('inbound','outbound'):
            with self.assertRaises(AppError) as error:
                self.store.add_movement(self.part,{'kind':kind,'quantity':1})
            self.assertEqual(error.exception.status,409)
        self.assertEqual(self.dump(),before)

    def test_r9_repaired_huge_details_restore_writable_cache(self):
        self.huge()
        self.store.initialize()
        with self.store.connect() as conn:
            conn.execute('UPDATE stock_items SET quantity=2')
        self.store.initialize()
        self.assertEqual(self.store.list_parts()[0]['stock'],4)
        self.assertFalse(self.store.list_parts()[0]['inventory_read_only'])
        self.age_stock(1,1,batch='RECOVERED')
        self.assertEqual(self.store.list_parts()[0]['stock'],5)

    def test_r9_new_business_still_rejects_part_limit(self):
        self.age_stock(1,10**9)
        with self.assertRaises(AppError) as error:
            self.age_stock(1,1,batch='NEXT')
        self.assertEqual(error.exception.status,409)
        self.assertEqual(self.store.aging()['totals']['quantity'],10**9)

    def test_r9_unknown_age_cost_and_missing_cost_separate(self):
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET stock=3,avg_cost=2 WHERE id=?',(self.part,))
        self.store.initialize()
        self.age_stock(1,2,batch='MISSING')
        with self.store.connect() as conn:
            conn.execute('UPDATE stock_items SET received_at=\'\',unit_cost=NULL WHERE batch=\'MISSING\'')
            conn.execute('UPDATE movements SET created_at=\'bad\'')
        totals = self.store.aging()['totals']
        self.assertEqual((totals['unknown_age_quantity'],totals['unknown_age_amount'],totals['unknown_age_missing_cost_quantity']),(5,6,2))

    def test_r9_rounding_fixed_conservation_all_groupings(self):
        self.age_stock(1,1,cost=1.00005)
        self.age_stock(31,1,cost=1.00005)
        report = self.store.aging()
        self.assertEqual([r['amount'] for r in sorted(report['details'],key=lambda i:i['age_days'])],[1.0001,1.0])
        self.assertEqual(report['totals']['amount'],2.0001)
        for field in ('details','by_batch','by_location','by_part','items'):
            self.assertEqual(sum(Decimal(str(i['amount'] or 0)) for i in report[field]),Decimal('2.0001'),field)
        self.assertEqual(sum(b['amount_units'] for b in report['items'][0]['buckets']),20001)

    def test_r9_future_receipt_clamped_zero_with_flag(self):
        self.age_stock(-1,2)
        row = self.store.aging()['details'][0]
        self.assertEqual((row['received_date'],row['age_days'],row['bucket'],row['future_received_date']),('2032-03-16',0,'0-30',True))

    def test_r9_legacy_overcapacity_exception_preserves_physical_stock(self):
        self.store.update_location(self.location,{'capacity':1})
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET stock=128 WHERE id=?',(self.part,))
        self.store.initialize()
        row = self.store.location_utilization()['items'][0]
        self.assertEqual((row['quantity'],row['capacity'],row['legacy_over_capacity']),(128,1,True))
        with self.assertRaises(AppError) as error:
            self.age_stock(1,1)
        self.assertEqual(error.exception.status,409)

    def test_r9_dated_aging_never_reads_movement_history(self):
        self.age_stock(10)
        report,queries = self.traced(lambda:self.store.aging(part_id=self.part))
        self.assertEqual(report['totals']['quantity'],1)
        self.assertEqual([q for q in queries if 'FROM movements' in q or 'FROM audit_logs' in q],[])

    def test_r9_missing_aging_history_filtered_to_target_part(self):
        self.age_stock(10)
        with self.store.connect() as conn:
            conn.execute('UPDATE stock_items SET received_at=\'\'')
        report,queries = self.traced(lambda:self.store.aging(part_id=self.part))
        history = [q for q in queries if 'FROM movements' in q]
        self.assertEqual(report['details'][0]['age_days'],10)
        self.assertEqual(len(history),1)
        self.assertIn('m.part_id IN ('+str(self.part)+')',history[0])

    def test_r9_business_date_expression_index_used(self):
        with self.store.connect() as conn:
            plan = [tuple(r) for r in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM movements WHERE date(created_at,'+8 hours')>=?",('2032-03-01',))]
        self.assertIn('idx_movements_business_date',str(plan))
        self.assertNotIn('SCAN movements',str(plan))

    def test_r9_stock_flow_only_one_event_pass(self):
        self.move('2032-03-01',5)
        report,queries = self.traced(lambda:self.store.stock_flow(1))
        self.assertEqual(report['items'][0]['closing_quantity'],5)
        self.assertEqual(len([q for q in queries if 'FROM movements m' in q]),1)

    def test_r9_reports_bulk_earliest_dates(self):
        self.age_stock(10)
        report,queries = self.traced(lambda:self.store.reports())
        self.assertEqual(report['aging'][0]['earliest_inbound_at'],'2032-03-05T12:00:00Z')
        self.assertEqual(len([q for q in queries if 'MIN(received_at)' in q]),1)
        self.assertIn('GROUP BY part_id',next(q for q in queries if 'MIN(received_at)' in q))

    def test_r9_loans_partial_overdue_quantity_and_original_slice_value(self):
        self.age_stock(100,10,cost=20)
        loan = self.loan(40,10)
        self.store.return_loan(loan['id'],{'quantity':4})
        report = self.store.loans_outstanding()
        self.assertEqual((report['summary']['overdue_quantity'],report['summary']['overdue_amount']),(6,120))
        self.assertEqual((report['items'][0]['amount'],report['items'][0]['cost_basis']),(120,'loan_item_unit_cost'))

    def test_r9_loans_missing_slices_cost_is_unknown(self):
        self.age_stock(50,3)
        loan = self.loan(40,3)
        with self.store.connect() as conn:
            conn.execute('DELETE FROM loan_items WHERE loan_id=?',(loan['id'],))
        report = self.store.loans_outstanding()
        self.assertIsNone(report['items'][0]['amount'])
        self.assertEqual(report['summary']['overdue_missing_cost_quantity'],3)

    def test_r9_loans_unknown_status_flag_no_overdue(self):
        self.age_stock(50,3)
        self.loan(40,3)
        with self.store.connect() as conn:
            conn.execute('PRAGMA ignore_check_constraints=ON')
            conn.execute('UPDATE loans SET status=\'legacy\'')
        report = self.store.loans_outstanding()
        self.assertEqual((report['summary']['unknown_status_quantity'],report['summary']['overdue_quantity']),(3,0))
        self.assertEqual(report['items'][0]['bucket'],'unknown')

    def test_r9_loans_pagination_and_full_csv(self):
        self.age_stock(50,5)
        for _ in range(3):
            self.loan(40)
        report = self.store.loans_outstanding(limit=1,offset=1)
        self.assertEqual((len(report['items']),report['totals']['count'],report['has_more']),(1,3,True))
        rows = list(csv.DictReader(io.StringIO(self.store.export_loans_outstanding_csv(limit=1,offset=1))))
        self.assertEqual(len(rows),3)
        self.assertEqual((rows[0]['单位'],rows[0]['状态'],rows[0]['超期']),('个','open','True'))

    def test_r9_loans_sql_excludes_returned(self):
        self.age_stock(50,3)
        loan = self.loan(40,2)
        self.store.return_loan(loan['id'])
        report,queries = self.traced(lambda:self.store.loans_outstanding())
        self.assertEqual(report['items'],[])
        self.assertIn("lo.status<>'returned'",next(q for q in queries if 'FROM loans lo' in q))

    def test_count_gain_fixed_quantity_rate_and_amount(self):
        self.count(10,12)
        row = self.variance()['items'][0]
        self.assertEqual((row['book_quantity'],row['counted_quantity'],row['difference'],row['difference_rate'],row['classification'],row['amount']),(10,12,2,.2,'gain',4))

    def test_count_loss_fixed_quantity_rate_and_amount(self):
        self.count(10,7)
        report = self.variance()
        self.assertEqual((report['items'][0]['difference'],report['items'][0]['classification'],report['items'][0]['net_amount']),(-3,'loss',-6))
        self.assertEqual((report['totals']['loss_quantity'],report['totals']['loss_amount']),(3,6))

    def test_count_equal_zero_and_accuracy_one(self):
        self.count(10,10)
        report = self.variance()
        self.assertEqual((report['items'][0]['amount'],report['items'][0]['classification'],report['totals']['accuracy']),(0,'equal',1))

    def test_count_zero_book_rate_null(self):
        self.count(0,2)
        row = self.variance()['items'][0]
        self.assertIsNone(row['difference_rate'])
        self.assertEqual((row['book_quantity'],row['difference']),(0,2))

    def test_count_missing_historical_cost_amount_null(self):
        self.count(5,6)
        with self.store.connect() as conn:
            conn.execute('UPDATE count_lines SET unit_cost=NULL,amount=NULL')
        report = self.variance()
        self.assertIsNone(report['items'][0]['amount'])
        self.assertEqual((report['items'][0]['cost_basis'],report['totals']['missing_cost_quantity']),('unknown',1))

    def test_count_uses_snapshot_not_current_inventory(self):
        sheet = self.count(5,6)
        self.store.add_movement(self.part,{'kind':'inbound','quantity':20,'batch':'COUNT0'})
        row = self.variance()['items'][0]
        self.assertEqual((row['sheet_id'],row['book_quantity'],row['difference']),(sheet['id'],5,1))

    def test_count_date_inclusive_from_to(self):
        self.count(5,6,'2032-03-14T16:00:00Z')
        self.assertEqual(self.store.count_variance_report('2032-03-15','2032-03-15')['totals']['line_count'],1)
        self.assertEqual(self.store.count_variance_report('2032-03-14','2032-03-14')['items'],[])

    def test_count_business_date_cross_year_boundary(self):
        self.count(5,6,'2031-12-31T16:01:00Z')
        self.assertEqual(self.store.count_variance_report('2032-01-01','2032-01-01')['items'][0]['count_date'],'2032-01-01')

    def test_count_invalid_dates_and_reversed_range(self):
        for start,end in [('2032-02-30',''),('20320315',''),('2032-03-16','2032-03-15'),('','invalid')]:
            with self.subTest(start=start,end=end),self.assertRaises(AppError) as error:
                self.store.count_variance_report(start,end)
            self.assertEqual(error.exception.status,400)

    def test_count_accuracy_denominator_and_part_summary(self):
        for book,counted in [(5,6),(5,4),(5,5)]:
            self.count(book,counted)
        report = self.variance()
        self.assertEqual(report['totals']['accuracy'],1/3)
        self.assertEqual((report['by_part'][0]['gain_amount'],report['by_part'][0]['loss_amount'],report['by_part'][0]['net_amount']),(2,2,0))

    def test_count_empty_zero_totals_and_null_accuracy(self):
        report = self.variance()
        self.assertEqual((report['items'],report['by_part'],report['totals']['net_amount']),([],[],0))
        self.assertIsNone(report['totals']['accuracy'])

    def test_count_uncounted_draft_excluded_denominator(self):
        self.store.create_count_sheet({})
        report = self.variance()
        self.assertEqual((report['uncounted_lines'],report['totals']['line_count']),(1,0))
        self.assertIsNone(report['totals']['accuracy'])

    def test_count_stable_absolute_net_then_id_sort(self):
        second = self.store.create_part({'code':'P2','name':'第二'})['id']
        third = self.store.create_part({'code':'P3','name':'第三'})['id']
        self.count(5,6,part=second)
        self.count(5,3,part=third)
        self.count(5,4)
        self.assertEqual([i['part_id'] for i in self.variance()['by_part']],[third,self.part,second])

    def test_count_filters_exact_part_location(self):
        self.count(5,6)
        other = self.store.create_location({'code':'OTHER'})['id']
        self.assertEqual(self.store.count_variance_report(location_id=other)['items'],[])
        self.assertEqual(self.store.count_variance_report(part_id=self.part,location_id=self.location)['totals']['gain_quantity'],1)

    def test_count_and_provision_invalid_filter_types(self):
        for fn in (self.store.count_variance_report,self.store.inventory_provision):
            for kw in ({'part_id':'bad'},{'location_id':True},{'part_id':0},{'location_id':1.5}):
                with self.subTest(fn=fn.__name__,kw=kw),self.assertRaises(AppError) as error:
                    fn(**kw)
                self.assertEqual(error.exception.status,400)
            with self.assertRaises(AppError) as error:
                fn(part_id=99999)
            self.assertEqual(error.exception.status,404)

    def provision_at(self,age):
        self.age_stock(age,10,cost=2)
        return self.store.inventory_provision()

    def test_provision_day_90_zero(self):
        r = self.provision_at(90)
        self.assertEqual((r['totals']['book_amount'],r['totals']['provision_amount'],r['totals']['net_realizable']),(20,0,20))

    def test_provision_day_91_ten_percent(self):
        r = self.provision_at(91)
        self.assertEqual((r['totals']['weighted_provision_rate'],r['totals']['provision_amount']),(.1,2))

    def test_provision_day_180_ten_percent(self):
        self.assertEqual(self.provision_at(180)['totals']['provision_amount'],2)

    def test_provision_day_181_thirty_percent(self):
        self.assertEqual(self.provision_at(181)['totals']['provision_amount'],6)

    def test_provision_day_365_thirty_percent(self):
        self.assertEqual(self.provision_at(365)['totals']['provision_amount'],6)

    def test_provision_day_366_fifty_percent(self):
        r = self.provision_at(366)
        self.assertEqual((r['totals']['provision_amount'],r['totals']['net_realizable']),(10,10))

    def test_provision_unknown_age_known_cost_zero_and_separate(self):
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET stock=3,avg_cost=2 WHERE id=?',(self.part,))
        self.store.initialize()
        r = self.store.inventory_provision()
        self.assertEqual((r['totals']['unknown_age_quantity'],r['totals']['unknown_age_amount'],r['totals']['provision_amount']),(3,6,0))
        self.assertEqual(r['details'][0]['provision_basis'],'unknown_age')

    def test_provision_missing_cost_null_detail_and_separate_quantity(self):
        self.age_stock(366,3)
        with self.store.connect() as conn:
            conn.execute('UPDATE stock_items SET unit_cost=NULL')
        r = self.store.inventory_provision()
        self.assertEqual((r['totals']['book_amount'],r['totals']['provision_amount'],r['totals']['missing_cost_quantity']),(0,0,3))
        self.assertIsNone(r['details'][0]['provision_amount'])

    def test_provision_empty_zero_and_null_rate(self):
        r = self.store.inventory_provision()
        self.assertEqual((r['items'],r['totals']['book_amount'],r['totals']['net_realizable']),([],0,0))
        self.assertIsNone(r['totals']['weighted_provision_rate'])

    def test_provision_mixed_weighted_rate_fixed(self):
        self.age_stock(90,10,batch='A')
        self.age_stock(366,10,batch='B')
        r = self.store.inventory_provision()
        self.assertEqual((r['totals']['book_amount'],r['totals']['weighted_provision_rate'],r['totals']['provision_amount']),(40,.25,10))

    def test_provision_rounding_conserves_parts_and_details(self):
        self.age_stock(91,1,cost=1.00005)
        other = self.store.create_part({'code':'P2','name':'尾差'})['id']
        with patch('server.utc_now',return_value='2031-12-15T12:00:00Z'):
            self.store.add_movement(other,{'kind':'inbound','quantity':1,'unit_cost':1.00005})
        r = self.store.inventory_provision()
        self.assertEqual((r['totals']['book_amount'],r['totals']['provision_amount']),(2.0001,.2))
        self.assertEqual(sum(i['provision_amount_units'] for i in r['items']),2000)
        self.assertEqual(sum(i['provision_units'] or 0 for i in r['details']),2000)
        self.assertEqual(sum(Decimal(str(i['net_realizable'])) for i in r['items']),Decimal('1.8001'))

    def test_provision_future_date_zero_rate(self):
        r = self.provision_at(-1)
        self.assertEqual((r['details'][0]['future_received_date'],r['totals']['provision_amount']),(True,0))

    def test_new_analytics_and_exports_are_strictly_readonly(self):
        self.count(5,6)
        self.age_stock(181,2)
        before = self.dump()
        self.variance();self.store.inventory_provision()
        self.store.export_count_variance_csv();self.store.export_inventory_provision_csv()
        self.assertEqual(self.dump(),before)

    def test_count_csv_columns_row_count_and_json_match(self):
        self.count(5,6)
        rows = list(csv.reader(io.StringIO(self.store.export_count_variance_csv())))
        self.assertEqual(rows[0],['盘点ID','明细ID','单号','盘点日期','单据状态','零件ID','编码','名称','单位','库位ID','库位','批次','序列号','效期','库存状态','理论数量','实盘数量','差异数量','差异率','分类','单位成本','差异金额','净差异金额','成本缺失','成本依据','差异金额万分之一元'])
        self.assertEqual((len(rows),rows[1][17],rows[1][21]),(2,'1','2.0'))

    def test_csv_formula_leading_whitespace_and_tabs_both_reports(self):
        self.count(5,6)
        for prefix in (' =','\t+',' \t@','-'):
            with self.store.connect() as conn:
                conn.execute('UPDATE parts SET name=?',(prefix+'N',))
            for export in (self.store.export_count_variance_csv,self.store.export_inventory_provision_csv):
                rows = list(csv.DictReader(io.StringIO(export())))
                self.assertEqual(rows[0]['名称'],"'"+prefix+'N')

    def test_provision_csv_columns_count_and_amount(self):
        self.age_stock(181,2)
        rows = list(csv.reader(io.StringIO(self.store.export_inventory_provision_csv())))
        self.assertEqual(rows[0],['零件ID','编码','名称','单位','数量','账面金额','账面金额万分之一元','加权计提比例','建议计提金额','计提金额万分之一元','净可变现估值','未知库龄数量','未知库龄金额','缺成本数量'])
        self.assertEqual((len(rows),rows[1][5],rows[1][8]),(2,'4.0','1.2'))

    def test_new_http_public_read_and_locked_writes(self):
        server = self.start_http(locked=True)
        for path in ('count-variance','inventory-provision'):
            self.assertEqual(self.request(server,'/api/analytics/'+path)['items'],[])
            self.assertEqual(self.request(server,'/api/export/'+path+'.csv'),[])
        self.request(server,'/api/counts',401,'POST',{})

    def test_new_http_invalid_unknown_duplicate_and_date_range(self):
        server = self.start_http()
        for path in ('count-variance?from=bad','count-variance?from=2032-03-16&to=2032-03-15','count-variance?part_id=true','inventory-provision?location_id=-1','inventory-provision?part_id=1&part_id=2','inventory-provision?extra=','loans-outstanding?limit=501','loans-outstanding?offset=-1'):
            self.assertIn('error',self.request(server,'/api/analytics/'+path,400))
        self.request(server,'/api/analytics/count-variance?location_id=999',404)

    def test_new_http_csv_bom_disposition_rows_and_filters(self):
        self.count(5,6)
        server = self.start_http()
        self.assertEqual(len(self.request(server,'/api/export/count-variance.csv?from=2032-03-15&to=2032-03-15')),1)
        self.assertEqual(len(self.request(server,'/api/export/inventory-provision.csv?part_id='+str(self.part))),1)

    def test_frontend_real_source_panels_download_and_races(self):
        self.count(5,6)
        self.age_stock(181,2)
        samples = {'variance':self.variance(),'provision':self.store.inventory_provision(),
            'aging':self.store.aging(),'outstanding':self.store.loans_outstanding()}
        run = subprocess.run(['node',str(Path(__file__).with_name('v511_preview.cjs'))],input=json.dumps(samples),capture_output=True,encoding='utf-8',timeout=15)
        self.assertEqual(run.returncode,0,run.stdout+run.stderr)
        self.assertIn('v5.11 frontend OK',run.stdout)

    def test_r9_huge_status_conversion_is_readonly_and_atomic(self):
        self.huge()
        with self.store.connect() as conn:
            conn.execute("UPDATE stock_items SET status='quarantine' WHERE batch='A'")
        before=self.dump()
        with self.assertRaises(AppError) as error:
            self.store.release_quarantine({'part_id':self.part,'batch':'A','quantity':1})
        self.assertEqual(error.exception.status,409)
        self.assertEqual(self.dump(),before)

    def test_r9_loans_bucket_quantities_and_amounts_match_summary(self):
        self.age_stock(100,10,cost=2)
        for days,quantity in ((30,1),(31,2),(61,3),(91,4)):
            self.loan(days,quantity)
        report=self.store.loans_outstanding(limit=1)
        self.assertEqual([(i['bucket'],i['quantity'],i['amount'],i['overdue_quantity']) for i in report['by_bucket']],
            [('not_overdue',1,2,0),('1-30',2,4,2),('31-60',3,6,3),('60+',4,8,4),('unknown',0,0,0)])
        self.assertEqual((report['summary']['quantity'],report['summary']['overdue_quantity'],report['summary']['overdue_amount']),(10,9,18))
        self.assertEqual(sum(i['amount_units'] for i in report['by_bucket']),200000)
        self.assertEqual(sum(i['overdue_amount_units'] for i in report['by_bucket']),180000)
