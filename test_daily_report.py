import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import daily_report as dr
import ops_finance
import stock_ledger as sl

NOW = datetime(2026, 11, 11, 23, 0, tzinfo=timezone.utc)
SINCE = '2026-11-10T11:00:00+00:00'


class TestDailyReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(ops_finance, 'DB_PATH', Path(self.tmp.name) / 't.sqlite3')
        self.patch.start()
        fx = mock.patch('pricing_rule.EXCHANGE_RATE', 150.0)   # 期待値は¥150で計算してある
        fx.start()
        self.addCleanup(fx.stop)
        ops_finance.init_ops_tables()
        c = self.conn = sqlite3.connect(ops_finance.DB_PATH)
        # パタップ ブルー: 原価¥150($1.00)、相場$7.00で手数料 紹介料$1.05+FBA$3.00
        c.execute("INSERT INTO jp_purchase_records (sd_reception_no, product_name, asin, quantity, amount_jpy, received_at) "
                  "VALUES ('R1', '【ナカバヤシ】パタップ ブルー', 'A1', 50, 7500, '2026-10-01')")
        c.execute("INSERT INTO market_prices (asin, buy_box_usd, referral_fee_usd, fba_fee_usd, other_fee_usd) VALUES ('A1', 7.0, 1.05, 3.0, 0)")
        c.execute("INSERT INTO sp_fba_inventory (asin, sku, fulfillable_quantity) VALUES ('A1', 'S1', 40)")
        c.execute("INSERT INTO price_snapshots (snapshot_on, sku, asin, our_price) VALUES ('2026-11-09', 'S1', 'A1', 6.99)")
        c.execute("INSERT INTO ops_events (source_id, event_type, occurred_on, ref) VALUES ('x', 'fba_in_stock', '2026-10-20', 'A1')")
        for oid, price in [('O1', 6.99), ('O2', None)]:   # O2は支払い確定前(金額なし)
            c.execute("INSERT INTO sp_orders (order_id, purchase_date, order_status) VALUES (?, '2026-11-10T16:00:00Z', ?)",
                      (oid, 'Shipped' if price else 'Pending'))
            c.execute("INSERT INTO sp_order_items (order_id, asin, sku, quantity, item_price_usd) VALUES (?, 'A1', 'S1', 1, ?)", (oid, price))
        c.commit()
        p = mock.patch.object(dr.prv.pr, 'INTL_SHIPPING_USD', 0.75)
        p.start()
        self.addCleanup(p.stop)
        inv = mock.patch.object(dr, '_fetch_fba_inventory', return_value=None)   # 本物のAPIを呼ばない
        advice = mock.patch('sell_advice.evaluate', return_value=[])
        advice.start()
        self.addCleanup(advice.stop)
        inv.start()
        self.addCleanup(inv.stop)

    def tearDown(self):
        self.conn.close()
        self.patch.stop()
        self.tmp.cleanup()

    def test_pending_orders_use_the_listing_price_and_estimated_fees(self):
        [item] = dr.sales(self.conn, SINCE)
        self.assertEqual((item['qty'], round(item['revenue'], 2)), (2, 13.98))
        # 国際送料は引かず、原価は税込(CEO 2026-11-16): 6.99 - (1.05/7*6.99 + 3.00) - 1.10*0.125 - 1.10 = 1.70 / 個
        self.assertAlmostEqual(item['profit'], 2 * 1.70, places=1)
        lines = dr.sales_lines([item], {'A1': '【ナカバヤシ】パタップ ブルー'})
        # 送料は便に入っていないので一律の見積り($0.742/個)。送料後 = 3.44 - 1.48
        self.assertEqual(lines[0], '売上 2個 $13.98 → 利益$3.44(送料後$1.96)')
        # 手取り 2*(6.99 - 1.05/7*6.99 - 3.00) = 5.88、仕入れ 150*1.1*2 = ¥330、関税 1.00*0.125*2 = .25
        self.assertEqual(lines[1], '・パタップ ブルー $6.99×2 手取$5.88 仕入¥330 関税.25 送料1.48 → $3.44($1.96)')
        self.assertNotIn('見込み', '\n'.join(lines))

    def test_report_sections_and_new_marks(self):
        with mock.patch.object(sl, 'alerts', return_value=['SDの支払い未確認: 2026-10分 ¥89,772（請求書は発行済み。払ったら paid --month 2026-10 で登録）']):
            text, alerts_now = dr.build_report(SINCE, now=NOW)
            self.assertIn('【朝のまとめ 11/12】', text)
            self.assertIn('1. 新 SDの支払い未確認: 2026-10分 ¥89,772', text)
            self.assertNotIn('paid --month', text)
            self.assertIn('・パタップ ブルー: 2個売れた → 残り40個', text)
            dr.mark_sent(alerts_now)
            text, _ = dr.build_report(SINCE, now=NOW)
            self.assertIn('1. SDの支払い未確認', text)   # 2回目は「新」が付かない

    def test_preorder_priced_item_with_stock_asks_to_restore_the_price(self):
        sl._set_state(self.conn, dr.PREORDER_STATE_KEY, json.dumps({'S1': 'A1', 'S9': 'A9'}))
        self.conn.commit()
        with mock.patch.object(sl, 'alerts', return_value=[]):
            text, _ = dr.build_report(SINCE, now=NOW)
        self.assertIn('パタップ ブルー: 販売開始（40個）→ 価格を通常に戻す', text)
        self.assertNotIn('A9', text)

    def test_reorder_alert_skips_items_already_on_order(self):
        row = {'asin': 'A1', 'name': 'ポチャッコ シール', 'fba_available': 0, 'fc_received_inbound': 5, 'days_of_cover': 8.3,
               'awaiting_supplier': 0, 'domestic_transit': 0, 'at_home': 0, 'planned': 0, 'at_tnk': 0, 'intl_transit': 0}
        with mock.patch.object(sl, 'alerts', return_value=[]):
            lines, _ = dr.todo_lines(self.conn, [row], 0)
            self.assertIn('発注の検討', '\n'.join(lines))
            lines, _ = dr.todo_lines(self.conn, [dict(row, awaiting_supplier=30)], 0)
            self.assertEqual(lines, [])
            # おもちゃに分類された商品は追加で仕入れないので出さない(CEO 2026-12-19)
            lines, _ = dr.todo_lines(self.conn, [dict(row, asin='B0CBDLCCT5')], 0)
            self.assertEqual(lines, [])

    def test_reorder_counts_stock_moving_between_amazon_warehouses(self):
        # 2026-12-23 ルーズリーフ: 販売可能1・倉庫間の移動中28、30日で10個(在庫あり12日)。台帳だけだと1.2日分
        row = {'asin': 'A1', 'name': 'ルーズリーフ', 'fba_available': 1, 'fc_received_inbound': 0, 'days_of_cover': 1.2,
               'sold_30d': 10, 'in_stock_days': 12, 'awaiting_supplier': 0, 'domestic_transit': 0, 'at_home': 0,
               'planned': 0, 'at_tnk': 0, 'intl_transit': 0}
        inv = [{'sku': 'S1', 'asin': 'A1', 'fulfillable': 1, 'inbound': 28, 'moving': 28}]
        pipeline = [row]
        dr.add_amazon_moving(pipeline, inv)
        self.assertEqual(row['days_of_cover'], 34.8)
        with mock.patch.object(sl, 'alerts', return_value=[]):
            lines, _ = dr.todo_lines(self.conn, pipeline, 0)
        self.assertEqual(lines, [])
        # 移動中が少なければ、移動中を足した数で出す
        row = dict(row, days_of_cover=1.2)
        row.pop('amazon_moving', None)
        dr.add_amazon_moving([row], [dict(inv[0], moving=5)])
        with mock.patch.object(sl, 'alerts', return_value=[]):
            lines, _ = dr.todo_lines(self.conn, [row], 0)
        self.assertIn('ルーズリーフ: 残り1個（納品中5個・約7日分）→ 発注の検討', '\n'.join(lines))
        # 今の値が取れない日は台帳のまま
        row = dict(row, days_of_cover=1.2)
        row.pop('amazon_moving', None)
        dr.add_amazon_moving([row], None)
        self.assertEqual(row['days_of_cover'], 1.2)

    def test_evening_without_news_is_not_sent(self):
        with mock.patch.object(sl, 'alerts', return_value=[]):
            text, _ = dr.build_report('2026-11-11T00:00:00+00:00', evening=True, now=NOW)
        self.assertIsNone(text)

    def test_noon_heading_uses_label(self):
        with mock.patch.object(sl, 'alerts', return_value=[]):
            text, _ = dr.build_report(SINCE, evening=True, now=NOW, label='昼')
        self.assertIn('【昼のまとめ 11/12】', text)
        self.assertNotIn('価格（ドライラン', text)

    def test_short_alert_drops_cli_hints(self):
        self.assertEqual(dr.short_alert('ASIN未紐付け: パタップ クリア（受付番号94655926）。出品するならmap-sdで紐付け'),
                         'ASIN未紐付け: パタップ クリア（受付番号94655926）')


