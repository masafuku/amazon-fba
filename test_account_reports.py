import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import account_reports as ar
import ops_finance as of


class TestAccountReports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(of, 'DB_PATH', Path(self.tmp.name) / 'db.sqlite3')
        p.start()
        self.addCleanup(p.stop)
        of.init_ops_tables()
        self.conn = sqlite3.connect(of.DB_PATH)
        ar.init_tables(self.conn)

    def ret(self, order, date='2026-12-13T08:12:38+00:00'):
        return {'return-date': date, 'order-id': order, 'sku': 'S1', 'asin': 'A1', 'product-name': 'Sticker',
                'quantity': '1', 'detailed-disposition': 'SELLABLE', 'reason': 'NOT_AS_DESCRIBED',
                'license-plate-number': 'L1'}

    def test_first_load_is_baseline_then_new_rows_are_reported(self):
        self.assertEqual(ar.save_returns(self.conn, [self.ret('O1')]), 1)
        self.assertEqual(ar.save_returns(self.conn, [self.ret('O1'), self.ret('O2')]), 1)   # O1は重複
        self.conn.commit()
        lines = ar.summary_lines('2000-01-01T00:00:00Z', {'A1': '【サンリオ】シール ポチャッコ'})
        self.assertEqual(lines, ['・返品: シール ポチャッコ 1個（説明と違う・在庫に戻った）'])   # 初回のO1は出さない

    def test_health_line_and_policy_increase(self):
        perf = lambda score, ip: {'accountStatuses': [{'status': 'NORMAL'}], 'performanceMetrics': [{
            'accountHealthRating': {'ahrScore': score, 'ahrStatus': 'WARNED'},
            'receivedIntellectualPropertyComplaints': {'defectsCount': ip}}]}
        ar.save_health(self.conn, perf(194, 1), '2026-12-19')
        ar.save_health(self.conn, perf(200, 2), '2026-12-20')
        self.conn.commit()
        self.assertEqual(ar.summary_lines('2026-12-20T00:00:00Z'), [
            '・健全性 200点（前回+6）・申請できる点数（注意）', '・⚠ 知的財産の申し立てが1件増えた（計2件）'])

    def test_stranded_shown_when_removal_is_near(self):
        row = {'sku': 'K1', 'asin': 'A2', 'product-name': 'Kadomaru', 'date-stranded': '11/24/2026',
               'Date-to-take-auto-removal': '01/25/2027', 'stranded-reason': 'Deleted listing', 'fulfillable-qty': '14'}
        ar.save_stranded(self.conn, [row])
        self.conn.commit()
        self.assertEqual(ar.summary_lines('2000-01-01', today='2026-12-20'), [])          # 36日先・初回
        self.assertEqual(ar.summary_lines('2000-01-01', {'A2': 'かどまるPRO'}, today='2027-01-01'),
                         ['・滞留: かどまるPRO 14個（出品を削除・1/25に自動返送、あと24日）'])

    def test_reimbursement_reversal_line(self):
        ar.save_reimbursements(self.conn, [])   # 表は空のまま → 次が初回扱いにならないよう1行入れる
        self.conn.execute("INSERT INTO fba_reimbursements (reimbursement_id, sku, first_seen) VALUES ('x','x','')")
        ar.save_reimbursements(self.conn, [{'reimbursement-id': 'R1', 'sku': 'S1', 'asin': 'A1', 'reason':
                                            'Reimbursement_Reversal', 'amount-total': '-1.50', 'quantity-reimbursed-total': '-1'}])
        self.conn.commit()
        self.assertEqual(ar.summary_lines('2000-01-01', {'A1': 'パタップ'}),
                         ['・補填: パタップ 1個 −$1.50（補填の取り消し(見つかった)）'])


if __name__ == '__main__':
    unittest.main()
