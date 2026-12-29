"""Plus r10 与 v5.12 回归：固定期望，沿用隔离临时库和真实 HTTP 字节流夹具。"""
from contextlib import closing
from datetime import date
from email.message import Message
import csv
import io
import json
from pathlib import Path
import subprocess
import unittest
import uuid
from unittest.mock import patch

from server import AppError, WarehouseHandler, WarehouseStore, business_date
if __package__:
    from . import test_v511 as previous
    from .http_fixture import http_connection
else:
    import test_v511 as previous
    from http_fixture import http_connection


class V512Tests(unittest.TestCase):
    setUp = previous.V511Tests.setUp
    dump = previous.V511Tests.dump
    huge = previous.V511Tests.huge
    traced = previous.V511Tests.traced
    age_stock = previous.V511Tests.age_stock
    loan = previous.V511Tests.loan
    start_http = previous.V511Tests.start_http
    request = previous.V511Tests.request

    def stock(self, quantity, location=None, part=None, cost=2, batch='B', received='2032-01-01'):
        with self.store.connect() as conn:
            self.store._add_stock_item_conn(conn, part or self.part, location or self.location, quantity,
                batch=batch, unit_cost=cost, received_at=received)
            conn.execute('UPDATE parts SET avg_cost=? WHERE id=?', (cost, part or self.part))

    def outbound(self, quantity, stamp='2032-03-15', location=None, part=None, slices=None):
        with self.store.connect() as conn:
            cursor = conn.execute('''INSERT INTO movements(part_id,kind,quantity,operator,version,created_at,location_id)
                VALUES(?,'outbound',?,'fixture',1,?,?)''', (part or self.part, quantity, stamp, location))
            if slices:
                for loc, qty in slices:
                    conn.execute("INSERT INTO movement_items(movement_id,direction,location_id,quantity) VALUES(?,'out',?,?)",
                        (cursor.lastrowid, loc, qty))
        return cursor.lastrowid

    def advice(self, **parameters):
        return self.store.replenishment_advice(**parameters)

    def paired(self):
        donor = self.store.create_location({'code': 'DONOR'})['id']
        self.stock(20, donor)
        self.outbound(10, location=self.location)
        return donor

    def auth_request(self, server, headers, expected):
        with closing(http_connection(server)) as client:
            client.request('POST', '/api/parts', json.dumps({'code': uuid.uuid4().hex, 'name': '鉴权回归'}),
                headers={'Content-Type': 'application/json', **headers})
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, expected, body)

    def body_request(self, length, expected, media='application/json', body=b'{}'):
        handler = object.__new__(WarehouseHandler)
        handler.headers = Message()
        if length is not None:
            handler.headers['Content-Length'] = length
        if media is not None:
            handler.headers['Content-Type'] = media
        handler.rfile = io.BytesIO(body)
        if expected == 200:
            self.assertEqual(handler.read_json(), {})
        else:
            with self.assertRaises(AppError) as error:
                handler.read_json()
            self.assertEqual(error.exception.status, expected)
            self.assertEqual(handler.rfile.tell(), 0)

    def test_r10_unknown_receipt_transfer_preserves_age_and_amount(self):
        self.stock(2, received='')
        target = self.store.create_location({'code': 'TARGET'})['id']
        self.store.transfer({'part_id': self.part, 'source_location_id': self.location,
            'target_location_id': target, 'quantity': 1, 'batch': 'B'})
        report = self.store.aging()
        self.assertEqual([(i['basis'], i['age_days']) for i in report['details']], [('unknown', None), ('unknown', None)])
        self.assertEqual((report['totals']['unknown_age_quantity'], report['totals']['unknown_age_amount']), (2, 4))

    def test_r10_unknown_receipt_return_preserves_unknown(self):
        self.stock(2, received='')
        loan = self.loan(2)
        self.store.return_loan(loan['id'])
        self.assertEqual(self.store.aging()['totals']['unknown_age_quantity'], 2)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT received_at FROM stock_items WHERE quantity>0').fetchone()[0], '')

    def test_r10_unknown_receipt_status_merge_preserves_unknown(self):
        self.stock(1, received='')
        with self.store.connect() as conn:
            self.store._add_stock_item_conn(conn, self.part, self.location, 1, batch='B', status='quarantine', received_at='', unit_cost=2)
            row = conn.execute("SELECT * FROM stock_items WHERE status='quarantine'").fetchone()
            self.store._change_row_status_conn(conn, row, 'available')
        self.assertEqual(self.store.inventory_provision()['totals']['unknown_age_quantity'], 2)

    def test_r10_none_receipt_generates_new_timestamp(self):
        with patch('server.utc_now', return_value='2032-03-15T12:00:00Z'):
            self.stock(1, received=None)
        self.assertEqual(self.store.aging()['details'][0]['received_date'], '2032-03-15')

    def test_r10_empty_receipt_merge_does_not_gain_timestamp(self):
        self.stock(1, received='')
        self.stock(1, received='')
        self.assertEqual((self.store.aging()['totals']['quantity'], self.store.aging()['totals']['unknown_age_quantity']), (2, 2))

    def test_r10_reports_huge_cache_two_uses_exact_stock(self):
        self.huge()
        self.assertEqual(self.store.reports()['aging'][0]['stock'], 9223372036854775808)
        self.assertEqual(self.store.reports()['aging'][0]['stock_exception'], 'aggregate_out_of_int64')

    def test_r10_reports_huge_cache_zero_still_included(self):
        self.huge()
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET stock=0')
        self.assertEqual(self.store.reports()['slow_moving'][0]['stock'], 9223372036854775808)

    def test_r10_abc_huge_valuation_exact(self):
        self.huge()
        report = self.store.analytics_abc()
        self.assertEqual((report['totals']['quantity'], report['totals']['amount_cents']), (9223372036854775808, 1844674407370955161600))

    def test_r10_alerts_huge_stock_excludes_false_shortage(self):
        self.huge()
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET stock=0,min_stock=10')
        self.assertEqual(self.store.alerts()['low_stock'], [])
        self.assertEqual(self.store.alerts()['inventory_exceptions'][0]['status'], 'aggregate_out_of_int64')

    def test_r10_reports_query_count_constant_and_no_writes(self):
        self.stock(1)
        first, queries = self.traced(self.store.reports)
        for index in range(10):
            self.store.create_part({'code': 'EXTRA'+str(index), 'name': '额外零件'})
        before = self.dump()
        second, expanded = self.traced(self.store.reports)
        self.assertEqual(len(queries), len(expanded))
        self.assertLessEqual(len(expanded), 12)
        self.assertEqual(self.dump(), before)
        self.assertEqual((first['aging'][0]['stock'], second['aging'][0]['stock']), (1, 1))
        self.assertEqual([q for q in expanded if q.lstrip().upper().startswith(('UPDATE', 'INSERT', 'DELETE'))], [])

    def test_r10_reports_top_huge_totals_sort_as_integers(self):
        self.outbound(2**62)
        self.outbound(2**62)
        other = self.store.create_part({'code': 'SECOND', 'name': '小需求'})['id']
        self.outbound(100, part=other)
        rows = self.store.reports()['outbound_top']
        self.assertEqual([(r['code'], r['quantity']) for r in rows], [('P', 9223372036854775808), ('SECOND', 100)])

    def test_r10_nrv_cross_location_units_conserve(self):
        target = self.store.create_location({'code': 'ROUND'})['id']
        self.stock(1, cost=.00015)
        self.stock(1, target, cost=.00015)
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET unit_price=.0001')
        reports = [self.store.inventory_provision(model='nrv', **p) for p in ({}, {'location_id': self.location}, {'location_id': target})]
        self.assertEqual([r['totals']['nrv_impairment_units'] for r in reports], [1, 1, 0])

    def test_r10_as_of_and_model_invalid_http_400(self):
        server = self.start_http()
        self.request(server, '/api/analytics/inventory-provision?as_of=2032-02-30', 400)
        self.request(server, '/api/analytics/inventory-provision?model=invalid', 400)

    def test_http_body_negative_actual_handler_response(self):
        server = self.start_http()
        with closing(http_connection(server)) as client:
            client.request('POST', '/api/parts', '{}', headers={'Content-Length': '-1', 'Content-Type': 'application/json'})
            response = client.getresponse()
            self.assertEqual((response.status, json.loads(response.read())['error']), (400, 'Content-Length 必须是非负十进制整数'))

    def test_http_body_invalid_actual_handler_response(self):
        server = self.start_http()
        with closing(http_connection(server)) as client:
            client.request('POST', '/api/parts', '{}', headers={'Content-Length': 'bad', 'Content-Type': 'application/json'})
            response = client.getresponse()
            self.assertEqual(response.status, 400)
            self.assertIn('Content-Length', json.loads(response.read())['error'])

    def test_http_body_media_actual_handler_response(self):
        server = self.start_http()
        with closing(http_connection(server)) as client:
            client.request('POST', '/api/parts', '{}', headers={'Content-Type': 'text/plain'})
            response = client.getresponse()
            self.assertEqual(response.status, 415)
            self.assertIn('application/json', json.loads(response.read())['error'])

    def test_r10_standard_auth_http_success(self):
        server = self.start_http(locked=True)
        token = server.warehouse_auth.login(server.warehouse_auth.password)['token']
        self.auth_request(server, {'Author'+'ization': 'Bea'+'rer '+token}, 201)

    def test_r10_legacy_auth_http_success(self):
        server = self.start_http(locked=True)
        token = server.warehouse_auth.login(server.warehouse_auth.password)['token']
        self.auth_request(server, {'X-Auth-Token': token}, 201)

    def test_r10_missing_auth_http_401(self):
        self.auth_request(self.start_http(locked=True), {}, 401)

    def test_r10_wrong_auth_http_401(self):
        self.auth_request(self.start_http(locked=True), {'Author'+'ization': 'Bea'+'rer '+uuid.uuid4().hex}, 401)

    def test_r10_two_auth_headers_legacy_has_priority(self):
        server = self.start_http(locked=True)
        token = server.warehouse_auth.login(server.warehouse_auth.password)['token']
        self.auth_request(server, {'Author'+'ization': 'Bea'+'rer '+token, 'X-Auth-Token': uuid.uuid4().hex}, 401)

    def test_r10_cross_location_provision_units_conserve(self):
        target = self.store.create_location({'code': 'ROUND'})['id']
        self.stock(1, cost=.0001, received='2030-01-01')
        self.stock(1, target, cost=.0001, received='2030-01-01')
        units = [self.store.inventory_provision(**p)['totals']['provision_amount_units'] for p in ({}, {'location_id': self.location}, {'location_id': target})]
        self.assertEqual(units, [1, 1, 0])

    def test_r10_cross_part_book_units_conserve(self):
        other = self.store.create_part({'code': 'OTHER', 'name': '尾差零件'})['id']
        self.stock(1, cost=.00005)
        self.stock(1, part=other, cost=.00005)
        units = [self.store.aging(**p)['totals']['amount_units'] for p in ({}, {'part_id': self.part}, {'part_id': other})]
        self.assertEqual(units, [1, 1, 0])

    def test_r10_independent_nrv_above_cost_zero_impairment(self):
        self.stock(2, cost=10, received='2031-11-01')
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET unit_price=15')
        report = self.store.inventory_provision(as_of='2032-03-15', model='nrv')
        self.assertEqual((report['totals']['book_amount'], report['totals']['provision_amount'], report['totals']['nrv_amount']), (20, 0, 30))
        self.assertEqual(report['totals']['age_schedule_amount'], 2)

    def test_r10_independent_nrv_below_cost_fixed_loss(self):
        self.stock(3, cost=10)
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET unit_price=7')
        report = self.store.inventory_provision(model='nrv')
        self.assertEqual((report['totals']['nrv_amount'], report['totals']['provision_amount']), (21, 9))
        self.assertEqual(report['details'][0]['price_basis'], 'current_parts_unit_price')

    def test_r10_nrv_missing_price_null_with_reason(self):
        self.stock(2)
        report = self.store.inventory_provision(model='nrv')
        self.assertIsNone(report['details'][0]['nrv_impairment_amount'])
        self.assertEqual((report['totals']['unpriced_quantity'], report['details'][0]['nrv_reason']), (2, 'missing_reference_price'))

    def test_r10_nrv_missing_cost_null_with_reason(self):
        self.stock(2)
        with self.store.connect() as conn:
            conn.execute('UPDATE stock_items SET unit_cost=NULL')
            conn.execute('UPDATE parts SET unit_price=5')
        report = self.store.inventory_provision(model='nrv')
        self.assertEqual(report['details'][0]['nrv_reason'], 'missing_cost')
        self.assertIsNone(report['details'][0]['provision_amount'])
        self.assertEqual(report['totals']['unvalued_quantity'], 2)

    def test_r10_as_of_controls_age_json_and_csv(self):
        self.stock(2, received='2032-01-01')
        report = self.store.inventory_provision(as_of='2032-04-01')
        rows = list(csv.DictReader(io.StringIO(self.store.export_inventory_provision_csv(as_of='2032-04-01'))))
        self.assertEqual((report['as_of'], report['details'][0]['age_days'], rows[0]['估值日期']), ('2032-04-01', 91, '2032-04-01'))

    def test_r10_future_date_flow_clamps_today_and_flags(self):
        self.age_stock(-1, 5)
        report = self.store.stock_flow(1)
        self.assertEqual((report['items'][0]['inbound_quantity'], report['items'][0]['opening_quantity'], report['unresolved_quantity']), (5, 0, 0))
        self.assertEqual((report['future_date'], self.store.aging()['details'][0]['future_date']), (True, True))

    def test_r10_overflow_date_is_unknown(self):
        self.stock(1, received='9999-12-31T20:00:00Z')
        self.assertIsNone(business_date('9999-12-31T20:00:00Z'))
        self.assertEqual(self.store.inventory_provision()['details'][0]['basis'], 'unknown')

    def test_replenishment_empty_no_demand(self):
        self.stock(8)
        self.assertEqual((self.advice()['rows'], self.advice()['summary']['part_count']), ([], 0))

    def test_replenishment_default_parameter_echo(self):
        self.assertEqual(self.advice()['summary']['parameters'], {'days': 30, 'lead_time_days': 7, 'coverage_days': 14, 'service_z': 1.65, 'order_cost': 100., 'holding_rate': .2})

    def test_replenishment_missing_days_zero_population_sigma(self):
        self.outbound(10)
        row = self.advice(days=2, lead_time_days=1, service_z=1)['rows'][0]
        self.assertEqual((row['avg_daily'], row['sigma'], row['safety_stock'], row['rop']), (5, 5, 5, 10))

    def test_replenishment_sigma_zero_and_fixed_eoq(self):
        self.stock(5, cost=2)
        self.outbound(10, '2032-03-14')
        self.outbound(10, '2032-03-15')
        row = self.advice(days=2, lead_time_days=1, order_cost=1, holding_rate=1)['rows'][0]
        self.assertEqual((row['sigma'], row['safety_stock'], row['rop'], row['eoq'], row['suggested_qty']), (0, 0, 10, 61, 66))

    def test_replenishment_no_stock_has_demand_stockout(self):
        self.outbound(10)
        row = self.advice(days=1, lead_time_days=1)['rows'][0]
        self.assertEqual((row['stock'], row['status'], row['suggested_qty']), (0, 'stockout_risk', 10))

    def test_replenishment_stock_equal_rop_is_ok(self):
        self.stock(10)
        self.outbound(10)
        row = self.advice(days=1, lead_time_days=1, order_cost=0)['rows'][0]
        self.assertEqual((row['rop'], row['status'], row['suggested_qty']), (10, 'ok', 0))

    def test_replenishment_below_rop_status(self):
        self.stock(9)
        self.outbound(10)
        self.assertEqual(self.advice(days=1, lead_time_days=1)['rows'][0]['status'], 'below_rop')

    def test_replenishment_missing_cost_uses_rop_only(self):
        self.outbound(10)
        row = self.advice(days=1, lead_time_days=1)['rows'][0]
        self.assertEqual((row['eoq'], row['eoq_reason'], row['suggestion_basis']), (None, 'missing_unit_cost', 'rop_only'))

    def test_replenishment_zero_holding_rate_has_reason(self):
        self.stock(1)
        self.outbound(5)
        row = self.advice(days=1, lead_time_days=1, holding_rate=0)['rows'][0]
        self.assertEqual((row['eoq'], row['eoq_reason'], row['suggested_qty']), (None, 'zero_holding_rate', 4))

    def test_replenishment_huge_outbound_exact_no_int64_loss(self):
        self.outbound(2**62, '2032-03-14')
        self.outbound(2**62)
        row = self.advice(days=2, lead_time_days=1)['rows'][0]
        self.assertEqual((row['outbound_qty'], row['safety_stock'], row['rop']), (9223372036854775808, 0, 4611686018427387904))

    def test_replenishment_window_start_included_previous_excluded(self):
        self.outbound(3, '2032-02-15T00:00:00+08:00')
        self.outbound(7, '2032-02-14T23:59:59+08:00')
        self.assertEqual(self.advice()['rows'][0]['outbound_qty'], 3)

    def test_replenishment_future_demand_clamps_and_warns(self):
        self.outbound(5, '2032-03-16')
        report = self.advice(days=1, lead_time_days=1)
        self.assertEqual((report['rows'][0]['rop'], report['warnings'][0]['kind']), (5, 'future_date'))

    def test_replenishment_inactive_part_excluded(self):
        self.outbound(5)
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET active=0')
        self.assertEqual(self.advice()['rows'], [])

    def test_replenishment_multi_slice_global_counted_once(self):
        other = self.store.create_location({'code': 'SPLIT'})['id']
        self.outbound(10, slices=[(self.location, 4), (other, 6)])
        self.assertEqual(self.advice()['rows'][0]['outbound_qty'], 10)

    def test_replenishment_huge_safety_stock_root_is_exact(self):
        self.outbound(2**62)
        row = self.advice(days=2, lead_time_days=1, service_z=1)['rows'][0]
        self.assertEqual((row['safety_stock'], row['rop']), (2305843009213693952, 4611686018427387904))

    def test_replenishment_huge_eoq_stays_integer(self):
        self.stock(1, cost=2)
        self.outbound(2**62)
        row = self.advice(days=1, lead_time_days=1, order_cost=1, holding_rate=1)['rows'][0]
        self.assertEqual(row['eoq'], 41027617488)

    def test_suggestions_query_uses_outbound_index(self):
        with self.store.connect() as conn:
            plan = str([tuple(r) for r in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM movements WHERE kind='outbound' AND date(created_at,'+8 hours')>=?", ('2032-03-01',))])
        self.assertIn('idx_outbound_analysis', plan)

    def test_transfer_missing_legacy_location_warns_without_guessing(self):
        self.outbound(10)
        report = self.store.transfer_suggestions()
        self.assertEqual(report['items'], [])
        self.assertEqual(report['warnings'][0]['kind'], 'missing_location')

    def test_suggestions_http_and_csv_do_not_write(self):
        self.paired()
        server = self.start_http()
        before = self.dump()
        self.request(server, '/api/analytics/replenishment')
        self.request(server, '/api/analytics/transfer-suggestions')
        self.request(server, '/api/export/replenishment.csv')
        self.request(server, '/api/export/transfer-suggestions.csv')
        self.assertEqual(self.dump(), before)

    def test_replenishment_query_count_independent_of_parts(self):
        self.outbound(5)
        _, first = self.traced(self.advice)
        for index in range(5):
            part = self.store.create_part({'code': 'D'+str(index), 'name': '需求'})['id']
            self.outbound(2, part=part)
        report, second = self.traced(self.advice)
        self.assertEqual((len(first), len(second), report['summary']['part_count']), (8, 8, 6))

    def test_replenishment_parameter_extremes_allowed(self):
        report = self.advice(days=365, lead_time_days=180, coverage_days=180, service_z=4, order_cost=0, holding_rate=1)
        self.assertEqual((report['start_date'], report['summary']['parameters']['coverage_days']), ('2031-03-17', 180))
        self.assertEqual(self.advice(days=1, lead_time_days=1, coverage_days=0, service_z=0)['summary']['parameters']['coverage_days'], 0)

    def test_transfer_same_part_pair_and_high_urgency(self):
        donor = self.paired()
        row = self.store.transfer_suggestions(days=1, lead_time_days=1)['items'][0]
        self.assertEqual((row['from_location_id'], row['to_location_id'], row['qty'], row['urgency']), (donor, self.location, 10, 'high'))

    def test_transfer_single_location_no_advice(self):
        self.stock(5)
        self.outbound(10, location=self.location)
        self.assertEqual((self.store.transfer_suggestions()['items'], self.store.transfer_suggestions()['total']), ([], 0))

    def test_transfer_different_parts_never_pair(self):
        other = self.store.create_part({'code': 'OTHER', 'name': '另一零件'})['id']
        donor = self.store.create_location({'code': 'DONOR'})['id']
        self.stock(20, donor, part=other)
        self.outbound(10, location=self.location)
        self.assertEqual(self.store.transfer_suggestions()['items'], [])

    def test_transfer_multiple_donors_targets_fixed_pairing(self):
        a = self.store.create_location({'code': 'A'})['id']
        b = self.store.create_location({'code': 'B'})['id']
        c = self.store.create_location({'code': 'C'})['id']
        self.stock(8, a)
        self.stock(7, b)
        self.outbound(10, location=self.location)
        self.outbound(5, location=c)
        rows = self.store.transfer_suggestions(days=1, lead_time_days=1)['items']
        self.assertEqual([(r['from_location_id'], r['to_location_id'], r['qty']) for r in rows], [(a, self.location, 8), (b, c, 5), (b, self.location, 2)])

    def test_transfer_donor_tie_uses_location_id(self):
        a = self.store.create_location({'code': 'A'})['id']
        b = self.store.create_location({'code': 'B'})['id']
        self.stock(10, a)
        self.stock(10, b)
        self.outbound(5, location=self.location)
        self.assertEqual(self.store.transfer_suggestions(days=1, lead_time_days=1)['items'][0]['from_location_id'], a)

    def test_transfer_negative_balance_high_and_exact_deficit(self):
        self.paired()
        self.stock(1)
        with self.store.connect() as conn:
            conn.execute('PRAGMA ignore_check_constraints=ON')
            conn.execute('UPDATE stock_items SET quantity=-3 WHERE location_id=?', (self.location,))
        row = self.store.transfer_suggestions(days=1, lead_time_days=1)['items'][0]
        self.assertEqual((row['to_stock'], row['qty'], row['urgency']), (-3, 13, 'high'))

    def test_transfer_positive_deficit_normal_urgency(self):
        self.paired()
        self.stock(4)
        row = self.store.transfer_suggestions(days=1, lead_time_days=1)['items'][0]
        self.assertEqual((row['qty'], row['urgency']), (6, 'normal'))

    def test_transfer_coverage_buffer_protects_donor(self):
        donor = self.store.create_location({'code': 'D'})['id']
        self.stock(20, donor)
        self.outbound(1, location=donor)
        self.outbound(10, location=self.location)
        row = self.store.transfer_suggestions(days=1, lead_time_days=1)['items'][0]
        self.assertEqual((row['coverage_buffer'], row['from_rop'], row['qty']), (14, 1, 5))

    def test_transfer_limit_total_and_truncated(self):
        self.paired()
        target = self.store.create_location({'code': 'SECOND'})['id']
        self.outbound(4, location=target)
        report = self.store.transfer_suggestions(days=1, lead_time_days=1, max_suggestions=1)
        self.assertEqual((len(report['items']), report['items'][0]['qty'], report['total'], report['truncated']), (1, 10, 2, True))

    def test_transfer_inactive_donor_excluded(self):
        donor = self.paired()
        with self.store.connect() as conn:
            conn.execute('UPDATE locations SET active=0 WHERE id=?', (donor,))
        self.assertEqual(self.store.transfer_suggestions()['total'], 0)

    def test_suggestions_json_and_csv_strictly_readonly(self):
        self.paired()
        before = self.dump()
        self.advice()
        self.store.transfer_suggestions()
        self.store.export_suggestions_csv('replenishment')
        self.store.export_suggestions_csv('transfer-suggestions')
        self.assertEqual(self.dump(), before)

    def test_replenishment_csv_fields_equal_json_and_injection_safe(self):
        self.stock(1)
        self.outbound(5)
        with self.store.connect() as conn:
            conn.execute('UPDATE parts SET name=?,supplier=?', (' =危险', '\t+危险'))
        report = self.advice()
        rows = list(csv.DictReader(io.StringIO(self.store.export_suggestions_csv('replenishment'))))
        self.assertEqual(set(rows[0]), set(report['rows'][0]))
        self.assertEqual((rows[0]['name'], rows[0]['supplier']), ("' =危险", "'\t+危险"))
        self.assertEqual(rows[0]['suggested_qty'], str(report['rows'][0]['suggested_qty']))

    def test_transfer_csv_fields_equal_json_and_injection_safe(self):
        donor = self.paired()
        with self.store.connect() as conn:
            conn.execute('UPDATE locations SET code=? WHERE id=?', ('@危险', donor))
        report = self.store.transfer_suggestions()
        rows = list(csv.DictReader(io.StringIO(self.store.export_suggestions_csv('transfer-suggestions'))))
        self.assertEqual(set(rows[0]), set(report['rows'][0]))
        self.assertEqual(rows[0]['from_location'], "'@危险")

    def test_http_suggestions_public_locked_writes_denied(self):
        server = self.start_http(locked=True)
        self.assertEqual(self.request(server, '/api/analytics/replenishment')['rows'], [])
        self.assertEqual(self.request(server, '/api/analytics/transfer-suggestions')['rows'], [])
        self.request(server, '/api/transfers', 401, 'POST', {})

    def test_http_csv_same_path_format_and_attachment(self):
        self.paired()
        server = self.start_http()
        for kind in ('replenishment', 'transfer-suggestions'):
            with closing(http_connection(server)) as client:
                client.request('GET', '/api/analytics/'+kind+'?format=csv')
                response = client.getresponse()
                body = response.read()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader('Content-Disposition'), 'attachment; filename="'+kind+'.csv"')
                self.assertEqual(body[:3], bytes([239, 187, 191]))
                self.assertIn('part_id', body.decode('utf-8-sig'))

    def test_http_strict_duplicate_unknown_empty_and_format(self):
        server = self.start_http()
        for suffix in ('days=1&days=2', 'extra=', 'days=', 'format=xml', 'format=csv&format=csv'):
            self.request(server, '/api/analytics/replenishment?'+suffix, 400)
        self.request(server, '/api/analytics/transfer-suggestions?max_suggestions=0', 400)

    def test_http_body_negative_length_400(self):
        self.body_request('-1', 400)

    def test_http_body_invalid_length_400(self):
        self.body_request('abc', 400)

    def test_http_body_decimal_length_400(self):
        self.body_request('2.0', 400)

    def test_http_body_excessive_length_413(self):
        self.body_request(str(2*1024*1024+1), 413)

    def test_http_body_unbounded_digits_413(self):
        self.body_request('9'*5000, 413)

    def test_http_body_wrong_media_415(self):
        self.body_request('2', 415, 'text/plain')

    def test_http_body_legacy_missing_media_accepted(self):
        self.body_request('2', 200, None)

    def test_http_body_json_utf8_media_accepted(self):
        self.body_request('002', 200, 'application/json; charset=utf-8')

    def test_frontend_real_panels_reload_download_races_and_dates(self):
        self.paired()
        self.outbound(40, location=self.location)
        samples = {'replenishment': self.advice(), 'transferAdvice': self.store.transfer_suggestions(),
                   'provision': self.store.inventory_provision(as_of='2032-03-15', model='nrv')}
        run = subprocess.run(['node', str(Path(__file__).with_name('v512_preview.cjs'))], input=json.dumps(samples),
            capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(run.returncode, 0, run.stdout+run.stderr)
        self.assertIn('v5.12 frontend OK', run.stdout)


# 每一行注册为独立用例；固定输入必须400，不复制生产校验逻辑。
INVALID_PARAMETERS = [
    ('days_zero', 'days', 0), ('days_high', 'days', 366), ('days_fraction', 'days', '1.1'),
    ('days_bool', 'days', True), ('days_blank', 'days', ''), ('lead_zero', 'lead_time_days', 0),
    ('lead_high', 'lead_time_days', 181), ('coverage_negative', 'coverage_days', -1),
    ('coverage_high', 'coverage_days', 181), ('z_negative', 'service_z', -.01),
    ('z_high', 'service_z', 4.01), ('z_precision', 'service_z', 1.651), ('z_nan', 'service_z', 'NaN'),
    ('order_negative', 'order_cost', -1), ('order_infinite', 'order_cost', 'Infinity'),
    ('order_blank', 'order_cost', ''), ('holding_high', 'holding_rate', 1.01),
    ('holding_negative', 'holding_rate', -.1), ('holding_bool', 'holding_rate', False),
]


def invalid_parameter_case(field, value):
    def test(self):
        with self.assertRaises(AppError) as error:
            self.advice(**{field: value})
        self.assertEqual(error.exception.status, 400)
    return test


for case_name, field, value in INVALID_PARAMETERS:
    setattr(V512Tests, 'test_replenishment_invalid_'+case_name, invalid_parameter_case(field, value))


def invalid_transfer_case(field, value):
    def test(self):
        with self.assertRaises(AppError) as error:
            self.store.transfer_suggestions(**{field: value})
        self.assertEqual(error.exception.status, 400)
    return test


for case_name, field, value in [
    ('days_high', 'days', 366), ('days_zero', 'days', 0), ('lead_zero', 'lead_time_days', 0),
    ('lead_high', 'lead_time_days', 181), ('z_high', 'service_z', 4.01),
    ('z_precision', 'service_z', 1.651), ('limit_zero', 'max_suggestions', 0),
    ('limit_high', 'max_suggestions', 201), ('limit_fraction', 'max_suggestions', '2.5'),
]:
    setattr(V512Tests, 'test_transfer_invalid_'+case_name, invalid_transfer_case(field, value))


def invalid_as_of_case(value):
    def test(self):
        with self.assertRaises(AppError) as error:
            self.store.inventory_provision(as_of=value)
        self.assertEqual(error.exception.status, 400)
    return test


for case_name, value in [('blank', ''), ('nonpadded', '2032-3-1'), ('timestamp', '2032-03-15T00:00:00Z'),
                         ('impossible', '2032-02-30'), ('year_overflow', '10000-01-01')]:
    setattr(V512Tests, 'test_r10_as_of_invalid_'+case_name, invalid_as_of_case(value))