if __name__ == '__main__':
    unittest.main()


class TestSuppressedLines(unittest.TestCase):
    def _run(self, responses):
        inv = [{'sku': 'S1', 'asin': 'A1', 'fulfillable': 0, 'inbound': 4},
               {'sku': 'S2', 'asin': 'A2', 'fulfillable': 3, 'inbound': 0},
               {'sku': 'S3', 'asin': 'A3', 'fulfillable': 0, 'inbound': 0}]   # 在庫なしは調べない
        calls = []

        def fake(path, params):
            sku = path.rsplit('/', 1)[1]
            calls.append(sku)
            return responses[sku]
        with mock.patch('sp_api.client._request', side_effect=fake):
            out = dr.suppressed_lines(inv, {'A1': '【サンリオ】ミニマスコット ウサハナ', 'A2': 'パタップ'})
        return out, calls

    def test_not_buyable_with_stock_is_reported(self):
        out, calls = self._run({
            'S1': {'summaries': [{'status': ['DISCOVERABLE']}],
                   'issues': [{'code': 18503, 'severity': 'ERROR'}, {'code': 1, 'severity': 'WARNING'}]},
            'S2': {'summaries': [{'status': ['BUYABLE', 'DISCOVERABLE']}], 'issues': []}})
        self.assertEqual(calls, ['S1', 'S2'])
        self.assertEqual(out, ['出品停止: ミニマスコット ウサハナ（在庫4個）保険の承認が必要（おもちゃ扱い）'])

    def test_unknown_error_and_deleted_listing(self):
        out, _ = self._run({'S1': {'summaries': [{'status': ['DISCOVERABLE']}], 'issues': [{'code': 999, 'severity': 'ERROR'}]},
                            'S2': {'summaries': [{'status': []}], 'issues': []}})
        self.assertEqual(out, ['出品停止: ミニマスコット ウサハナ（在庫4個）Amazonのエラー999',
                               '出品停止: パタップ（在庫3個）理由不明'])
        self.assertEqual(dr.suppressed_lines(None, {}), [])


class TestCumulativeLine(unittest.TestCase):
    def test_reads_last_row(self):   # 前日差は朝ごとの記録(conn)と比べるので、conn なしでは出さない
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'sales_trend.csv').write_text(
                'date,cum_qty,cum_goods,cum_profit_act,cum_paid,cum_recovered\n'
                '2026-12-13,218,441,216.2,2396,1094\n'
                '2026-12-14,221,449,218.4,2396,1107\n')
            self.assertEqual(dr.cumulative_line(d),
                             '累積（12/14まで・221個）仕入れ$449に対し利益$218（49%）\n'
                             '回収 ■■■■■□□□□□ 46%（$2,396のうち$1,107）')

    def test_old_csv_without_columns(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'sales_trend.csv').write_text('date,cum_sales\n2026-12-14,1928\n')
            self.assertIsNone(dr.cumulative_line(d))

    def test_missing_file(self):
        self.assertIsNone(dr.cumulative_line('/nonexistent'))
