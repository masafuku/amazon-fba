import unittest

import sell_advice as sa


def card(**kw):
    c = {'asin': 'A', 'name': 'ボトル ポチャッコ', 'total': 5, 'at_home': 0, 'price': 69.46, 'be': 43.66,
         'monthly': 15, 'est': False, 'sold': 0, 'isd': 20, 'share': 0.0, 'cover': None, 'mkt_cover': 50,
         'cart': {'fba': True, 'landed': 69.46}, 'drop': [], 'target': 68.46, 'cheaper': 4, 'same': 0,
         'manual': False, 'hold': False, 'kind': '少し下げればカート', 'actionable': True, 'gain': 100}
    c.update(kw)
    return c


class TestSummary(unittest.TestCase):
    def test_cut_line_fbm(self):
        lines = sa.summary_lines(None, cards=[card()])
        self.assertEqual(lines, ['・ボトル ポチャッコ: $69.46→$68.46でカート狙い（安い他社4個・取り分0%・利益$24.80・月販15）'])

    def test_hold_manual_toy_and_ship(self):
        cards = [card(name='カルカット ホワイト', hold=True),
                 card(name='シール MIX', manual=True, price=7.99, kind='今のまま'),
                 card(name='シール ポチャッコ', kind='おもちゃ分類'),
                 card(name='毎日香', kind=sa.SHIP, sold=6, isd=30, total=100, at_home=100)]
        lines = sa.summary_lines(None, cards=cards)
        self.assertEqual(lines, ['・様子見: シール MIX$7.99',
                                 '・おもちゃ1件は売り切り／毎日香は次便12個目安（自宅100個・月6個ペース）'])

    def test_max_two_per_kind_and_rest(self):
        cards = [card(name=f'N{i}', gain=10 - i) for i in range(6)] + [card(name='X', kind='在庫が多い', cover=200, total=30, gain=1)]
        lines = sa.summary_lines(None, cards=cards)
        self.assertEqual(len(lines), 6)   # 少し下げ2 + 在庫1 + 少し下げで埋めて5件 + ほか2件
        self.assertEqual(lines[-1], '・ほか2件')
        self.assertIn('X: 在庫が多い', lines[4])


if __name__ == '__main__':
    unittest.main()
