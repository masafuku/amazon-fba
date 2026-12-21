import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import ops_finance
import order_watch

NOW = datetime(2026, 10, 26, 3, 0, tzinfo=timezone.utc)


def order(order_id, status='Pending', date='2026-10-25T17:01:49Z'):
    return {'AmazonOrderId': order_id, 'OrderStatus': status, 'PurchaseDate': date}


def item(asin='B0FKTF2XVZ', qty=1, title='Sanrio FriXion Ball Knock Set', price=None):
    result = {'ASIN': asin, 'QuantityOrdered': qty, 'Title': title}
    if price is not None:
        result['ItemPrice'] = {'CurrencyCode': 'USD', 'Amount': str(price)}
    return result


class TestOrderWatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(ops_finance, 'DB_PATH', Path(self.tmp.name) / 't.sqlite3')
        self.patch.start()
        fx = mock.patch('pricing_rule.EXCHANGE_RATE', 150.0)   # 期待値は¥150で計算してある
        fx.start()
        self.addCleanup(fx.stop)
        ops_finance.init_ops_tables()
        self.sent = []
        self.orders = []
        self.items = {}
        self.live = {}
        self.pipeline = []
        for name, value in [
            ('fetch_orders', lambda since: self.orders),
            ('fetch_items', lambda order_id: self.items.get(order_id, [item()])),
            ('fetch_live_fulfillable', lambda sku: self.live.get(sku)),
            ('fetch_fees', lambda asin, price: None),   # 本物のAPIは呼ばない(手数料が要るテストは個別に差し替える)
            ('_ship_table', lambda: {}),
        ]:
            p = mock.patch.object(order_watch, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def run_watch(self, **kwargs):
        return order_watch.run(send=self.sent.append, now=NOW, **kwargs)

    def test_first_run_records_existing_orders_without_notifying(self):
        self.orders = [order('A-1', 'Shipped')]
        result = self.run_watch()
        self.assertTrue(result['baseline'])
        self.assertEqual(self.sent, [])
        self.assertEqual(order_watch._state(), {'A-1': 'Shipped'})

    def test_new_order_is_notified_once_with_name_and_time(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders = [order('A-1', 'Shipped'), order('A-2')]
        result = self.run_watch()
        self.assertEqual(result['new'], ['A-2'])
        self.assertEqual(self.sent, ['【売れた 10/26 02:01】Sanrio FriXion Ball Knock Set'])
        self.run_watch()
        self.assertEqual(len(self.sent), 1)

    def test_quantity_is_shown_only_when_more_than_one(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2'))
        self.items = {'A-2': [item(qty=3)]}
        self.run_watch()
        self.assertIn('Sanrio FriXion Ball Knock Set ×3', self.sent[0])

    def test_price_is_shown_when_amazon_returns_it(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2', 'Unshipped'))
        self.items = {'A-2': [item(qty=2, price='13.98')]}
        self.run_watch()
        self.assertEqual(self.sent[0], '【売れた 10/26 02:01】Sanrio FriXion Ball Knock Set ×2 $13.98')

    def test_pending_price_falls_back_to_listing_price_as_planned(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2'))
        self.items = {'A-2': [{**item(qty=2), 'SellerSKU': 'SKU-1'}]}
        with mock.patch.object(order_watch, 'fetch_listing_price', return_value=6.99):
            self.run_watch()
        self.assertEqual(self.sent[0], '【売れた 10/26 02:01】Sanrio FriXion Ball Knock Set ×2 予定$13.98')

    def test_breakdown_line_shows_payout_cost_duty_shipping_and_both_profits(self):
        import sqlite3
        with sqlite3.connect(ops_finance.DB_PATH) as conn:
            conn.execute("INSERT INTO jp_purchase_records (asin, quantity, amount_jpy) VALUES ('B0FKTF2XVZ', 10, 7150)")
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2', 'Unshipped'))
        self.items = {'A-2': [item(qty=2, price='29.78')]}
        with mock.patch.object(order_watch, 'fetch_fees', return_value=6.0), \
                mock.patch.object(order_watch, '_shipping_usd', return_value=0.5):
            self.run_watch()
        # 2個分: 手取り (14.89-6.00)*2 = 17.78、仕入れ 715*1.1*2 = ¥1,573、関税 715/150*0.125*2 = 1.19、送料 0.5*2 = 1.00
        # 利益 17.78 - 1573/150 - 1.19 = 6.10、送料後 5.10
        first, second = self.sent[0].split('\n')
        self.assertTrue(first.startswith('【売れた 10/26 02:01】Sanrio FriXion Ball Knock Set ×2 $29.78'))
        self.assertEqual(second, '手取$17.78 仕入¥1,573 関税$1.19 送料$1.00 → 利益$6.10(送料後$5.10)')

    def test_breakdown_without_cost_shows_payout_only(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2', 'Unshipped'))
        self.items = {'A-2': [item(price='14.89')]}
        with mock.patch.object(order_watch, 'fetch_fees', return_value=6.0):
            self.run_watch()
        self.assertTrue(self.sent[0].endswith('\n手取$8.89 仕入-(原価なし)'))

    def test_sold_message_ends_with_remaining_stock_but_cancel_does_not(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders = [order('A-1', 'Shipped'), order('A-2')]
        with mock.patch.object(order_watch, 'stock_text', lambda it, rows=None: ' → 残り12個（約6日分）'):
            self.run_watch()
        self.assertEqual(self.sent, ['【売れた 10/26 02:01】Sanrio FriXion Ball Knock Set → 残り12個（約6日分）'])
        self.orders = [order('A-1', 'Shipped'), order('A-2', 'Canceled')]
        with mock.patch.object(order_watch, 'stock_text', lambda it, rows=None: ' → 残り12個（約6日分）'):
            self.run_watch()
        self.assertNotIn('残り', self.sent[1])

    def test_sold_message_is_still_sent_when_stock_lookup_fails(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders = [order('A-1', 'Shipped'), order('A-2')]
        with mock.patch.object(order_watch.stock_ledger, 'stock_pipeline', side_effect=RuntimeError('db')):
            self.run_watch()
        self.assertEqual(self.sent, ['【売れた 10/26 02:01】Sanrio FriXion Ball Knock Set'])

    def test_shipped_is_silent_but_cancel_is_notified(self):
        self.orders = [order('A-1', 'Pending')]
        self.run_watch()
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.assertEqual(self.sent, [])
        self.assertEqual(order_watch._state(), {'A-1': 'Shipped'})
        self.orders = [order('A-1', 'Canceled')]
        self.run_watch()
        self.assertEqual(self.sent[0], '【⚠ キャンセル 10/26 12:00】Sanrio FriXion Ball Knock Set')

    def test_change_to_pending_is_recorded_silently(self):
        self.orders = [order('A-1', 'Unshipped')]
        self.run_watch()
        self.orders = [order('A-1', 'Pending')]
        self.run_watch()
        self.assertEqual(self.sent, [])
        self.assertEqual(order_watch._state(), {'A-1': 'Pending'})

    def test_failed_send_is_retried_next_time(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2'))

        def boom(_):
            raise RuntimeError('LINE down')

        with self.assertRaises(RuntimeError):
            order_watch.run(send=boom, now=NOW)
        self.assertNotIn('A-2', order_watch._state())
        self.run_watch()
        self.assertEqual(len(self.sent), 1)

    def test_dry_run_does_not_send_or_record(self):
        self.orders = [order('A-1', 'Shipped')]
        self.run_watch()
        self.orders.append(order('A-2'))
        result = self.run_watch(dry_run=True)
        self.assertEqual(result['new'], ['A-2'])
        self.assertEqual(self.sent, [])
        self.assertNotIn('A-2', order_watch._state())


def pipe_row(asin='B0FKTF2XVZ', fba=0, receiving=0, transit=0, sold_30d=0, in_stock_days=0):
    return {'asin': asin, 'fba_available': fba, 'fc_received_inbound': receiving, 'at_home': 0, 'planned': 0,
            'at_tnk': 0, 'intl_transit': transit, 'sold_30d': sold_30d, 'in_stock_days': in_stock_days}


class TestStockText(unittest.TestCase):
    def text(self, row, live, sku='SKU-1', asin='B0FKTF2XVZ'):
        with mock.patch.object(order_watch, 'fetch_live_fulfillable', lambda s: live):
            return order_watch.stock_text({'ASIN': asin, 'SellerSKU': sku}, {asin: row} if row else {})

    def test_sellable_uses_live_count_and_shows_receiving_separately_and_days(self):
        row = pipe_row(fba=99, receiving=2, sold_30d=20, in_stock_days=10)   # 1日2個
        self.assertEqual(self.text(row, live=10), ' → 売れる10個（受領中2個）（約6日分）')   # 在庫データの99は使わない。受領中は別に出す

    def test_falls_back_to_snapshot_and_says_approximately(self):
        self.assertEqual(self.text(pipe_row(fba=8), live=None), ' → 売れる約8個')

    def test_low_stock_gets_warning_mark(self):
        self.assertEqual(self.text(pipe_row(fba=3), live=3), ' → ⚠ 売れる3個')
        self.assertEqual(self.text(pipe_row(fba=4), live=4), ' → 売れる4個')

    def test_receiving_only_is_not_counted_as_sellable_and_warns(self):
        # 受領が止まった分(受領中12)だけの商品は「売れる0個」。残り13個と出して売れる数を多く見せない
        self.assertEqual(self.text(pipe_row(fba=1, receiving=12), live=0), ' → ⚠ 売れる0個（受領中12個）')

    def test_zero_stock_shows_transit_or_warns_when_none(self):
        self.assertEqual(self.text(pipe_row(transit=10), live=0), ' → 在庫は輸送中（10個）')
        self.assertEqual(self.text(pipe_row(), live=0), ' → ⚠ 在庫0（輸送中なし）')

    def test_unknown_product_or_error_gives_empty_text(self):
        self.assertEqual(self.text(None, live=5), '')
        with mock.patch.object(order_watch, 'fetch_live_fulfillable', side_effect=RuntimeError('x')):
            self.assertEqual(order_watch.stock_text({'ASIN': 'A', 'SellerSKU': 'S'}, {'A': pipe_row()}), '')


if __name__ == '__main__':
    unittest.main()
