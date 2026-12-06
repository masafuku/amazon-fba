import unittest

import dashboard_targets_tax as tt


class TestRestate(unittest.TestCase):
    def target(self):
        return {'cost_usd': 100.0, 'ship_usd': 20.0, 'proceeds_usd': 180.0, 'profit_usd': 60.0, 'roi': 0.5,
                'items': {'A1': {'qty': 2, 'price': 10.0, 'fee': 3.0, 'cost_usd': 100.0}}}

    def test_cost_goes_up_ten_percent_and_duty_is_untouched(self):
        n = tt.restate(self.target(), 1.1, '2026-12-06')
        self.assertEqual(n['cost_usd'], 110.0)
        self.assertEqual(n['ship_usd'], 20.0)           # 関税込みの送料は変えない
        self.assertEqual(n['profit_usd'], 50.0)         # 180 - 110 - 20
        self.assertAlmostEqual(n['roi'], 50 / 130, places=4)
        self.assertEqual(n['items']['A1']['cost_usd'], 110.0)
        self.assertEqual(n['cost_basis'], 'tax_incl')

    def test_second_run_does_nothing(self):
        once = tt.restate(self.target(), 1.1, '2026-12-06')
        self.assertIs(tt.restate(once, 1.1, '2026-12-07'), once)


if __name__ == '__main__':
    unittest.main()
