"""毎朝の数字の突き合わせ。月次レポートの表と、「FBA在庫と販売」の日次の表が、同じ数字になっているかを確かめる。
ずれていたらDiscordに知らせる(ずれが無い日は何も送らない)。dashboard_snapshot.py の最後と、単体(python3 dashboard_check.py)で動く。

確かめること(同じ計算から作っているので、ずれたら計算の途中でバグか、片方の古いデータが混ざった合図):
  1. 月ごとの合計(month_summary)の 個数・売上・利益 = 売上推移(sales_trend)の同じ月の合計
  2. 月ごとの合計 = 商品別(month_products)の合計 = 週別(month_weeks)の合計(個数・売上)
  3. 月次の在庫(month_stock)の合計 = 在庫(stock)の 売れる+移動中+受領中+調査中+自宅+入荷中 の合計
  4. お金の出入り(month_money)に為替の行と、月次の全部の月があること(あれば)
"""
from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path

DEFAULT_OUT = Path('/home/ubuntu/dashboard_out')
QTY_TOL, USD_TOL = 0, 0.10   # 売上推移は日ごとに丸めるので、利益は月で数セントずれうる


def _rows(path: Path) -> list:
    return list(csv.DictReader(open(path, encoding='utf-8'))) if path.exists() else []


def check(out: Path) -> list:
    problems = []
    summary = _rows(out / 'month_summary.csv')
    if not summary:
        return ['month_summary.csv が無い、または空です']
    trend = defaultdict(lambda: dict(qty=0, sales=0.0, profit=0.0))
    for r in _rows(out / 'sales_trend.csv'):
        t = trend[r['date'][:7]]
        t['qty'] += int(r['qty']); t['sales'] += float(r['sales']); t['profit'] += float(r['profit'])
    for r in summary:
        m, t = r['month'], trend.get(r['month'])
        if t is None:
            problems.append(f'{m}: 売上推移に、この月がありません')
            continue
        if abs(int(r['qty']) - t['qty']) > QTY_TOL:
            problems.append(f"{m}: 売れた数が、月次 {r['qty']}個 と 売上推移 {t['qty']}個 でずれています")
        if abs(float(r['sales']) - t['sales']) > USD_TOL:
            problems.append(f"{m}: 売上が、月次 ${float(r['sales']):.2f} と 売上推移 ${t['sales']:.2f} でずれています")
        if abs(float(r['profit']) - t['profit']) > USD_TOL * 3:
            problems.append(f"{m}: 利益が、月次 ${float(r['profit']):.2f} と 売上推移 ${t['profit']:.2f} でずれています")
    for name, label in (('month_products', '商品別'), ('month_weeks', '週別')):
        by = defaultdict(lambda: [0, 0.0])
        for r in _rows(out / f'{name}.csv'):
            by[r['month']][0] += int(r['qty']); by[r['month']][1] += float(r['sales'])
        for r in summary:
            q, s = by.get(r['month'], [0, 0.0])
            if q != int(r['qty']) or abs(s - float(r['sales'])) > USD_TOL:
                problems.append(f"{r['month']}: {label}の合計({q}個・${s:.2f})が、月ごとの合計({r['qty']}個・${float(r['sales']):.2f})とずれています")
    stock = _rows(out / 'stock.csv')
    if stock:
        n = lambda r, k: int(float(r.get(k) or 0))
        total = sum(n(r, k) for r in stock for k in ('sellable', 'transship', 'receiving', 'research', 'home', 'incoming'))
        mtotal = sum(int(r['total']) for r in _rows(out / 'month_stock.csv'))
        if total != mtotal:
            problems.append(f'在庫の合計が、月次 {mtotal}個 と 在庫表 {total}個 でずれています')
    money = _rows(out / 'month_money.csv')
    if money:
        if not any(r['key'] == 'usdjpy' for r in money):
            problems.append('お金の出入りに、為替の行(usdjpy)がありません')
        have = {r['month'] for r in money}
        for r in summary:
            if r['month'] not in have:
                problems.append(f"お金の出入りに、{r['month']} の行がありません")
    return problems


def main(argv: list | None = None) -> int:
    args = [a for a in (argv if argv is not None else sys.argv[1:]) if not a.startswith('--')]
    out = Path(args[0]) if args else DEFAULT_OUT
    problems = check(out)
    if not problems:
        print('突き合わせ: 月次と日次の数字は一致しています')
        return 0
    text = '⚠ 月次レポートと「FBA在庫と販売」の数字がずれています\n' + '\n'.join('・' + p for p in problems)
    print(text)
    if '--no-notify' not in (argv if argv is not None else sys.argv[1:]):
        try:
            import notify
            notify.send(text)
        except Exception as exc:   # noqa: BLE001  通知に失敗しても集計は止めない
            print('通知に失敗:', exc, file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
