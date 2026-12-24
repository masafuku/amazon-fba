import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ops_finance
import unit_shipping as us


def ship(cid, start, cost, items):
    return {'shipmentConfirmationId': cid, 'deliveryWindowStart': start, 'intlShippingUsd': cost,
            'items': [{'asin': a, 'sku': a, 'quantity': q} for a, q in items]}


class TestUnitShipping(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p1 = mock.patch.object(ops_finance, 'DB_PATH', Path(self.tmp.name) / 't.sqlite3')
        p2 = mock.patch.object(us, 'DIMS_CACHE', Path(self.tmp.name) / 'dims.json')
        p3 = mock.patch.object(us, '_catalog_dims', side_effect=AssertionError('APIは呼ばない'))
        p4 = mock.patch.object(us, 'SHIPMENT_FIXED_JPY', 0)   # 重さの按分だけを見るテスト。固定費は下で別に見る
        for p in (p1, p2, p3, p4):
            p.start()
            self.addCleanup(p.stop)
        ops_finance.init_ops_tables()
        self.conn = sqlite3.connect(ops_finance.DB_PATH)
        self.addCleanup(self.conn.close)
        # 重さ: 軽いシール(0.01kg)、重い洗剤(0.3kg)。容積重量より重さが大きくなるよう寸法は付けない
        for asin, kg in [('SEAL', 0.01), ('SOAP', 0.3)]:
            self.conn.execute("INSERT INTO agent_candidates (run_id, asin, qualified, data_json, created_at) VALUES ('r', ?, 1, ?, '2026-10-01')",
                              (asin, json.dumps({'weight_kg': kg})))
        self.conn.commit()
        self.ships = [ship('S1', '2026-10-01', 31.0, [('SEAL', 100), ('SOAP', 10)]),   # 請求重量 1kg + 3kg
                      ship('S2', '2026-11-01', 10.0, [('SEAL', 100)])]

    def test_cost_is_split_by_billable_weight_and_sums_to_the_shipment(self):
        rates = us.shipment_rates(self.conn, self.ships, fetch=False)
        self.assertEqual(rates['SOAP'], [('S1', 10, 2.325)])    # 31 × 0.3/4.0
        self.assertEqual(rates['SEAL'], [('S1', 100, 0.0775), ('S2', 100, 0.1)])
        total_s1 = 100 * rates['SEAL'][0][2] + 10 * rates['SOAP'][0][2]
        self.assertAlmostEqual(total_s1, 31.0, places=2)

    def test_fixed_part_is_split_evenly_and_the_rest_by_weight(self):
        with mock.patch.object(us, 'SHIPMENT_FIXED_JPY', 11 * ops_finance.REPORTING_USD_JPY):   # 固定$11
            rates = us.shipment_rates(self.conn, self.ships, fetch=False)
        self.assertEqual(rates['SEAL'][0], ('S1', 100, 0.15))    # 11/110 + 20 × 0.01/4.0
        self.assertEqual(rates['SOAP'][0], ('S1', 10, 1.6))      # 11/110 + 20 × 0.3/4.0
        self.assertAlmostEqual(100 * 0.15 + 10 * 1.6, 31.0, places=2)
        self.assertEqual(rates['SEAL'][1], ('S2', 100, 0.1))     # 固定費が便の送料より大きければ送料全部を均等に

    def test_sold_units_take_the_oldest_shipment_first(self):
        rates = us.shipment_rates(self.conn, self.ships, fetch=False)
        self.assertEqual(us.shipping_for(self.conn, 'SEAL', rates, 0), 0.0775)
        self.assertEqual(us.shipping_for(self.conn, 'SEAL', rates, 99), 0.0775)
        self.assertEqual(us.shipping_for(self.conn, 'SEAL', rates, 100), 0.1)
        self.assertEqual(us.shipping_for(self.conn, 'SEAL', rates, 500), 0.1)   # 売り切った後は最後の便

    def test_lost_units_are_skipped(self):
        self.conn.execute("INSERT INTO ops_events (source_id, event_type, occurred_on, ref, detail) "
                          "VALUES ('x', 'fba_lost', '2026-10-20', 'S1', ?)", (json.dumps({'asin': 'SEAL', 'qty': 40}),))
        self.conn.commit()
        rates = us.shipment_rates(self.conn, self.ships, fetch=False)
        self.assertEqual(us.shipping_for(self.conn, 'SEAL', rates, 60), 0.1)

    def test_not_yet_shipped_uses_the_flat_estimate(self):
        self.assertEqual(us.shipping_for(self.conn, 'NEW', {}, 0), ops_finance.INTL_SHIPPING_PER_UNIT_USD)

    def test_sold_before_ignores_cancels_and_later_orders(self):
        for oid, date, status in [('O1', '2026-10-05T00:00:00Z', 'Shipped'), ('O2', '2026-10-06T00:00:00Z', 'Canceled'),
                                  ('O3', '2026-10-07T00:00:00Z', 'Shipped')]:
            self.conn.execute("INSERT INTO sp_orders (order_id, purchase_date, order_status) VALUES (?, ?, ?)", (oid, date, status))
            self.conn.execute("INSERT INTO sp_order_items (order_id, asin, sku, quantity) VALUES (?, 'SEAL', 'SEAL', 2)", (oid,))
        self.conn.commit()
        self.assertEqual(us.sold_before(self.conn, 'SEAL'), 4)
        self.assertEqual(us.sold_before(self.conn, 'SEAL', '2026-10-07T00:00:00Z'), 2)
        self.assertEqual(us.sold_before(self.conn, 'SEAL', exclude_order='O3'), 2)


if __name__ == '__main__':
    unittest.main()
