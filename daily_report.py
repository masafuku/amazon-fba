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


def effective_price(our: float | None, min_price: float | None, buy_box: float | None) -> float | None:
    """自動価格設定(カートに合わせるルール)で実際に出ている価格の見込み。出品の価格(our_price)は手で入れた値のままで、
    ルールが最低価格までカートに合わせて下げた額とは違う(パタップ クリアブルー: 出品$6.79・実際$6.49、2026-12-18)。
    カート価格を最低価格で下支えし、出品の価格を上限にする。ルール外(最低価格なし)やカート不明なら出品の価格。"""
    if our is None or min_price is None or not buy_box:
        return our
    return min(our, max(min_price, buy_box))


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
                '''SELECT our_price, min_price, buy_box_usd FROM price_snapshots WHERE asin = ? AND snapshot_on <= ?
                   AND our_price IS NOT NULL ORDER BY snapshot_on DESC LIMIT 1''', (asin, (purchase_date or '')[:10])).fetchone()
            price = effective_price(*row) if row else (market.get(asin) or [None])[0]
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


def _left(row: dict) -> int:
    """Amazonにある数(販売可能・受領中・倉庫間の移動中)。発注の検討と「残り」の表示に使う。"""
    return _remaining(row) + row.get('amazon_moving', 0)


def add_amazon_moving(pipeline: list, inv: list | None) -> None:
    """台帳の在庫(販売可能・受領中)に、Amazonの倉庫の間を移動中・出荷準備中の数を足し、在庫日数を計算し直す。
    台帳はこれを数えず、移動中が多い商品に「発注の検討」が出ていた(2026-12-23: ルーズリーフ 販売可能1・移動中28)。
    今の値が取れない日(inv=None)は何もしない。"""
    if not inv:
        return
    moving: dict = {}
    for x in inv:
        moving[x['asin']] = moving.get(x['asin'], 0) + (x.get('moving') or 0)
    for row in pipeline:
        n = moving.get(row['asin'], 0)
        if not n:
            continue
        row['amazon_moving'] = n
        days = row.get('in_stock_days') or 0
        daily = row.get('sold_30d', 0) / days if days else 0
        if daily:
            row['days_of_cover'] = round((row['days_of_cover'] or 0) + n / daily, 1)


def _stock_text(row: dict) -> str:
    """「残り◯個（納品中◯個・約◯日分）」。残り=今買える数、納品中=FBAの受領中・倉庫間の移動中(CEO 2026-12-23)。"""
    inbound = row['fc_received_inbound'] + row.get('amazon_moving', 0)
    notes = ([f'納品中{inbound}個'] if inbound else []) + (
        [f"約{row['days_of_cover']:.0f}日分"] if row['days_of_cover'] is not None else [])
    return f"残り{row['fba_available']}個" + (f"（{'・'.join(notes)}）" if notes else '')


def _in_transit(row: dict) -> int:
    return row['at_home'] + row['planned'] + row['at_tnk'] + row['intl_transit']


def _on_order(row: dict) -> int:
    """発注済みでまだFBAに届いていない数(仕入れ先の発送待ちから国際輸送中まで)。"""
    return row['awaiting_supplier'] + row['domestic_transit'] + _in_transit(row)


def stock_change_lines(conn: sqlite3.Connection, since_iso: str, pipeline: list, sold: list,
                       inv: list | None = None) -> list:
    """変化があった商品だけ「起きたこと → 今の状態」。
    inv(_fetch_fba_inventory の今の値)があれば、FBAに着いた後の移動中(倉庫の間・受領中)も輸送中に数え、
    移動中の在庫が販売可能に出たり消えたりしただけの「販売開始」「売り切れ」は書かない(2026-12-18、
    移動中のボトル等が毎日「販売開始」「売り切れ」「輸送中なし」と出ていた)。"""
    rows = {r['asin']: r for r in pipeline}
    fba_moving: dict = {}
    for x in inv or []:
        fba_moving[x['asin']] = fba_moving.get(x['asin'], 0) + (x.get('inbound') or 0)

    def state(row: dict) -> str:
        if _left(row):
            return _stock_text(row)
        transit = _in_transit(row) + fba_moving.get(row['asin'], 0)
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
        if inv is not None and (fba_moving.get(asin, 0) > 0 or event_type == sl.FBA_IN_STOCK) and not _remaining(row):
            continue   # 移動中の在庫が一時的に販売可能に出入りしただけ(売れてはいない)
        what = '販売開始' if event_type == sl.FBA_IN_STOCK else '売り切れ'
        lines.append(f"・{display_name(row['name'])}: {what} → {state(row)}")
    return lines


