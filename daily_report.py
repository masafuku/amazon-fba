#!/usr/bin/env python3
"""LINEのまとめ(朝・夜)の本文。要点だけを短く(CEO 2026-11-11「長くて見る気がしない」)。

- 売上: 前回のまとめ以降の注文を、商品ごとに「単価 手取り 仕入れ 関税 送料 → 利益(送料後)」(CEO 2026-12-14)。Amazonが金額を返さない支払い確定前の
  注文は、注文した日のうちの出品価格(price_snapshots)で、手数料は確定していなければ相場の手数料率で計算する
  (ops_finance._estimated_fees_by_order と同じ考え方)。見込みである旨は書かない(CEO)。
- ★やること: 対応が必要なものをすべて、急ぎの順に1行ずつ。前回のまとめに無かったものに「新」。
- 在庫の変化: 変化があった商品だけを「起きたこと → 今の状態」で。発注目安を下回った商品は別に。
- 新しい動き: 発注・出荷・入庫・ブランド等(便・企業ごと)。
- 価格: price_strategy の提案(利益の増える順に2件まで)、振り返りの判定、相場での利益率の低い商品。

使い方: daily_report.py [--since ISO日時] [--evening]   # 送らずに本文を表示する
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import market_prices
import ops_finance as of
import price_review as prv
import price_strategy
import stock_ledger as sl

JST = timezone(timedelta(hours=9))
ALERTS_STATE_KEY = 'report_alerts_sent'
PREORDER_STATE_KEY = 'preorder_priced_skus'   # {SKU: ASIN} 納品前で価格を高めにしているもの。戻したら消す
MAX_PRICE_ITEMS = 2
# 「FBA在庫と販売」(dashboard_snapshot.py、毎朝8時)の出力。累積の収支はここから読む(ダッシュボードと数字を揃える)
DASHBOARD_OUT = '/home/ubuntu/dashboard_out'

# alerts() の文にはCLIの使い方(台帳の更新コマンド)が入っているが、LINEでは要らないので外す
_HINTS = [
    re.compile(r'（[^（）]*(paid --month|map-sd|登録)[^（）]*）'),
    re.compile(r'。[^。]*(map-sd|paid --month|納品プランに入れない|再申請か販路変更)[^。]*$'),
]


_MODEL_NO = re.compile(r'^(?=.*[-\d])[A-Z0-9-]{5,}$')   # DSB-PTP-CB のような型番


def display_name(name: str | None) -> str:
    name = re.sub(r'【[^】]*】', '', name or '').strip()
    name = ' '.join(w for w in price_strategy._short_name(name).split(' ') if not _MODEL_NO.match(w))
    return name or '(名前なし)'


def short_alert(text: str) -> str:
    for pattern in _HINTS:
        text = pattern.sub('', text)
    return text.strip()


def sales(conn: sqlite3.Connection, since_iso: str, until_iso: str | None = None) -> list:
    """前回以降(until_iso があればその時刻まで)の注文を商品ごとに。[{asin, qty, price(単価), revenue, profit}](小計の大きい順)"""
    costs = prv._costs(conn)
    actual_fees = {o: f for o, f in conn.execute('SELECT order_id, SUM(amount_usd) FROM sp_financial_events GROUP BY order_id')}
    market = {r[0]: r[1:] for r in conn.execute('SELECT asin, buy_box_usd, referral_fee_usd, fba_fee_usd, other_fee_usd FROM market_prices')}
    by_asin: dict = {}
    for order_id, asin, qty, price, purchase_date in conn.execute(
        '''SELECT oi.order_id, oi.asin, oi.quantity, oi.item_price_usd, o.purchase_date FROM sp_order_items oi
           JOIN sp_orders o ON o.order_id = oi.order_id
           WHERE o.purchase_date > ? AND (? IS NULL OR o.purchase_date <= ?)
             AND UPPER(IFNULL(o.order_status, '')) NOT IN ('CANCELED', 'CANCELLED')''', (since_iso, until_iso, until_iso)
    ).fetchall():
        qty = qty or 1
        if price is None:   # 支払い確定前: 注文した日のうちの出品価格
            row = conn.execute(
                '''SELECT our_price FROM price_snapshots WHERE asin = ? AND snapshot_on <= ? AND our_price IS NOT NULL
                   ORDER BY snapshot_on DESC LIMIT 1''', (asin, (purchase_date or '')[:10])).fetchone()
            price = row[0] if row else (market.get(asin) or [None])[0]
        if price is None:
            continue
        if order_id in actual_fees:
            fees = actual_fees[order_id] / qty
        else:
            bb, referral, fba, other = market.get(asin, (None, None, None, None))
            fees = referral / bb * price + fba + (other or 0.0) if bb and referral is not None and fba is not None else None
        # LINEのまとめ(CEO 2026-11-16): 利益は国際送料を引かず、原価は税込。送料は別に出し、送料後の利益も添える(CEO 2026-12-14)
        unit = prv.unit_profit(price, {'total': fees}, costs.get(asin), shipping=False, tax_included=True, asin=asin) if fees is not None else None
        item = by_asin.setdefault(asin, {'asin': asin, 'qty': 0, 'revenue': 0.0, 'profit': 0.0, 'prices': set(), 'profit_known': True,
                                         'net': 0.0, 'net_known': True, 'cost_jpy': 0.0, 'duty': 0.0, 'ship': 0.0})
        item['qty'] += qty
        item['revenue'] += price * qty
        item['prices'].add(round(price, 2))
        if fees is None:
            item['net_known'] = False
        else:
            item['net'] += (price - fees) * qty
        if unit is None:
            item['profit_known'] = False
        else:
            item['profit'] += unit * qty
            cost = costs.get(asin)
            item['cost_jpy'] += cost * prv.pr.JP_CONSUMPTION_TAX_FACTOR * qty
            item['duty'] += cost / prv.pr.EXCHANGE_RATE * prv.pr.duty_rate(asin) * qty
            item['ship'] += _shipping_usd(conn, asin, purchase_date) * qty
    return sorted(by_asin.values(), key=lambda r: -r['revenue'])


_SHIP_TABLE: dict | None = None


def _shipping_usd(conn: sqlite3.Connection, asin: str, purchase_date: str | None = None) -> float:
    """1個あたりの国際送料(便の実額を重さで按分、unit_shipping)。古い便から売れるとみなし、この注文より前に
    売れた個数で、どの便の在庫かを決める(CEO 2026-12-14)。取れなければ一律の見積り。"""
    global _SHIP_TABLE
    import unit_shipping
    if _SHIP_TABLE is None:
        try:
            _SHIP_TABLE = unit_shipping.shipment_rates(conn)
        except Exception:   # noqa: BLE001  送料が出せなくても、まとめは送る
            _SHIP_TABLE = {}
    try:
        return unit_shipping.shipping_for(conn, asin, _SHIP_TABLE, unit_shipping.sold_before(conn, asin, purchase_date))
    except Exception:   # noqa: BLE001
        return of.INTL_SHIPPING_PER_UNIT_USD


def _money(v: float) -> str:
    return f"${v:,.2f}"


def _cents(v: float) -> str:
    """関税・送料の短い書き方: 1ドル未満は「.63」、それ以上は「1.42」。"""
    text = f"{v:.2f}"
    return text[1:] if text.startswith('0.') else text


def sales_lines(items: list, names: dict) -> list:
    """「売上 3個 $71.75 → 利益$39.29(送料後$37.07)」と、商品ごとに
    「・はさみ $52.78 手取$40.06 仕入¥832 関税.63 送料.74 → $33.88($33.14)」(括弧は送料後。CEO 2026-12-14)。"""
    if not items:
        return ['売上: なし']
    total = sum(i['revenue'] for i in items)
    known = [i for i in items if i['profit_known']]
    profit = sum(i['profit'] for i in known)
    after = profit - sum(i['ship'] for i in known)
    lines = [f"売上 {sum(i['qty'] for i in items)}個 {_money(total)} → 利益{_money(profit)}(送料後{_money(after)})"]
    for i in items[:5]:
        price = f"{_money(min(i['prices']))}" if len(i['prices']) == 1 else f"{_money(min(i['prices']))}〜{_money(max(i['prices']))}"
        if i['qty'] > 1:
            price += f"×{i['qty']}"
        net = f" 手取{_money(i['net'])}" if i['net_known'] else ''
        if i['profit_known']:
            detail = (f"{net} 仕入¥{i['cost_jpy']:,.0f} 関税{_cents(i['duty'])} 送料{_cents(i['ship'])}"
                      f" → {_money(i['profit'])}({_money(i['profit'] - i['ship'])})")
        else:
            detail = f"{net} → 利益-(原価なし)"
        lines.append(f"・{display_name(names.get(i['asin']))} {price}{detail}")
    if len(items) > 5:
        rest = items[5:]
        lines.append(f"・ほか{len(rest)}品 {_money(sum(i['revenue'] for i in rest))}")
    return lines


def _remaining(row: dict) -> int:
    return row['fba_available'] + row['fc_received_inbound']


def _in_transit(row: dict) -> int:
    return row['at_home'] + row['planned'] + row['at_tnk'] + row['intl_transit']


def _on_order(row: dict) -> int:
    """発注済みでまだFBAに届いていない数(仕入れ先の発送待ちから国際輸送中まで)。"""
    return row['awaiting_supplier'] + row['domestic_transit'] + _in_transit(row)


def stock_change_lines(conn: sqlite3.Connection, since_iso: str, pipeline: list, sold: list) -> list:
    """変化があった商品だけ「起きたこと → 今の状態」。"""
    rows = {r['asin']: r for r in pipeline}

    def state(row: dict) -> str:
        left = _remaining(row)
        if left:
            cover = f"（約{row['days_of_cover']:.0f}日分）" if row['days_of_cover'] else ''
            return f'残り{left}個{cover}'
        transit = _in_transit(row)
        return f'在庫は輸送中（{transit}個）' if transit else '在庫0（輸送中なし）'

    lines, seen = [], set()
    for item in sold:
        row = rows.get(item['asin'])
        if not row:
            continue
        what = f"{item['qty']}個売れた" if _remaining(row) else f"予約注文{item['qty']}個"
        lines.append(f"・{display_name(row['name'])}: {what} → {state(row)}")
        seen.add(item['asin'])
    for event_type, asin, detail in conn.execute(
        'SELECT event_type, ref, detail FROM ops_events WHERE recorded_at > ? AND event_type IN (?, ?) ORDER BY id',
        (since_iso, sl.FBA_IN_STOCK, sl.FBA_STOCK_OUT),
    ).fetchall():
        row = rows.get(asin)
        if not row or asin in seen:
            continue
        seen.add(asin)
        what = '販売開始' if event_type == sl.FBA_IN_STOCK else '売り切れ'
        lines.append(f"・{display_name(row['name'])}: {what} → {state(row)}")
    return lines


# 発注の検討を出さない商品(CEO 2026-12-01: ダークフォグは出荷が終わったらSKUごと削除する)。削除したらここも消す
MUTED_REORDER_NAMES = ('ダークフォグ',)


def todo_lines(conn: sqlite3.Connection, pipeline: list, price_count: int, compact: bool = False) -> tuple[list, list]:
    """(行, 今回の要対応の一覧)。前回のまとめに無かったものに「新」。
    compact=True(LINE用)は、ASIN未紐付けを1行にまとめる。"""
    found = [short_alert(a) for a in sl.alerts()]
    previous = set(json.loads(sl._get_state(conn, ALERTS_STATE_KEY) or '[]'))
    reorder = [f"{display_name(r['name'])}: 残り{_remaining(r)}個（約{r['days_of_cover']:.0f}日分）→ 発注の検討"
               for r in pipeline if r['days_of_cover'] is not None and r['days_of_cover'] < sl.REORDER_COVER_DAYS
               and not _on_order(r)   # 発注済みの商品は出さない(CEO 2026-11-11)
               and not any(m in (r['name'] or '') for m in MUTED_REORDER_NAMES)]
    # 納品前に高めにした価格(CEO 2026-11-11)は、販売できるようになったら手で戻す(CEO「手で戻す」)
    preorder = json.loads(sl._get_state(conn, PREORDER_STATE_KEY) or '{}')
    stock_by_asin = {r['asin']: r for r in pipeline}
    restore = [f"{display_name(stock_by_asin[a]['name'])}: 販売開始（{stock_by_asin[a]['fba_available']}個）→ 価格を通常に戻す"
               for a in sorted(set(preorder.values())) if a in stock_by_asin and stock_by_asin[a]['fba_available'] > 0]
    items = found + reorder + restore
    if compact:
        unlinked = [a for a in items if a.startswith('ASIN未紐付け')]
        if unlinked:
            items = [a for a in items if not a.startswith('ASIN未紐付け')] + [f'ASIN未紐付け {len(unlinked)}件（出品するか決める）']
    ordered = [a for a in items if a not in previous] + [a for a in items if a in previous]
    lines = [f"{n}. {'新 ' if a not in previous else ''}{a}" for n, a in enumerate(ordered, 1)]
    if price_count:
        lines.append(f"{len(lines) + 1}. 価格の提案 {price_count}件（下）")
    return lines, items


def price_lines(conn: sqlite3.Connection, names: dict) -> tuple[list, int]:
    day, rows = price_strategy.latest_proposals(conn)
    proposals = sorted((r for r in rows if r['action'] in ('raise', 'cut') and r['profit_target'] is not None and r['profit_now'] is not None),
                       key=lambda r: -(r['profit_target'] - r['profit_now']))
    lines = []
    label = {'raise': '値上げ', 'cut': '値下げ'}
    for r in proposals[:MAX_PRICE_ITEMS]:
        gain = r['profit_target'] - r['profit_now']
        lines.append(f"・{label[r['action']]} {display_name(r['name'])} 最低{_money(r['current_min'])}→{_money(r['target'])}"
                     f"（1個の利益{'+' if gain >= 0 else ''}{_money(gain)}）")
        lines.append(f"  理由: {r['reason']}")
    if len(proposals) > MAX_PRICE_ITEMS:
        lines.append(f"・ほか{len(proposals) - MAX_PRICE_ITEMS}件（ダッシュボード）")
    feedback = [display_name(r['name']) for r in rows if r['action'] == 'feedback']
    if feedback:
        lines.append(f"・売れないのは評価の問題: {'、'.join(feedback)}")
    low = [r for r in market_prices.roi_rows() if r['roi'] is not None and r['roi'] < market_prices.ROI_ALERT_THRESHOLD]
    if low:
        first = low[0]
        profit = f"赤字" if first['profit'] < 0 else f"利益{_money(first['profit'])}"
        more = f"ほか{len(low) - 1}件" if len(low) > 1 else ''
        lines.append(f"・利益率{market_prices.ROI_ALERT_THRESHOLD:.0%}未満: {display_name(names.get(first['asin']) or first['name'])}"
                     f"（相場{_money(first['buy_box'])}で{profit}）{more}")
    today = datetime.now(timezone.utc).date()
    conn.row_factory = sqlite3.Row
    changes = [dict(r) for r in conn.execute('SELECT * FROM price_changes WHERE changed_on >= ?', ((today - timedelta(days=60)).isoformat(),))]
    conn.row_factory = None
    for c in changes:
        verdict = prv.review_change(conn, c, today)
        # 判断保留(在庫が無くて測れない等)は毎日同じ行が並ぶだけなので出さない(CEO 2026-12-03)。
        if not verdict['verdict'].startswith(('途中経過', '判断保留')):
            lines.append(f"・振り返り {display_name(names.get(c['asin']) or c['sku'])}"
                         f"（{c['changed_on'][5:]} {_money(c['old_min'])}→{_money(c['new_min'])}）: {verdict['verdict']}")
    return lines, len(proposals)


def cumulative_line(out_dir: str = DASHBOARD_OUT) -> str | None:
    """累積の収支を2行で(CEO 2026-12-15)。
    1行目: 売れた分だけ。仕入れ(商品代・税込)に対する利益と利益率、前日との差。利益 = 手取り − 仕入れ − 送料 − 関税で、
           送料・関税は便の実際の額(実額が来た便は実額)。手数料はAmazonの仕組みで避けられないので書かない。
    2行目: 発送した便に払った全額(仕入れ+送料+関税)のうち、戻ってきた額(手取り+補填)を棒で。未発送の便は数えない。
    日付はダッシュボードを作り直した日なので、作り直しが止まっても古い数字だと分かる。"""
    try:
        with open(f'{out_dir}/sales_trend.csv', newline='') as f:
            rows = list(csv.DictReader(f))
        r = rows[-1]
        goods, profit = float(r['cum_goods']), float(r['cum_profit_act'])
        paid, rec = float(r['cum_paid']), float(r['cum_recovered'])
        qty = int(r['cum_qty'])
        prev = float(rows[-2]['cum_profit_act']) if len(rows) > 1 and rows[-2].get('cum_profit_act') else None
        d = datetime.strptime(r['date'], '%Y-%m-%d')
    except (OSError, IndexError, KeyError, ValueError):
        return None
    usd = lambda v: f"{'−' if v < 0 else ''}${abs(v):,.0f}"
    line = f"累積（{d.month}/{d.day}まで・{qty}個）仕入れ{usd(goods)}に対し利益{usd(profit)}"
    if goods > 0:
        line += f"（{profit / goods * 100:.0f}%）"
    if prev is not None:
        diff = profit - prev
        line += f" 前日{'−' if diff < 0 else '+'}${abs(diff):,.0f}"
    if paid > 0:
        pct = max(0.0, rec / paid * 100)
        n = min(10, round(pct / 10))
        line += f"\n回収 {'■' * n}{'□' * (10 - n)} {pct:.0f}%（{usd(paid)}のうち{usd(rec)}）"
    return line


def build_report(since_iso: str | None, evening: bool = False, now: datetime | None = None,
                 label: str | None = None, line_mode: bool = False,
                 until_iso: str | None = None) -> tuple[str | None, list]:
    """(本文, 今回の要対応)。夜は、売上・動き・在庫の変化・新しい要対応が何も無ければ None(送らない)。
    label は見出しの時間帯(朝・昼・夜)。省略時は evening から決める。
    until_iso: 売上をこの時刻(注文日時)までで締める。次回は同じ時刻から数えるので、漏れも重複も出ない。"""
    of.init_ops_tables()
    now = now or datetime.now(timezone.utc)
    since_iso = since_iso or (now - timedelta(days=1)).isoformat()
    pipeline = sl.stock_pipeline()
    names = {r['asin']: r['name'] for r in pipeline}
    moved = sl.movements(since_iso, names, include_stock_changes=False)
    with sqlite3.connect(of.DB_PATH) as conn:
        sold = sales(conn, since_iso, until_iso)
        changes = stock_change_lines(conn, since_iso, pipeline, sold)
        prices, price_count = price_lines(conn, names) if not (evening or line_mode) else ([], 0)
        todo, alerts_now = todo_lines(conn, pipeline, price_count, compact=line_mode)
        previous = set(json.loads(sl._get_state(conn, ALERTS_STATE_KEY) or '[]'))
    if evening and not line_mode and not (sold or moved or changes or set(alerts_now) - previous):
        return None, alerts_now

    heading = label or ('夜' if evening else '朝')
    lines = [f"【{heading}のまとめ {now.astimezone(JST):%-m/%-d}】"]
    if not evening and heading == '朝':
        cum = cumulative_line()
        if cum:
            lines.append(cum)
    lines += sales_lines(sold, names)
    lines += ['', '★やること'] + (todo or ['なし'])
    lines += ['', '在庫の変化'] + (changes or ['・なし'])
    if not evening:
        # 毎朝7時の自動送信(review_request.py --auto、CEO 2026-12-09)の結果。動いていなければ出さない
        try:
            import review_request
            review = review_request.summary_lines(since_iso)
        except Exception as exc:
            review = [f'・結果を読めませんでした: {exc}']
        if review:
            lines += ['', '評価のお願い'] + review
    if not line_mode:
        lines += ['', '新しい動き'] + ([f'・{m}' for m in moved] or ['・なし'])
    if prices:
        lines += ['', '価格（ドライラン・価格は変えていません）'] + prices
    return '\n'.join(lines), alerts_now


def mark_sent(alerts_now: list) -> None:
    with sqlite3.connect(of.DB_PATH) as conn:
        sl._set_state(conn, ALERTS_STATE_KEY, json.dumps(alerts_now, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="LINEのまとめの本文を表示する(送らない)")
    parser.add_argument("--since", help="ISO日時(省略時は前回の送信時刻)")
    parser.add_argument("--evening", action="store_true")
    args = parser.parse_args()
    text, _ = build_report(args.since or of.get_last_digest_sent_at(), evening=args.evening)
    print(text or "(夜: 新しいことが無いので送りません)")


if __name__ == "__main__":
    main()
