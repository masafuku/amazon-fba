import unittest

import dashboard_monthly as dm


def ctx():
    return {
        'intl_est': 0.742,
        'item_rows': [{'cid': 'F1', 'n': 1, 'asin': 'A1', 'product': '商品A', 'cost_jpy': 150.0}],
        'alloc': [
            {'n': 1, 'asin': 'A1', 'date': '2026-11-30', 'qty': 2, 'net': 10.0, 'rev': 20.0},   # 月曜
            {'n': 1, 'asin': 'A1', 'date': '2026-12-02', 'qty': 1, 'net': 5.0, 'rev': 10.0},
            {'n': 1, 'asin': 'A1', 'date': None, 'qty': 9, 'net': 99.0, 'rev': 99.0},           # 日付なしは数えない
        ]}


class TestMonthly(unittest.TestCase):
    def test_tables(self):
        t = dm.build_sales_tables(ctx(), 150.0, 1.1, 0.125)
        nov, dec = t['month_summary']
        self.assertEqual((nov['month'], nov['qty'], nov['sales'], nov['amazon_fee']), ('2026-11', 2, 20.0, 10.0))
        self.assertEqual(nov['cost'], 2.2)                       # 1個$1.00 × 1.1 × 2個
        self.assertEqual(nov['duty'], 0.25)                      # 関税は税抜の12.5%
        self.assertEqual(nov['ship'], 1.48)
        self.assertEqual(nov['profit'], round(10 - 2.2 - 1.484 - 0.25, 2))
        self.assertEqual(dec['qty'], 1)
        # 月ごとの合計 = 商品別の合計 = 週別の合計
        for key in ('month_products', 'month_weeks'):
            self.assertAlmostEqual(sum(r['profit'] for r in t[key]), sum(r['profit'] for r in t['month_summary']), places=1)
        self.assertEqual([r['week_start'] for r in t['month_weeks']], ['2026-11-30', '2026-12-01'])   # 11/30(月)と12/2は同じ週だが、12月の分は月初から

    def test_stock(self):
        rows = [{'product': 'P', 'sellable': '3', 'transship': '1', 'receiving': '', 'research': '0', 'home': '2', 'incoming': '5'}]
        self.assertEqual(dm.build_stock_table(rows), [{'product': 'P', 'amazon': 4, 'elsewhere': 7, 'total': 11}])


if __name__ == '__main__':
    unittest.main()