# 発注の検討を出さない商品(CEO 2026-12-01: ダークフォグは出荷が終わったらSKUごと削除する)。削除したらここも消す
MUTED_REORDER_NAMES = ('ダークフォグ',)
# Amazonでおもちゃに分類された商品は追加で仕入れない(CEO 2026-12-19。子ども用品は$1M保険が必須で、
# ウサハナ・チョコキャットが出品停止になった)。今ある在庫は売り切る。分類は商品ページごとに違うのでASINで持つ
TOY_CATEGORY_ASINS = {
    'B0F6D8YYPN',   # ミニマスコット ウサハナ (TOY_FIGURE)
    'B0F6D9HLMM',   # ミニマスコット チョコキャット (TOY_FIGURE)
    'B0F6D93HL4',   # ミニマスコット ウィッシュミーメル (TOY_FIGURE)
    'B0F6D759XY',   # ミニマスコット シュガーバニーズ (TOY_FIGURE)
    'B0CBDM2HKV',   # シール&ケース マイメロディ (TOYS_AND_GAMES)
    'B0CBDLCCT5',   # シール&ケース ポチャッコ (TOYS_AND_GAMES)
    'B0CBDKXTD2',   # シール&ケース リトルツインスターズ (TOYS_AND_GAMES)
}


def todo_lines(conn: sqlite3.Connection, pipeline: list, price_count: int, compact: bool = False,
               extra: list | None = None) -> tuple[list, list]:
    """(行, 今回の要対応の一覧)。前回のまとめに無かったものに「新」。
    compact=True(LINE用)は、ASIN未紐付けを1行にまとめる。"""
    found = (extra or []) + [short_alert(a) for a in sl.alerts()]
    previous = set(json.loads(sl._get_state(conn, ALERTS_STATE_KEY) or '[]'))
    reorder = [f"{display_name(r['name'])}: {_stock_text(r)}→ 発注の検討"
               for r in pipeline if r['days_of_cover'] is not None and r['days_of_cover'] < sl.REORDER_COVER_DAYS
               and not _on_order(r)   # 発注済みの商品は出さない(CEO 2026-11-11)
               and not any(m in (r['name'] or '') for m in MUTED_REORDER_NAMES)
               and r['asin'] not in TOY_CATEGORY_ASINS]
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


def price_lines(conn: sqlite3.Connection, names: dict, proposals_on: bool = False) -> tuple[list, int]:
    """価格の振り返り・利益率の低い商品。proposals_on=True で price_strategy の値上げ・値下げ提案も出す
    (朝のまとめでは 2026-12-21 から sell_advice.py の「売り方の示唆」に置き換えたので出さない)。"""
    day, rows = price_strategy.latest_proposals(conn)
    proposals = sorted((r for r in rows if r['action'] in ('raise', 'cut') and r['profit_target'] is not None and r['profit_now'] is not None),
                       key=lambda r: -(r['profit_target'] - r['profit_now'])) if proposals_on else []
    lines = []
    label = {'raise': '値上げ', 'cut': '値下げ'}
    for r in proposals[:MAX_PRICE_ITEMS]:
        gain = r['profit_target'] - r['profit_now']
        lines.append(f"・{label[r['action']]} {display_name(r['name'])} 最低{_money(r['current_min'])}→{_money(r['target'])}"
                     f"（1個の利益{'+' if gain >= 0 else ''}{_money(gain)}）")
        lines.append(f"  理由: {r['reason']}")
    if len(proposals) > MAX_PRICE_ITEMS:
        lines.append(f"・ほか{len(proposals) - MAX_PRICE_ITEMS}件（ダッシュボード）")
    feedback = [display_name(r['name']) for r in rows if r['action'] == 'feedback'] if proposals_on else []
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


CUMULATIVE_STATE_KEY = 'report_cumulative_profit'


