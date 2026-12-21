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
            rate = duty_rate(r['asin']) if callable(duty_rate) else duty_rate   # 原産国別(callable)か一律の率
            out[(r['n'], r['asin'])] = (c * cost_tax, ctx['intl_est'], c * rate)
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


# ---------- お金の出入り(money) ----------
# 資金繰り(dashboard_cashflow.py)の取引一覧から、月ごとの表を作る。月次レポートの money.csv と同じ列。
# 仕入れ・輸送費は注文/発送した月、入金はWiseに着いた月。円で払った分は円、ドルで入った分はドル。
# 為替は最新レート(資金繰りと同じ。CEO 2026-12-06)。為替の行(key=usdjpy、month=all)も出す。
import re

AMAZON_PLAN_USD = 43.99   # Amazon月額プラン料(決済で実際に引かれた額が無い月の仮置き)
MONEY_COLS = ('month', 'key', 'label', 'group', 'usd', 'jpy', 'note')


def _num(v):
    return None if v in (None, '') else float(v)


def build_money(items: list, months: list, usdjpy: float) -> list:
    """items: cashflow_items.csv の行(辞書)。months: ['2026-10', ...]。"""
    out = []

    def add(month, key, label, group, usd=None, jpy=None, note=''):
        out.append({'month': month, 'key': key, 'label': label, 'group': group,
                    'usd': '' if usd is None else round(usd, 2),
                    'jpy': '' if jpy is None else (round(jpy) if abs(jpy - round(jpy)) < 0.005 else round(jpy, 2)), 'note': note})

    top = [r for r in items if str(r['level']) == '0']
    last_income = max((r for r in top if r['group'] == 'Amazon入金' and str(r['additive']) == '1'), key=lambda r: r['date'], default=None)
    pending = next((r for r in top if r['status'] == '入金待ち'), None)
    pending_month = None
    if pending and last_income:
        m = re.search(r'〜(\d+)/(\d+)', last_income['label'])   # 最後に締まった決済の終わりの月に、入金待ちを入れる
        if m:
            pending_month = f"{last_income['date'][:4]}-{int(m.group(1)):02d}"
    for mo in months:
        mine = [r for r in top if r['date'][:7] == mo]
        sup = {}
        for r in mine:
            if r['group'] == 'SD仕入れ':
                name = r['label'].split('（')[0]
                sup[name] = sup.get(name, 0.0) + float(r['jpy'])
        for name, jpy in sup.items():
            add(mo, f'purchase_{name}', name, '仕入れ', jpy=jpy)
        for r in mine:
            if r['group'] == 'TNK国際送料':
                add(mo, f"ship_tnk_{r['label']}", r['label'], '輸送費', jpy=float(r['jpy']),
                    note='請求書の実額' if r['status'] == '確定' else '見積もり（請求前）')
        dom = [r for r in mine if r['group'] == '国内送料']
        if dom:
            ships = [m.group(1) for r in dom for m in [re.search(r'第(\d+)便', r['label'])] if m]
            add(mo, 'ship_dom', f"国内送料（第{'・第'.join(ships)}便）", '輸送費', jpy=sum(float(r['jpy']) for r in dom),
                note='仮を含む' if any(r['status'] == '仮' for r in dom) else '実額')
        add(mo, 'duty', '関税', '関税', usd=0, jpy=0, note='未請求')
        paid = [r for r in mine if r['group'] == 'Amazon入金' and r['additive'] in (1, '1')]
        add(mo, 'in_paid', 'Amazonから振り込まれた分', '入金', usd=sum(float(r['usd']) for r in paid),
            jpy=sum(float(r['jpy']) for r in paid), note=f'{len(paid)}件の決済(Wiseに着いた月で数える)' if paid else 'この月の着金はなし')
        if pending and mo == pending_month:
            add(mo, 'in_pending', '入金待ち', '入金', usd=float(pending['usd']), jpy=float(pending['jpy']), note='進行中の決済')
        kids = [r for r in items if str(r['level']) == '1' and r['date'][:7] == mo and r['group'] == 'Amazon入金']
        refund = -sum(float(r['usd']) for r in kids if r['label'] in ('返金(差引)', '保管料'))
        add(mo, 'refund_storage', '返金・保管料（決済済み分）', '調整', usd=refund, jpy=refund * usdjpy,
            note='決済済みの分だけ。未決済の分は次の決済で分かる')
        plan = [r for r in kids if r['label'] == '月額プラン料']
        plan_usd = -sum(float(r['usd']) for r in plan) if plan else AMAZON_PLAN_USD
        add(mo, 'amazon_plan', 'Amazon月額プラン料', '固定費', usd=plan_usd, jpy=plan_usd * usdjpy,
            note='決済で実際に引かれた額' if plan else '仮置き（この月の決済でまだ引かれていない）')
        keepa = [r for r in mine if r['label'].startswith('Keepa月額')]
        add(mo, 'keepa_plan', 'Keepa月額（€29）', '固定費', jpy=sum(float(r['jpy']) for r in keepa), note='毎月2日にカード払い')
    add('all', 'usdjpy', '為替（1ドル）', '為替', usd=1, jpy=usdjpy, note='最新レート')
    return out
