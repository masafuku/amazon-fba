import csv
import tempfile
import unittest
from pathlib import Path

import dashboard_check as dc


def w(d, name, rows):
    with open(Path(d) / name, 'w', newline='') as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        wr.writeheader()
        wr.writerows(rows)


def make(d, trend_qty=3, stock_total=5):
    w(d, 'month_summary.csv', [{'month': '2026-12', 'qty': 3, 'sales': 30.0, 'profit': 6.0}])
    w(d, 'month_products.csv', [{'month': '2026-12', 'product': 'A', 'qty': 3, 'sales': 30.0}])
    w(d, 'month_weeks.csv', [{'month': '2026-12', 'week_start': '2026-12-01', 'qty': 3, 'sales': 30.0}])
    w(d, 'sales_trend.csv', [{'date': '2026-12-01', 'qty': trend_qty - 1, 'sales': 20.0, 'profit': 4.0},
                             {'date': '2026-12-02', 'qty': 1, 'sales': 10.0, 'profit': 2.0}])
    w(d, 'stock.csv', [{'product': 'A', 'sellable': 3, 'transship': 0, 'receiving': 0, 'research': 0, 'home': 2, 'incoming': 0}])
    w(d, 'month_stock.csv', [{'product': 'A', 'amazon': 3, 'elsewhere': 2, 'total': stock_total}])


class TestCheck(unittest.TestCase):
    def test_all_match(self):
        with tempfile.TemporaryDirectory() as d:
            make(d)
            self.assertEqual(dc.check(Path(d)), [])

    def test_mismatch_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            make(d, trend_qty=4, stock_total=6)
            p = dc.check(Path(d))
            self.assertEqual(len(p), 2)
            self.assertIn('売れた数', p[0])
            self.assertIn('在庫', p[1])

    def test_missing_summary(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(len(dc.check(Path(d))), 1)


if __name__ == '__main__':
    unittest.main()