def cumulative_line(out_dir: str = DASHBOARD_OUT, conn: sqlite3.Connection | None = None) -> str | None:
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
        d = datetime.strptime(r['date'], '%Y-%m-%d')
    except (OSError, IndexError, KeyError, ValueError):
        return None
    # 前日差は「前の朝に出した累積」と比べる(CEO 2026-12-16)。表の行は注文日(UTC)ごとで、朝8時の時点では
    # 最後の行(今日)がほぼ0・その前の日も途中までなので、行どうしを比べると売れても+$0になっていた。
    # 朝どうしで比べれば、遅れて入った注文もちょうど1回ずつ数えられる。同じ日に作り直しても同じ前日を使う。
    prev = None
    if conn is not None:
        today = datetime.now(JST).date().isoformat()
        state = json.loads(sl._get_state(conn, CUMULATIVE_STATE_KEY) or '{}')
        prev = state.get('prev') if state.get('date') == today else state.get('value')
        sl._set_state(conn, CUMULATIVE_STATE_KEY, json.dumps({'date': today, 'value': profit, 'prev': prev}))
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


STOCK_FLOW_STATE_KEY = 'report_stock_flow'


def _fetch_fba_inventory() -> list | None:
    """FBA在庫の内訳を今の値で(SKUごと)。2ページ目以降も details=true を付ける
    (sp_client.get_inventory_summaries は2ページ目で details を落とす)。失敗したら None。"""
    try:
        from sp_api import client as sp_client
        from sp_api.config import settings
        out, token = [], None
        while True:
            params = {'granularityType': 'Marketplace', 'granularityId': settings.marketplace_id,
                      'marketplaceIds': settings.marketplace_id, 'details': 'true'}
            if token:
                params['nextToken'] = token
            data = sp_client._request('/fba/inventory/v1/summaries', params)
            for x in (data.get('payload') or {}).get('inventorySummaries') or []:
                d = x.get('inventoryDetails') or {}
                reserved = d.get('reservedQuantity') or {}
                out.append({'sku': x.get('sellerSku'), 'asin': x.get('asin'),
                            'fulfillable': d.get('fulfillableQuantity') or 0,
                            'moving': (reserved.get('pendingTransshipmentQuantity') or 0)
                                      + (reserved.get('fcProcessingQuantity') or 0),
                            'inbound': (d.get('inboundShippedQuantity') or 0) + (d.get('inboundReceivingQuantity') or 0)
                                       + (reserved.get('pendingTransshipmentQuantity') or 0)})
            token = (data.get('pagination') or {}).get('nextToken')
            if not token:
                return out
    except Exception:
        return None


# Amazonの出品エラーの言い換え(LINEで読める短さに)
_LISTING_ISSUE_TEXT = {
    '18503': '保険の承認が必要（おもちゃ扱い）',
}


def suppressed_lines(inv: list | None, names: dict) -> list:
    """在庫(販売可能・移動中)があるのに買えない(BUYABLEでない)出品を1件1行で(CEO 2026-12-18)。
    ウサハナ・チョコキャットが12/16ごろ「保険の承認が必要」で黙って止まり、気付くのが遅れたため。
    出品を削除したSKU(取得できない)は対象外(在庫の流れの「滞留」で見える)。APIが使えなければ空。"""
    if not inv:
        return []
    try:
        from sp_api import client as sp_client
        from sp_api.config import settings
    except Exception:
        return []
    out = []
    for x in inv:
        stock = (x.get('fulfillable') or 0) + (x.get('inbound') or 0)
        if not stock or not x.get('sku'):
            continue
        try:
            data = sp_client._request(f"/listings/2021-08-01/items/{settings.seller_id}/{x['sku']}",
                                      {'marketplaceIds': settings.marketplace_id, 'includedData': 'summaries,issues'})
        except Exception:
            continue
        summary = (data.get('summaries') or [{}])[0]
        if 'BUYABLE' in (summary.get('status') or []):
            continue
        errors = [i for i in data.get('issues') or [] if i.get('severity') == 'ERROR']
        reason = (_LISTING_ISSUE_TEXT.get(str(errors[0].get('code')), f"Amazonのエラー{errors[0].get('code')}")
                  if errors else '理由不明')
        out.append(f"出品停止: {display_name(names.get(x.get('asin')) or summary.get('itemName'))}"
                   f"（在庫{stock}個）{reason}")
    return out


