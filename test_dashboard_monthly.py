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


def item(date, group, label, jpy='', usd='', status='', level=0, additive=1):
    return {'level': level, 'date': date, 'group': group, 'label': label, 'jpy': jpy, 'usd': usd, 'status': status, 'additive': additive}


class TestMoney(unittest.TestCase):
    def test_money_rows(self):
        items = [
            item('2026-11-11', 'SD仕入れ', '丸進（11/11注文・2件）', jpy=1000),
            item('2026-11-27', 'SD仕入れ', '丸進（11/27注文・1件）', jpy=500),
            item('2026-11-11', 'SD仕入れ', 'ばら ×3', jpy=300, level=1),          # 子の行は数えない
            item('2026-11-09', 'TNK国際送料', 'TNK国際送料 第3便（91個）', jpy=8006, status='見積り'),
            item('2026-11-05', '国内送料', '国内送料 第3便（自宅→TNK）', jpy=1890, status='仮'),
            item('2026-11-25', 'Amazon入金', 'Amazon入金（決済 11/9〜11/23）', jpy=1610, usd=10.0, status='確定'),
            item('2026-11-25', 'Amazon入金', '返金(差引)', jpy=-161, usd=-1.0, level=1),
            item('2026-11-25', 'Amazon入金', '月額プラン料', jpy=-7085, usd=-43.99, level=1),
            item('2026-12-02', '月額', 'Keepa月額（€29）', jpy=5045, status='確定'),
            item('2026-12-06', 'Amazon入金', '入金待ち（進行中の決済・累計に入れない）', jpy=3220, usd=20.0, status='入金待ち', additive=0),
        ]
        rows = {(r['month'], r['key']): r for r in dm.build_money(items, ['2026-11', '2026-12'], 161.0)}
        self.assertEqual(rows[('2026-11', 'purchase_丸進')]['jpy'], 1500)
        self.assertEqual(rows[('2026-11', 'ship_dom')]['note'], '仮を含む')
        self.assertEqual(rows[('2026-11', 'in_paid')]['usd'], 10.0)
        self.assertEqual(rows[('2026-11', 'in_pending')]['usd'], 20.0)     # 入金待ちは、最後に締まった決済の終わりの月(11月)に入れる
        self.assertNotIn(('2026-12', 'in_pending'), rows)
        self.assertEqual(rows[('2026-11', 'refund_storage')]['usd'], 1.0)
        self.assertEqual(rows[('2026-11', 'amazon_plan')]['note'], '決済で実際に引かれた額')
        self.assertEqual(rows[('2026-12', 'keepa_plan')]['jpy'], 5045)
        self.assertEqual(rows[('all', 'usdjpy')]['jpy'], 161.0)


if __name__ == '__main__':
    unittest.main()
