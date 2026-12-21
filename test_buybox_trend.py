import unittest
from datetime import datetime, timedelta, timezone

import buybox_trend as bt
import sell_advice as sa

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


def km(d: datetime) -> int:
    return int(d.timestamp() // 60) - bt.KEEPA_EPOCH_MIN


def product(points, cart=(4732, 0)):
    csv = []
    for days_ago, price, ship in points:
        csv += [km(NOW - timedelta(days=days_ago)), price, ship]
    return {'csv': [None] * 18 + [csv], 'stats': {'buyBoxPrice': cart[0], 'buyBoxShipping': cart[1],
                                                 'buyBoxSellerId': 'X', 'buyBoxIsFBA': False}}


class TestAnalyze(unittest.TestCase):
    def test_temporary_low_after_free_shipping(self):
        # ふだん$70(本体$50+送料$20)、1年前に5日だけ安値、29日前から送料無料で$47
        p = product([(400, 5000, 2000), (200, 4500, 0), (195, 5000, 2000), (29, 4732, 0)])
        t = bt.analyze(p, NOW)
        self.assertEqual(t['usual'], 70.0)
        self.assertEqual(t['cart'], 47.32)
        self.assertEqual(t['low_days'], 29)   # NOWが0時なので今日の分はまだ無い
        self.assertEqual(t['low_since'], (NOW - timedelta(days=29)).date().isoformat())
        self.assertEqual((t['past_lows'], t['past_low_max_days']), (1, 5))
        self.assertEqual(t['last_shipping_change'], (NOW - timedelta(days=29)).date().isoformat())

    def test_not_low(self):
        t = bt.analyze(product([(300, 6800, 0)], cart=(6800, 0)), NOW)
        self.assertEqual((t['low_days'], t['past_lows']), (0, 0))

    def test_no_history(self):
        self.assertIsNone(bt.analyze({'csv': []}, NOW))

    def test_morning_line(self):
        trend = {'cart': 47.32, 'is_fba': False, 'cart_shipping': 0.0, 'low_days': 28, 'usual': 69.58,
                 'past_lows': 5, 'past_low_max_days': 7}
        self.assertEqual(sa._line({'kind': '一時的な安値', 'name': 'ボトル クロミ', 'price': 62.83, 'trend': trend}),
                         '・ボトル クロミ: 待つ（カート$47.32（FBM・送料無料）・安値28日目・ふだん$69.58・過去5回は最長7日で戻った）')


if __name__ == '__main__':
    unittest.main()