def stock_flow_line(conn: sqlite3.Connection, pipeline: list, now: datetime, inv: list | None = None) -> str | None:
    """在庫の流れを1行(CEO 2026-12-15)。例: 売れた221(+3)/$449 売れる112(−5)/$184 納品中297/$795 自宅0(未着202/$375) 滞留32/$118
    仕入れ値は商品代・税込(×1.1)を利益の為替(REPORTING_USD_JPY)でドルに。1個の値はASINごとの平均の仕入れ値。
    「売れた」だけは、すぐ上の累積の行(便ごとの仕入れ値)と揃えるため、その仕入れ額を使う(読めなければ平均で)。
    - 売れた: これまでに売れた個数(キャンセル除く)。
    - 売れる: FBAの販売可能数(出荷待ちの取り置きは元から入らない)。
    - 納品中: 納品プラン済み・TNK倉庫(台帳) + Amazon側の発送済み・受領中・倉庫間の移動中。
    - 自宅(未着): 自宅にあって未発送 / 仕入れ先から未着(未出荷+国内輸送中)。
    - 滞留: 出品が無いSKUのFBA販売可能数(売る場所がない)。
    売れない在庫は数えない(CEO): 出品している(毎朝の価格記録 price_snapshots の最新日に価格がある)SKU・ASINだけ数える。
    ブランド未承認で出品できない物は出品が無いので自然に外れる。
    前日差は前の朝に出した数と比べ、差が0の項目は括弧ごと書かない(同じ日に何度作っても同じ前日)。"""
    try:
        listed = {sku: asin for sku, asin in conn.execute(
            "SELECT sku, asin FROM price_snapshots WHERE our_price IS NOT NULL "
            "AND snapshot_on = (SELECT MAX(snapshot_on) FROM price_snapshots)")}
        sold = conn.execute(
            "SELECT SUM(i.quantity) FROM sp_order_items i JOIN sp_orders o ON o.order_id = i.order_id "
            "WHERE UPPER(IFNULL(o.order_status, '')) NOT IN ('CANCELED', 'CANCELLED')").fetchone()[0] or 0
    except sqlite3.Error:
        return None
    if not listed:
        return None
    if inv is None:
        inv = _fetch_fba_inventory()
    if inv is None:   # APIが使えない日は送る直前に同期した表で(倉庫間の移動中・発送済みは入らない)
        inv = [{'sku': sku, 'asin': a, 'fulfillable': q or 0, 'inbound': r or 0} for sku, a, q, r in conn.execute(
            'SELECT sku, asin, fulfillable_quantity, inbound_receiving_quantity FROM sp_fba_inventory')]
    asins = set(listed.values())
    unit = {a: c for a, c in conn.execute(
        'SELECT asin, SUM(IFNULL(amount_jpy, 0)) / SUM(quantity) FROM jp_purchase_records '
        'WHERE asin IS NOT NULL AND quantity > 0 GROUP BY asin')}
    usd = lambda pairs: sum(n * (unit.get(a) or 0) for a, n in pairs) * 1.1 / of.REPORTING_USD_JPY
    sold_by_asin = conn.execute(
        "SELECT i.asin, SUM(i.quantity) FROM sp_order_items i JOIN sp_orders o ON o.order_id = i.order_id "
        "WHERE UPPER(IFNULL(o.order_status, '')) NOT IN ('CANCELED', 'CANCELLED') GROUP BY i.asin").fetchall()
    try:
        with open(f'{DASHBOARD_OUT}/sales_trend.csv', newline='') as fh:
            sold_cost = float(list(csv.DictReader(fh))[-1]['cum_goods'])
    except (OSError, IndexError, KeyError, ValueError):
        sold_cost = usd(sold_by_asin)
    cost = {'sold': sold_cost,
            'sellable': usd((x['asin'], x['fulfillable']) for x in inv if x['sku'] in listed),
            'inbound': usd([(x['asin'], x['inbound']) for x in inv if x['sku'] in listed]
                           + [(r['asin'], r['planned'] + r['at_tnk']) for r in pipeline if r['asin'] in asins]),
            'home': usd((r['asin'], r['at_home']) for r in pipeline if r['asin'] in asins),
            'arriving': usd((r['asin'], r['awaiting_supplier'] + r['domestic_transit']) for r in pipeline if r['asin'] in asins),
            'stranded': usd((x['asin'], x['fulfillable']) for x in inv if x['sku'] not in listed)}
    v = {'sold': int(sold),
         'sellable': sum(x['fulfillable'] for x in inv if x['sku'] in listed),
         'inbound': sum(x['inbound'] for x in inv if x['sku'] in listed)
                    + sum(r['planned'] + r['at_tnk'] for r in pipeline if r['asin'] in asins),
         'home': sum(r['at_home'] for r in pipeline if r['asin'] in asins),
         'arriving': sum(r['awaiting_supplier'] + r['domestic_transit'] for r in pipeline if r['asin'] in asins),
         'stranded': sum(x['fulfillable'] for x in inv if x['sku'] not in listed)}
    today = now.astimezone(JST).date().isoformat()
    state = json.loads(sl._get_state(conn, STOCK_FLOW_STATE_KEY) or '{}')
    prev = (state.get('prev') if state.get('date') == today else state.get('values')) or {}
    sl._set_state(conn, STOCK_FLOW_STATE_KEY, json.dumps({'date': today, 'values': v, 'prev': prev}))

    def f(key: str) -> str:
        d = v[key] - prev[key] if key in prev else 0
        return (f"{v[key]}" + (f"({'+' if d > 0 else '−'}{abs(d)})" if d else '')
                + (f"/${cost[key]:,.0f}" if v[key] else ''))

    line = f"売れた{f('sold')} 売れる{f('sellable')} 納品中{f('inbound')} 自宅{f('home')}(未着{f('arriving')})"
    if v['stranded'] or prev.get('stranded'):
        line += f" 滞留{f('stranded')}"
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
        inv = _fetch_fba_inventory()
        add_amazon_moving(pipeline, inv)
        changes = stock_change_lines(conn, since_iso, pipeline, sold, inv)
        prices, price_count = price_lines(conn, names) if not (evening or line_mode) else ([], 0)
        todo, alerts_now = todo_lines(conn, pipeline, price_count, compact=line_mode,
                                      extra=suppressed_lines(inv, names))
        previous = set(json.loads(sl._get_state(conn, ALERTS_STATE_KEY) or '[]'))
    if evening and not line_mode and not (sold or moved or changes or set(alerts_now) - previous):
        return None, alerts_now

    heading = label or ('夜' if evening else '朝')
    lines = [f"【{heading}のまとめ {now.astimezone(JST):%-m/%-d}】"]
    if not evening and heading == '朝':
        with sqlite3.connect(of.DB_PATH) as conn:
            cum = cumulative_line(conn=conn)
        if cum:
            lines.append(cum)
        with sqlite3.connect(of.DB_PATH) as conn:
            stock = stock_flow_line(conn, pipeline, now, inv)
        if stock:
            lines.append(stock)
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
    if not evening:
        # 健全性・返品・補填・滞留・出品可否(account_reports.py が毎朝6:45に取る、CEO 2026-12-20)
        try:
            import account_reports
            account = account_reports.summary_lines(since_iso, names)
        except Exception as exc:  # noqa: BLE001
            account = [f'・読めませんでした: {exc}']
        if account:
            lines += ['', 'アカウント'] + account
        # 出品を止めて寝かせている在庫の売り時(sell_timing.py、CEO 2026-12-21)
        try:
            import sell_timing
            with sqlite3.connect(of.DB_PATH) as conn:
                timing = sell_timing.summary_lines(conn, {r['asin']: r['fba_available'] for r in pipeline})
        except Exception as exc:  # noqa: BLE001
            timing = [f'・読めませんでした: {exc}']
        if timing:
            lines += ['', '売り時（出品していない在庫）'] + timing
    if not line_mode:
        lines += ['', '新しい動き'] + ([f'・{m}' for m in moved] or ['・なし'])
    if not evening and heading == '朝':
        # 売り方の示唆(sell_advice.py、CEO 2026-12-21。旧「価格(ドライラン)」の置き換え。価格は変えない)
        try:
            import sell_advice
            with sqlite3.connect(of.DB_PATH) as conn:
                advice = sell_advice.summary_lines(conn, pipeline)
        except Exception as exc:  # noqa: BLE001
            advice = [f'・読めませんでした: {exc}']
        if advice:
            lines += ['', '売り方の示唆（価格は変えていません）'] + advice
    if prices:
        lines += ['', '価格の振り返り'] + prices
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
