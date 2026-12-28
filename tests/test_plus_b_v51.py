"""B-v5.1 独立复审反例。所有数据及升级前备份均在临时目录。"""
import json
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from server import AppError, ConflictError, WarehouseStore, build_server

if __package__:
    from .http_fixture import http_connection
else:
    from http_fixture import http_connection


class PlusReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'review.db'
        self.restart()

    def restart(self):
        self.store = WarehouseStore(self.db, seed=False)

    def query(self, sql, *args):
        with self.store.connect() as conn:
            return [tuple(row) for row in conn.execute(sql, args)]

    def part(self, code='A', stock=0, cost=10, **fields):
        return self.store.create_part(dict(code=code, name='零件' + code, stock=stock, avg_cost=cost, **fields))['id']

    def move(self, part, qty, kind='inbound', **fields):
        return self.store.add_movement(part, dict(kind=kind, quantity=qty, **fields))

    def inventory(self, part):
        return self.query('''SELECT batch,serial_no,expiry_date,status,quantity,unit_cost FROM stock_items
                             WHERE part_id=? AND quantity>0 ORDER BY batch,serial_no,expiry_date,status''', part)

    def stock(self, part):
        return self.query('SELECT stock FROM parts WHERE id=?', part)[0][0]

    def reject(self, fn, *args, status=400, message=None, **kwargs):
        with self.assertRaises(AppError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.status, status)
        if message is not None:
            self.assertIn(message, str(ctx.exception))

    def test_outbound_later_expiry(self):
        part = self.part(stock=1, batch='B', expiry_date='2030-01-01')
        self.move(part, 1, batch='B', expiry_date='2031-01-01')
        version = self.store.current_version()
        self.reject(self.move, part, 2, 'outbound', batch='B', expiry_date='2031-01-01')
        self.assertEqual((self.stock(part), self.store.current_version()), (2, version))
        move = self.move(part, 1, 'outbound', batch='B', expiry_date='2031-01-01')['movement']
        self.assertEqual(self.inventory(part), [('B', '', '2030-01-01', 'available', 1, 10)])
        self.assertEqual((move['batch'], move['expiry_date']), ('B', '2031-01-01'))
        self.assertEqual(self.query('''SELECT i.batch,i.expiry_date,i.quantity,s.quantity FROM movement_items i
                                       JOIN stock_items s ON s.id=i.stock_item_id WHERE i.movement_id=?''', move['id']),
                         [('B', '2031-01-01', 1, 0)])
        self.assertEqual(self.move(part, 1, 'outbound')['movement']['expiry_date'], '2030-01-01')

    def test_loan_return_original_item(self):
        part = self.part(stock=1, batch='B', serial_no='S', expiry_date='2030-01-01')
        self.query("UPDATE stock_items SET received_at='2026-01-01T00:00:00'")
        loan = self.store.create_loan(dict(part_id=part, quantity=1, borrower='甲'))['loan']
        self.move(part, 1, batch='C', unit_cost=30)
        self.restart()
        result = self.store.return_loan(loan['id'])
        self.assertEqual(self.inventory(part)[0], ('B', 'S', '2030-01-01', 'available', 1, 10))
        self.assertEqual(result['part']['avg_cost'], 20)
        self.assertEqual(self.query("SELECT received_at FROM stock_items WHERE quantity>0 AND serial_no='S'"),
                         [('2026-01-01T00:00:00',)])
        self.assertEqual(self.query("SELECT batch,serial_no,expiry_date,amount FROM movements WHERE kind='return'"),
                         [('B', 'S', '2030-01-01', 10)])

    def test_partial_loan_across_expiry(self):
        part = self.part(stock=1, batch='B', serial_no='S', expiry_date='2030-01-01')
        self.move(part, 2, batch='C', serial_no='T', expiry_date='2031-01-01', unit_cost=30)
        loan = self.store.create_loan(dict(part_id=part, quantity=3, borrower='甲'))['loan']
        with patch.object(self.store, '_today', return_value='2030-01-02'):
            first = self.store.return_loan(loan['id'], {'quantity': 2})
            self.assertEqual((first['loan']['status'], first['part']['stock']), ('partial', 1))
            self.assertEqual(self.query('SELECT serial_no,returned_quantity FROM loan_items ORDER BY id'), [('S', 1), ('T', 1)])
            last = self.store.return_loan(loan['id'])
        self.assertEqual((last['loan']['status'], last['part']['stock']), ('returned', 2))
        self.assertEqual(self.inventory(part), [('B', 'S', '2030-01-01', 'expired', 1, 10),
                                                ('C', 'T', '2031-01-01', 'available', 2, 30)])
        # 实物成本仍为 40、30，账面金额按借出时的移动均价分两次转回。
        self.assertEqual(self.query("""SELECT SUM(i.quantity*i.unit_cost) FROM movement_items i
                                       JOIN movements m ON m.id=i.movement_id WHERE m.kind='return'
                                       GROUP BY m.id ORDER BY m.id"""), [(40,), (30,)])
        self.assertEqual(self.query("SELECT amount FROM movements WHERE kind='return' ORDER BY id"), [(46.666666,), (23.333333,)])

    def test_legacy_loan_quarantine(self):
        part = self.part(stock=1, batch='B', serial_no='S', expiry_date='2030-01-01')
        loan = self.store.create_loan(dict(part_id=part, quantity=1, borrower='甲'))['loan']
        self.query('DELETE FROM loan_items WHERE loan_id=?', loan['id'])
        self.store.return_loan(loan['id'])
        self.assertEqual(self.stock(part), 0)
        self.assertEqual(self.inventory(part), [('', '', '', 'quarantine', 1, 10)])

    def test_batch_quarantine_release_restart(self):
        part = self.part()
        line = dict(part_id=part, quantity=1, status='quarantine', unit_cost=10)
        self.store.receive_batch({'lines': [line]})
        self.assertEqual(self.stock(part), 0)
        self.move(part, 1)
        self.restart()
        self.assertEqual(self.inventory(part), [('', '', '', 'available', 1, 10), ('', '', '', 'quarantine', 1, 10)])
        self.store.release_quarantine({'part_id': part})
        self.restart()
        self.assertEqual(self.inventory(part), [('', '', '', 'available', 2, 10)])
        self.assertEqual(self.stock(part), 2)
        self.reject(self.store.receive_batch, {'lines': [line, dict(line, status='unknown')]})
        self.assertEqual(self.inventory(part), [('', '', '', 'available', 2, 10)])
        self.store.receive_batch({'status': 'quarantine', 'lines': [dict(part_id=part, quantity=2),
                                                                   dict(line, status='available')]})
        self.assertEqual(self.stock(part), 3)
        self.assertEqual(self.inventory(part)[1][3:5], ('quarantine', 2))

    def test_adjust_after_expiry(self):
        part = self.part(stock=10)
        old = self.store.list_parts()[0]['version']
        self.query("UPDATE stock_items SET expiry_date='2000-01-01'")
        self.reject(self.store.adjust_stock, part, {'stock': 12, 'version': old}, status=409)
        result = self.store.adjust_stock(part, {'stock': 12})
        self.assertEqual((result['delta'], result['part']['stock']), (12, 12))
        self.assertEqual(self.inventory(part), [('', '', '', 'available', 12, 10), ('', '', '2000-01-01', 'expired', 10, 10)])

    def test_count_rejects_other_batch(self):
        part = self.part(stock=1, batch='B')
        line = dict(part_id=part, batch='B', counted_quantity=7)
        self.reject(self.store.create_count_sheet, {'batch': 'A', 'lines': [line]}, message='批次 B 不在批次 A')
        self.reject(self.store.create_count_sheet, {'batch': 'A', 'lines': [dict(line, batch='A'), line]},
                    message='批次 B 不在批次 A')
        self.reject(self.store.create_count_sheet, {'scope': 'all', 'batch': 'B', 'lines': [line]})
        self.assertEqual(self.store.list_count_sheets(), [])
        self.assertEqual(self.query('SELECT COUNT(*) FROM count_lines'), [(0,)])
        self.assertEqual(self.stock(part), 1)
        self.assertEqual(self.store.create_count_sheet({'batch': 'B', 'lines': [line]})['scope'], 'batch')

    def test_inactive_stock_count_and_alert(self):
        part = self.part(stock=2)
        active = self.part('B', stock=1)
        self.reject(self.store.delete_part, part, status=409)
        # 历史停用实物只能由旧库产生，当前删除入口已禁止该状态。
        self.query('UPDATE parts SET active=0 WHERE id=?', part)
        self.assertEqual(self.query('SELECT stock FROM parts WHERE active=0 AND id=?', part), [(2,)])
        self.restart()
        self.assertEqual([row['part_id'] for row in self.store.create_count_sheet({})['lines']], [active])
        self.assertEqual([row['part_id'] for row in self.store.stock_distribution()], [active])
        self.assertEqual(self.store.analytics()['aging']['total_quantity'], 1)
        self.assertEqual([(row['part_id'], row['quantity']) for row in self.store.alerts()['inactive_stock']], [(part, 2)])
        self.reject(self.move, part, 1, 'outbound', status=404)

    def test_delete_blocks_open_loan_or_count(self):
        part = self.part(stock=1)
        loan = self.store.create_loan(dict(part_id=part, quantity=1, borrower='甲'))['loan']
        with self.assertRaisesRegex(ConflictError, '未归还'):
            self.store.delete_part(part)
        self.store.return_loan(loan['id'])
        self.store.create_count_sheet({})
        with self.assertRaisesRegex(ConflictError, '盘点'):
            self.store.delete_part(part)

    def test_opening_cost_merge(self):
        part = self.part(stock=1, cost=10)
        self.move(part, 1, unit_cost=30)
        self.assertEqual(self.inventory(part), [('', '', '', 'available', 2, 20)])
        self.assertEqual(self.query('SELECT SUM(quantity*unit_cost) FROM stock_items'), [(40,)])

    def test_backfill_all_physical_stock(self):
        quarantine = self.part('Q', stock=10, status='quarantine')
        expired = self.part('E', stock=10, expiry_date='2000-01-01')
        mixed = self.part('M', stock=2, cost=30)
        self.move(mixed, 4, status='quarantine', unit_cost=10)
        self.move(mixed, 4, expiry_date='2000-01-01', unit_cost=10)
        self.assertEqual([self.stock(p) for p in (quarantine, expired, mixed)], [0, 0, 2])
        self.query("UPDATE stock_items SET unit_cost=NULL WHERE status<>'available'")
        for _ in range(2):
            self.restart()
            backups = list(self.db.parent.glob('review.db.bak-v5.1-*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(self.query('SELECT part_id,SUM(quantity*unit_cost) FROM stock_items GROUP BY part_id ORDER BY part_id'),
                             [(quarantine, 100), (expired, 100), (mixed, 140)])
            self.assertEqual(self.query('SELECT status,unit_cost FROM stock_items WHERE part_id=? ORDER BY status', mixed),
                             [('available', 30), ('expired', 10), ('quarantine', 10)])
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute('SELECT status,quantity,unit_cost FROM stock_items WHERE part_id=?',
                                            (quarantine,)).fetchall(), [('quarantine', 10, None)])

    def test_legacy_zero_cost_review(self):
        part = self.part(stock=10, status='quarantine')
        self.query('UPDATE stock_items SET unit_cost=0')
        self.restart()
        self.assertEqual(self.inventory(part)[0][-1], 0)
        self.assertEqual([i['part_id'] for i in self.store.alerts()['zero_cost_review']], [part])

    def test_strict_quantity_and_ids(self):
        part = self.part()
        self.reject(self.move, part, 1.9, location_id=1.9, message='数量 必须是整数')
        for value in (1.9, True, False, '1.9', '01', 2**63):
            with self.subTest(value=value):
                self.reject(self.move, part, value)
                self.reject(self.move, part, 1, location_id=value)
                self.reject(self.move, value, 1)
                self.reject(self.store.receive_batch, {'lines': [dict(part_id=value, quantity=1)]})
        self.assertEqual(self.stock(part), 0)
        self.assertEqual(self.move(part, '1')['part']['stock'], 1)

    def test_reject_invalid_cost(self):
        part = self.part()
        for cost in (-4, float('nan'), float('inf'), '-Infinity', True):
            with self.subTest(cost=cost):
                self.reject(self.part, 'B', stock=1, cost=cost, message='有限的非负金额')
                self.reject(self.move, part, 1, unit_cost=cost, message='有限的非负金额')
                self.reject(self.store.receive_batch, {'lines': [dict(part_id=part, quantity=1, status='quarantine', unit_cost=cost)]},
                            message='有限的非负金额')
        self.assertEqual(self.inventory(part), [])
        self.assertEqual(self.move(part, 1, unit_cost=0)['part']['avg_cost'], 0)

    def test_strict_expiry_inputs(self):
        part = self.part(stock=1)
        self.store.create_location({'code': 'DEST'})
        message = '效期必须是 YYYY-MM-DD'
        for expiry in ('2026-2-01', '2026-02-29', '2026-13-01', '20260201'):
            with self.subTest(expiry=expiry):
                line = dict(part_id=part, quantity=1, expiry_date=expiry)
                self.reject(self.part, 'B', stock=1, expiry_date=expiry, message=message)
                self.reject(self.move, part, 1, expiry_date=expiry, message=message)
                self.reject(self.store.receive_batch, {'lines': [line]}, message=message)
                self.reject(self.store.create_count_sheet, {'lines': [line]}, message=message)
                self.reject(self.store.transfer, dict(line, source_location='DEFAULT', target_location='DEST'), message=message)
                self.reject(self.store.create_loan, dict(line, borrower='甲'), message=message)
                self.reject(self.store.release_quarantine, line, message=message)
        self.assertEqual(self.stock(part), 1)

    def test_legacy_invalid_expiry_quarantine(self):
        part = self.part(stock=1)
        self.query("UPDATE stock_items SET expiry_date='2026-2-01'")
        self.restart()
        self.restart()
        self.assertEqual(self.inventory(part), [('', '', '2026-2-01', 'quarantine', 1, 10)])
        self.assertEqual(self.stock(part), 0)
        self.reject(self.store.release_quarantine, {'part_id': part}, message='历史效期异常')
        self.reject(self.move, part, 1, 'outbound', message='库存不足')
        self.assertEqual(self.store.create_count_sheet({})['lines'][0]['status'], 'quarantine')
        self.assertEqual(self.query("SELECT COUNT(*) FROM audit_logs WHERE action='quarantine'"), [(1,)])

    @staticmethod
    def counted(sheet, quantity):
        return {'lines': [{'line_id': sheet['lines'][0]['id'], 'counted_quantity': quantity}]}

    def test_no_variance_keeps_draft(self):
        self.part(stock=1)
        sheet = self.store.create_count_sheet({})
        version = self.store.current_version()
        with self.assertRaisesRegex(AppError, '无需生成'):
            self.store.generate_count_adjustment(sheet['id'], self.counted(sheet, 1))
        self.assertEqual(self.store.get_count_sheet(sheet['id']), sheet)
        self.assertEqual(self.store.current_version(), version)
        self.assertEqual(self.store.list_count_adjustments(), [])

    def test_adjustment_insert_rollback(self):
        self.part(stock=1)
        sheet = self.store.create_count_sheet({})
        self.query("""CREATE TRIGGER reject_adjustment BEFORE INSERT ON count_adjustments
                      BEGIN SELECT RAISE(ABORT, '模拟登记失败'); END""")
        tables = ('parts', 'stock_items', 'movements', 'movement_items', 'count_sheets', 'count_lines',
                  'count_adjustments', 'audit_logs', 'meta')
        before = {table: self.query('SELECT * FROM ' + table) for table in tables}
        with self.assertRaises(AppError) as ctx:
            self.store.generate_count_adjustment(sheet['id'], self.counted(sheet, 0))
        self.assertEqual(str(ctx.exception.__cause__), '模拟登记失败')
        for table in tables:
            self.assertEqual(self.query('SELECT * FROM ' + table), before[table], table)

    def test_variance_frozen_after_repricing(self):
        part = self.part(stock=2, cost=10)
        sheet = self.store.create_count_sheet({})
        posted = self.store.post_count_sheet(sheet['id'], self.counted(sheet, 0))
        line = posted['lines'][0]
        self.assertEqual((line['unit_cost'], line['amount']), (10, 20))
        self.assertEqual(self.query("SELECT id,amount FROM movements WHERE kind='adjustment'"), [(line['movement_id'], 20)])
        self.assertEqual(self.move(part, 1, unit_cost=30)['part']['avg_cost'], 30)
        self.assertEqual(self.store.count_variance(sheet['id'])['totals']['loss_amount'], 20)
        adj = self.store.generate_count_adjustment(sheet['id'])['adjustment']
        self.assertEqual(adj['loss_amount'], 20)
        self.assertEqual(adj['lines'][0]['movement_id'], line['movement_id'])
        self.store.reverse_count_adjustment(adj['id'])
        self.assertEqual(self.query("SELECT quantity,unit_cost,amount FROM movements WHERE kind='reversal'"), [(2, 10, 20)])
        self.assertEqual(self.stock(part), 3)
        self.assertEqual(self.store.count_variance(sheet['id'])['totals']['loss_amount'], 20)

    def test_legacy_variance_snapshot(self):
        part = self.part(stock=2, cost=10)
        sheet = self.store.create_count_sheet({})
        self.store.post_count_sheet(sheet['id'], self.counted(sheet, 0))
        self.move(part, 1, unit_cost=30)
        draft = self.store.create_count_sheet({})
        for column in ('unit_cost', 'amount', 'movement_id'):
            self.query('ALTER TABLE count_lines DROP COLUMN ' + column)
        self.restart()
        self.assertEqual(self.store.get_count_sheet(draft['id'])['status'], 'draft')
        entry = self.store.count_variance(sheet['id'])['losses'][0]
        self.assertEqual((entry['unit_cost'], entry['amount']), (10, 20))
        self.assertEqual(self.query('SELECT kind,amount FROM movements WHERE id=?', entry['movement_id']), [('adjustment', 20)])
        self.assertEqual(self.store.generate_count_adjustment(sheet['id'])['adjustment']['loss_amount'], 20)

    def test_request_id_binds_part_and_operation(self):
        a, b = self.part('甲'), self.part('乙')
        req = '同一请求'
        first = self.move(a, 10, request_id=req)
        self.reject(self.move, b, 20, request_id=req, status=409)
        self.reject(self.move, a, 10, 'outbound', request_id=req, status=409)
        self.reject(self.store.receive_batch, dict(lines=[dict(part_id=a, quantity=10)], request_id=req), status=409)
        self.reject(self.store.create_loan, dict(part_id=a, quantity=10, request_id=req, borrower='甲'), status=409)
        self.assertEqual((self.stock(a), self.stock(b)), (10, 0))
        self.move(a, 1)
        self.restart()
        self.assertEqual(self.move(a, 10, request_id=req), dict(first, idempotent=True))
        self.assertEqual(self.stock(a), 11)

    def test_batch_replay_all_lines(self):
        a, b = self.part('甲'), self.part('乙')
        lines = [dict(part_id=a, quantity=10), dict(part_id=b, quantity=20)]
        payload = dict(request_id='整单重试', freight=3, lines=lines)
        result = self.store.receive_batch(payload)
        self.assertEqual(len(result['movements']), 2)
        self.restart()
        self.assertEqual(self.store.receive_batch(payload), dict(result, idempotent=True))
        self.reject(self.store.receive_batch, dict(payload, lines=[lines[0], dict(lines[1], status='quarantine')]), status=409)
        self.assertEqual((self.stock(a), self.stock(b)), (10, 20))
        self.assertEqual(self.query('SELECT COUNT(*) FROM movements'), [(2,)])

    def test_loan_transfer_replay_conflicts(self):
        part = self.part(stock=10)
        self.store.create_location({'code': 'DEST'})
        loan = dict(part_id=part, quantity=1, borrower='甲', request_id='借出一')
        transfer = dict(part_id=part, quantity=2, source_location='DEFAULT', target_location='DEST',
                        request_id='调拨一', ref_no='第一单')
        for fn, data, changed in [(self.store.create_loan, loan, dict(loan, borrower='乙')),
                                  (self.store.transfer, transfer, dict(transfer, ref_no='第二单'))]:
            result = fn(data)
            self.assertEqual(fn(data), dict(result, idempotent=True))
            self.reject(fn, changed, status=409)
            self.reject(fn, dict(data, quantity=3), status=409)
        self.assertEqual(self.stock(part), 9)
        self.assertEqual(len(self.store.list_loans()), 1)
        self.assertEqual(len(self.store.recent_transfers()), 1)

    def test_multi_batch_transfer_details(self):
        part = self.part()
        self.store.create_location({'code': 'DEST'})
        self.move(part, 2, batch='B1', unit_cost=10)
        self.move(part, 3, batch='B2', unit_cost=30)
        result = self.store.transfer(dict(part_id=part, source_location='DEFAULT', target_location='DEST', quantity=5))
        self.assertEqual((result['movement']['batch'], result['movement']['quantity']), ('', 5))
        self.restart()
        record = self.store.recent_transfers()[0]
        self.assertEqual(record['batch'], '')
        self.assertEqual([(i['batch'], i['quantity'], i['unit_cost']) for i in record['items']], [('B1', 2, 10), ('B2', 3, 30)])
        self.assertEqual(self.query('''SELECT i.direction,l.code,i.batch,i.quantity,s.quantity FROM movement_items i
                                       JOIN stock_items s ON s.id=i.stock_item_id AND s.location_id=i.location_id
                                       JOIN locations l ON i.location_id=l.id WHERE i.movement_id=? ORDER BY i.id''', record['id']),
                         [('out', 'DEFAULT', 'B1', 2, 0), ('in', 'DEST', 'B1', 2, 2),
                          ('out', 'DEFAULT', 'B2', 3, 0), ('in', 'DEST', 'B2', 3, 3)])

    def test_label_both_codes_fail(self):
        short = self.part('中文')
        long = self.part('中' * 500)
        result = self.store.render_labels({'items': [{'part_id': short}]})
        self.assertIn('仅可扫描二维码', result['warnings'][0])
        self.assertIn('<svg', result['labels_html'])
        self.assertEqual(result['labels_html'].count('<svg'), 1)
        self.assertNotIn('data-symbology="Code128"', result['labels_html'])
        with self.assertRaisesRegex(AppError, '均无法生成') as ctx:
            self.store.render_labels({'items': [{'part_id': short}, {'part_id': long}]})
        self.assertEqual(ctx.exception.status, 400)
        self.reject(self.store.render_labels, {'items': [{'part_id': long}]}, message='均无法生成')

    def test_label_barcode_only_and_both_available(self):
        long = self.part('A' * 300)
        result = self.store.render_labels({'items': [{'part_id': long}]})
        self.assertIn('仅可扫描一维码', result['warnings'][0])
        self.assertIn('仅可扫描一维码', result['html'])
        self.assertEqual(result['labels_html'].count('<svg'), 1)
        self.assertIn('data-symbology="Code128"', result['labels_html'])
        both = self.store.render_labels({'items': [{'part_id': self.part('A')}]})
        self.assertEqual(both['warnings'], [])
        self.assertEqual(both['labels_html'].count('<svg'), 2)

    def label_events(self, scenario):
        result = subprocess.run(['node', str(Path(__file__).with_name('labels_preview.cjs')), scenario],
                                stdout=subprocess.PIPE, encoding='utf-8', check=True, timeout=10)
        return json.loads(result.stdout)

    def test_preview_queue_and_response_order(self):
        self.assertEqual(self.label_events('preview'), ['open', '标签B', 'close', 'open', '标签A', 'print'])

    def test_dashboard_print_requires_all_pages(self):
        self.assertEqual(self.label_events('dashboard'), ['open', '首页', '末页内容', 'print'])

    def test_fifo_same_dimensions(self):
        part = self.part(stock=1)
        old = (date.today() - timedelta(days=200)).isoformat() + 'T00:00:00Z'
        self.query('UPDATE stock_items SET received_at=?', old)
        new = self.move(part, 99)['movement']['items'][0]['received_at']
        self.assertGreater(new, old)
        self.restart()
        self.assertEqual([b['quantity'] for b in self.store.analytics()['aging']['buckets']], [99, 0, 0, 1])
        self.assertEqual(self.store.reports()['aging'][0]['earliest_inbound_at'], old)
        self.assertEqual(self.move(part, 1, 'outbound')['movement']['items'][0]['received_at'], old)
        self.assertEqual(self.query('SELECT quantity, received_at FROM stock_items WHERE part_id=?', part), [(99, new)])
        self.assertEqual(self.store.reports()['aging'][0]['earliest_inbound_at'], new)
        self.assertEqual([b['quantity'] for b in self.store.analytics()['aging']['buckets']], [99, 0, 0, 0])

    def test_fifo_transfer_into_newer_stock(self):
        self.store.create_location({'code': 'DEST'})
        old = (date.today() - timedelta(days=200)).isoformat() + 'T00:00:00Z'
        with patch('server.utc_now', return_value=old):
            part = self.part(stock=1)
        new = self.move(part, 99, location_code='DEST')['movement']['items'][0]['received_at']
        self.store.transfer(dict(part_id=part, source_location='DEFAULT', target_location='DEST', quantity=1))
        self.restart()
        self.assertEqual([b['quantity'] for b in self.store.analytics()['aging']['buckets']], [99, 0, 0, 1])
        taken = self.move(part, 2, 'outbound', location_code='DEST')['movement']['items']
        self.assertEqual([(i['received_at'], i['quantity']) for i in taken], [(old, 1), (new, 1)])
        self.assertEqual(self.store.reports()['aging'][0]['earliest_inbound_at'], new)
        self.assertEqual(self.stock(part), 98)

    def check_rebuild(self, sheet):
        original = self.query("SELECT sql FROM sqlite_master WHERE name='count_lines'")[0][0]
        self.restart()
        backups = list(self.db.parent.glob('review.db.bak-v5.1-*'))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as conn:
            self.assertEqual(conn.execute("SELECT sql FROM sqlite_master WHERE name='count_lines'").fetchone()[0], original)
            self.assertEqual(conn.execute('SELECT status FROM count_sheets').fetchone()[0], 'draft')
        self.assertEqual(self.store.get_count_sheet(sheet['id'])['status'], 'needs_recount')
        self.reject(self.store.post_count_sheet, sheet['id'], self.counted(sheet, 0), status=409)
        self.assertEqual(self.query('PRAGMA foreign_key_check'), [])
        self.restart()
        self.assertEqual(list(self.db.parent.glob('review.db.bak-v5.1-*')), backups)

    def test_backup_missing_part_version(self):
        self.part(stock=1)
        sheet = self.store.create_count_sheet({})
        self.query('ALTER TABLE count_lines DROP COLUMN part_version')
        self.check_rebuild(sheet)
        self.assertIn('part_version', [r[1] for r in self.query('PRAGMA table_info(count_lines)')])

    def test_failed_backup_preserves_draft_and_schema(self):
        self.part(stock=1)
        sheet = self.store.create_count_sheet({})
        self.query('ALTER TABLE count_lines DROP COLUMN part_version')
        epoch = self.store.epoch()
        with patch.object(WarehouseStore, '_backup_before', side_effect=OSError('备份不可写')):
            with self.assertRaisesRegex(OSError, '备份不可写'):
                self.restart()
        self.assertNotIn('part_version', [r[1] for r in self.query('PRAGMA table_info(count_lines)')])
        self.assertEqual(self.query('SELECT id,status FROM count_sheets'), [(sheet['id'], 'draft')])
        self.assertEqual(self.query('SELECT sheet_id,book_quantity FROM count_lines'), [(sheet['id'], 1)])
        self.assertEqual(self.store.epoch(), epoch)

    def test_backup_incomplete_unique_key(self):
        self.part(stock=1)
        sheet = self.store.create_count_sheet({})
        self.query('ALTER TABLE count_lines RENAME TO full_lines')
        self.query('CREATE TABLE count_lines AS SELECT * FROM full_lines')
        self.query('CREATE UNIQUE INDEX partial_dims ON count_lines(sheet_id,part_id,location_id,batch,serial_no)')
        self.query('DROP TABLE full_lines')
        self.check_rebuild(sheet)
        self.assertEqual(self.query("SELECT name FROM pragma_index_info((SELECT name FROM pragma_index_list('count_lines') WHERE [unique]=1)) ORDER BY seqno"),
                         [(k,) for k in ('sheet_id', 'part_id', 'location_id', 'batch', 'serial_no', 'expiry_date', 'status')])

    def check_defaults_backup(self, before, after):
        sql = 'SELECT min_stock, avg_cost FROM parts ORDER BY id'
        self.assertEqual(self.query(sql), before)
        self.restart()
        backups = list(self.db.parent.glob('review.db.bak-v5.1-*'))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute(sql).fetchall(), before)
        self.assertEqual(self.query(sql), after)
        self.restart()
        self.assertEqual(list(self.db.parent.glob('review.db.bak-v5.1-*')), backups)
        self.assertEqual(self.query(sql), after)

    def test_backup_before_min_stock_backfill(self):
        self.part(safe_stock=5, min_stock=0)
        self.check_defaults_backup([(0, 10)], [(5, 10)])

    def test_backup_before_avg_cost_backfill(self):
        self.part(unit_price=10)
        free = self.part('free', unit_price=10, cost=0)
        # 模拟旧版允许均价为空的表，保留同表的合法零成本对照行。
        self.query('ALTER TABLE parts DROP COLUMN avg_cost')
        self.query('ALTER TABLE parts ADD COLUMN avg_cost REAL')
        self.query('UPDATE parts SET avg_cost=0 WHERE id=?', free)
        self.check_defaults_backup([(0, None), (0, 0)], [(0, 10), (0, 0)])

    def test_partial_loan_preserves_value(self):
        part = self.part(stock=1, batch='B', serial_no='S', expiry_date='2030-01-01')
        self.move(part, 1, batch='C', unit_cost=30)
        result = self.store.create_loan(dict(part_id=part, quantity=1, borrower='甲', batch='B'))
        self.assertEqual(result['part']['avg_cost'], 20)
        self.assertEqual(self.query('SELECT unit_cost FROM stock_items WHERE quantity>0'), [(30,)])
        move = result['movement']
        self.assertEqual((move['batch'], move['serial_no'], move['expiry_date'], move['amount']), ('B', 'S', '2030-01-01', 20))
        self.assertEqual(self.query('SELECT unit_cost,book_unit_cost FROM loan_items'), [(10, 20)])
        returned = self.store.return_loan(result['loan']['id'])['part']
        self.assertEqual((returned['stock'], returned['avg_cost']), (2, 20))
        self.assertEqual(self.query('SELECT SUM(quantity*unit_cost) FROM stock_items'), [(40,)])

    def test_delete_requires_empty_physical_stock(self):
        part = self.part(stock=10, status='quarantine')
        self.assertEqual(self.stock(part), 0)
        self.reject(self.store.delete_part, part, require_empty=True, status=409)
        result = self.store.sync({'operations': [dict(type='delete', part_id=part)]})
        self.assertEqual(result['conflicts'][0]['status'], 409)
        with build_server(host='127.0.0.1', port=0, db_path=self.db) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
            worker.start()
            try:
                with closing(http_connection(server)) as client:
                    client.request('DELETE', f'/api/parts/{part}?require_empty=1')
                    response = client.getresponse()
                    self.assertEqual(response.status, 409)
                    self.assertIn('实物库存', response.read().decode('utf-8'))
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(self.store.list_parts()[0]['id'], part)
        self.assertEqual(self.inventory(part), [('', '', '', 'quarantine', 10, 10)])
        empty = self.part('empty')
        self.assertTrue(self.store.delete_part(empty, require_empty=True)['deleted'])

    def test_backup_before_wal_rebuild(self):
        self.part(stock=1)
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            writer.execute('PRAGMA wal_autocheckpoint=0')
            writer.execute('ALTER TABLE count_lines DROP COLUMN part_version')
            writer.commit()
            self.restart()
        backups = list(self.db.parent.glob('review.db.bak-v5.1-*'))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            columns = [r[1] for r in backup.execute('PRAGMA table_info(count_lines)')]
            self.assertIn('serial_no', columns)
            self.assertNotIn('part_version', columns)
            self.assertEqual(backup.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_gain_reversal_uses_original_amount(self):
        part = self.part(stock=1, cost=10)
        sheet = self.store.create_count_sheet({})
        adj = self.store.generate_count_adjustment(sheet['id'], self.counted(sheet, 3))['adjustment']
        self.assertEqual(adj['gain_amount'], 20)
        self.move(part, 3, unit_cost=50)
        self.assertEqual(self.store.list_parts()[0]['avg_cost'], 30)
        self.store.reverse_count_adjustment(adj['id'])
        self.assertEqual(self.query("SELECT unit_cost,amount FROM movements WHERE kind='reversal'"), [(10, 20)])
        self.assertEqual(self.query('SELECT stock,avg_cost FROM parts'), [(4, 40)])
        self.assertEqual(self.query('SELECT SUM(quantity*unit_cost) FROM stock_items'), [(160,)])
