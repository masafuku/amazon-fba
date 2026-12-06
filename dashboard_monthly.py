"""月次レポート用の表を、毎朝の dashboard_snapshot.py の計算から作る(手作業で作り直さない)。

「FBA在庫と販売」の売上推移と同じ元(売れた分の割り当て alloc と、便ごとの原価)から作るので、
月次の合計 = 日次の累計の月ごとの和 が必ず一致する。

出力(dashboard_out/、列は月次レポートの既存CSVと同じ。原価は税込、利益は 手取り−原価−国際送料−関税):
  month_summary.csv   month, qty, sales, amazon_fee, cost, ship, duty, profit
  month_products.csv  month, product, qty, sales, amazon_fee, cost, ship, duty, profit
  month_weeks.csv     month, week_start(月曜。月をまたぐ週は後ろの月の分を月初から), qty, sales, amazon_fee, cost, ship, duty, profit
  month_stock.csv     product, amazon, elsewhere, total
定義(CEO 2026-12-06): 原価は税込(×1.1)、関税は税抜の原価の12.5%、国際送料は1個$0.742の見積もり、月は日本時間の注文日。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

COLS = ('qty', 'sales', 'amazon_fee', 'cost', 'ship', 'duty', 'profit')


def _unit_costs(ctx: dict, usd_jpy: float, cost_tax: float, duty_rate: float) -> dict:
    """(便, ASIN) -> (税込の原価, 国際送料, 関税)  1個あたり(ドル)。"""
    out = {}
    for r in ctx['item_rows']:
        if r['cid']:
            c = (r['cost_jpy'] or 0) / usd_jpy
            out[(r['n'], r['asin'])] = (c * cost_tax, ctx['intl_est'], c * duty_rate)
    return out


def build_sales_tables(ctx: dict, usd_jpy: float, cost_tax: float, duty_rate: float) -> dict:
    unit = _unit_costs(ctx, usd_jpy, cost_tax, duty_rate)
    names = {r['asin']: r['product'] for r in ctx['item_rows']}
    zero = lambda: dict.fromkeys(COLS, 0.0)
    by_month, by_product, by_week = defaultdict(zero), defaultdict(zero), defaultdict(zero)
    for a in ctx['alloc']:
        day = a['date']
        if not day:
            continue
        c, s, du = unit.get((a['n'], a['asin']), (0.0, 0.0, 0.0))
        q = a['qty']
        row = {'qty': q, 'sales': a['rev'], 'amazon_fee': a['rev'] - a['net'],
               'cost': q * c, 'ship': q * s, 'duty': q * du}
        row['profit'] = a['net'] - row['cost'] - row['ship'] - row['duty']
        month = day[:7]
        monday = max(date.fromisoformat(day) - timedelta(days=date.fromisoformat(day).weekday()),
                     date.fromisoformat(month + '-01')).isoformat()   # 月をまたぐ週は、後ろの月の分を月初から数える
        for acc in (by_month[month], by_product[(month, names.get(a['asin'], a['asin']))], by_week[(month, monday)]):
            for k, v in row.items():
                acc[k] += v

    def fmt(key_cols: dict, acc: dict) -> dict:
        return {**key_cols, 'qty': int(acc['qty']), **{k: round(acc[k], 2) for k in COLS[1:]}}

    return {
        'month_summary': [fmt({'month': m}, v) for m, v in sorted(by_month.items())],
        'month_products': [fmt({'month': m, 'product': p}, v)
                           for (m, p), v in sorted(by_product.items(), key=lambda kv: (kv[0][0], -kv[1]['qty'], kv[0][1]))],
        'month_weeks': [fmt({'month': m, 'week_start': w}, v) for (m, w), v in sorted(by_week.items())],
    }


def build_stock_table(stock_rows: list) -> list:
    """amazon = Amazonの倉庫・移動中・受領中・調査中、elsewhere = 手元・TNK・輸送中・仕入れ済みで未着。"""
    n = lambda r, k: int(float(r.get(k) or 0))
    out = []
    for r in stock_rows:
        amazon = n(r, 'sellable') + n(r, 'transship') + n(r, 'receiving') + n(r, 'research')
        elsewhere = n(r, 'home') + n(r, 'incoming')
        out.append({'product': r['product'], 'amazon': amazon, 'elsewhere': elsewhere, 'total': amazon + elsewhere})
    return out


def build_all(ctx: dict, stock_rows: list, usd_jpy: float, cost_tax: float, duty_rate: float) -> dict:
    tables = build_sales_tables(ctx, usd_jpy, cost_tax, duty_rate)
    tables['month_stock'] = build_stock_table(stock_rows)
    return tables
