#!/usr/bin/env python3
"""AWSのcronで5分ごとに動かす注文確認: Orders API(SP-API)を見て、新しい注文・状態の変化(支払い確定・キャンセルなど。出荷は通知しない)をLINEで通知する。

Amazonの標準メール通知は、FBAの場合「出荷した後に2時間ごとにまとめて」届くだけで、売れた直後には来ない。
そのため注文そのものをポーリングして、売れた直後(最大5分遅れ)に気づけるようにする。保留中(支払い確認待ち)の注文も、
注文の数分後にはAPIに出る。通知は商品名・販売価格・利益・時間の短い文(注文番号は載せない)。保留中は価格が未確定なので、現在の出品価格を「予定$」で出す。
2行目に 手取り(販売価格−Amazonの手数料の見積もり)・仕入れ(税込円、CEO 2026-11-16)・関税・送料(便の国際送料を重さで按分し、売れた在庫の便の値)と、
利益(送料前)・送料後の利益を書く(CEO 2026-12-14。11/11の「国際送料は引かない」は送料前の利益として残す)。原価が無い商品は手取りだけ。

使い方(AWSで実行):
    order_watch.py --dry-run     # 検索と通知文の表示だけ(LINEは送らない。状態も更新しない)
    order_watch.py               # 新規・状態変化があればLINEに通知
    order_watch.py --baseline    # いまある注文を通知せずに「確認済み」として記録する(初回に自動でも行う)
前提: .env に SP-API の認証情報とLINEの設定(LINE_CHANNEL_ACCESS_TOKEN)。
状態は ledger_state(キー order_watch_seen: {注文番号: 状態})に持つ。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import ops_finance as of
import pricing_rule as pr
import stock_ledger
from sp_api import client as sp_client

JST = timezone(timedelta(hours=9))
STATE_KEY = 'order_watch_seen'
LOOKBACK_DAYS = 2  # LastUpdatedAfter。5分ごとに動かしても、取りこぼしと一時的なエラーを吸収できる余裕
BASELINE_DAYS = 14
MAX_SEEN = 2000
TITLE_LENGTH = 44
STOCK_CHECKS: list = []  # 通知に使った残りの数(ライブと在庫データ)。減るタイミングの確認用に、実行ログに出す
LOW_STOCK_UNITS = 3  # 売れた後の残りがこの個数以下なら「⚠」を付ける(CEO 2026-11-23: 残りわずかの目印)
# 新規注文以外で通知する状態の表示名(これ以外の状態への変化は、通知せずに記録だけする。出荷は通知しない)
STATUS_LABEL = {
    'Unshipped': '支払い確定',
    'Canceled': '⚠ キャンセル',
    'Unfulfillable': '⚠ 出荷不可',
}


def _state() -> dict:
    with sqlite3.connect(of.DB_PATH) as conn:
        raw = stock_ledger._get_state(conn, STATE_KEY)
    return json.loads(raw) if raw else {}


def _save_state(seen: dict) -> None:
    items = list(seen.items())[-MAX_SEEN:]
    with sqlite3.connect(of.DB_PATH) as conn:
        stock_ledger._set_state(conn, STATE_KEY, json.dumps(dict(items)))


def fetch_orders(since_iso: str) -> list[dict]:
    orders, token = [], None
    while True:
        payload = sp_client.get_orders(since_iso, next_token=token).get('payload', {})
        orders += payload.get('Orders', [])
        token = payload.get('NextToken')
        if not token:
            return orders


def fetch_items(order_id: str) -> list[dict]:
    return sp_client.get_order_items(order_id).get('payload', {}).get('OrderItems', [])


def _price(item: dict) -> float | None:
    """注文明細の販売価格(数量ぶんの合計, USD)。保留中などでAmazonがまだ返さないときはNone。"""
    try:
        return float((item.get('ItemPrice') or {}).get('Amount'))
    except (TypeError, ValueError):
        return None


def fetch_listing_price(sku: str) -> float | None:
    """出品中の現在価格(USD)。保留中の注文は金額が未確定なので、その代わりに「予定」として使う。取れなければNone。"""
    try:
        from sp_api.config import settings
        data = sp_client._request(
            f'/listings/2021-08-01/items/{settings.seller_id}/{sku}',
            {'marketplaceIds': settings.marketplace_id, 'includedData': 'offers'},
        )
        return float(data['offers'][0]['price']['amount'])
    except Exception:
        return None


def fetch_fees(asin: str, unit_price: float) -> float | None:
    """その価格で売ったときのAmazonの手数料(1個, USD)。取れなければNone。"""
    try:
        return sp_client.get_fees_estimate(asin, round(unit_price, 2))['total']
    except Exception:
        return None


def fetch_live_fulfillable(sku: str) -> int | None:
    """FBA在庫APIで、そのSKUの「販売可能」の今の数を取る。在庫データ(3時間おき)は古いことがあるので、通知の直前に1件だけ取る。取れなければNone。"""
    try:
        summaries = sp_client.get_inventory_summaries(seller_skus=[sku]).get('payload', {}).get('inventorySummaries', [])
        if not summaries:
            return None
        return int(summaries[0].get('inventoryDetails', {}).get('fulfillableQuantity', 0))
    except Exception:
        return None


def stock_text(item: dict, rows: dict | None = None) -> str:
    """売れた商品の在庫を「 → 売れる10個（受領中2個）（約18日分）」の形で返す。分からないとき・失敗したときは空(通知は止めない)。
    売れる = 販売可能の今の数(受領中はまだ売れないので別に「受領中」と出す。CEO 2026-11-24: 受領が止まった分が「残り」に混ざって多く見えた)。
    ライブで取れなければ在庫データの数を使い、「売れる約」と出す。日数は 販売可能+受領中+輸送中 で数える。
    売れる数と受領中が0のときは、輸送中の数を出す(予約注文)。売れる数が LOW_STOCK_UNITS 以下なら「⚠」を付ける。"""
    try:
        row = (rows if rows is not None else {r['asin']: r for r in stock_ledger.stock_pipeline()}).get(item.get('ASIN'))
        if not row:
            return ''
        live = fetch_live_fulfillable(item['SellerSKU']) if item.get('SellerSKU') else None
        STOCK_CHECKS.append((item.get('ASIN'), live, row['fba_available']))
        available = live if live is not None else row['fba_available']
        left = available + row['fc_received_inbound']
        transit = row['at_home'] + row['planned'] + row['at_tnk'] + row['intl_transit']
        if left <= 0:
            body = f'在庫は輸送中（{transit}個）' if transit else '在庫0（輸送中なし）'
            return f" → ⚠ {body}" if not transit else f" → {body}"
        daily = row['sold_30d'] / row['in_stock_days'] if row.get('in_stock_days') else 0
        cover = f'（約{(transit + left) / daily:.0f}日分）' if daily else ''
        approx = '' if live is not None else '約'
        mark = '⚠ ' if available <= LOW_STOCK_UNITS else ''
        receiving = row['fc_received_inbound']
        pending = f'（受領中{receiving}個）' if receiving else ''
        return f' → {mark}売れる{approx}{available}個{pending}{cover}'
    except Exception:
        return ''


def _unit_cost_jpy(asin: str | None) -> float | None:
    """仕入れ金額(税抜)の平均。pricing_rule と同じ考え方。"""
    if not asin:
        return None
    with sqlite3.connect(of.DB_PATH) as conn:
        row = conn.execute('SELECT SUM(IFNULL(amount_jpy, 0)) / SUM(quantity) FROM jp_purchase_records '
                           'WHERE asin = ? AND quantity > 0', (asin,)).fetchone()
    return row[0] if row and row[0] else None


_SHIP_TABLE: dict | None = None


def _ship_table() -> dict:
    """便ごと・商品ごとの1個あたり国際送料(重さ按分、unit_shipping)。1回の実行で1度だけ計算する。失敗しても通知は止めない。"""
    global _SHIP_TABLE
    if _SHIP_TABLE is None:
        try:
            import unit_shipping
            _SHIP_TABLE = unit_shipping.shipment_rates()
        except Exception:   # noqa: BLE001
            _SHIP_TABLE = {}
    return _SHIP_TABLE


def _shipping_usd(asin: str, order_id: str | None = None) -> float:
    """この注文の1個の国際送料。古い便から売れるとみなし、この注文より前に売れた個数で便を決める。"""
    import unit_shipping
    with sqlite3.connect(of.DB_PATH) as conn:
        sold = unit_shipping.sold_before(conn, asin, exclude_order=order_id)
        return unit_shipping.shipping_for(conn, asin, _ship_table(), sold)


def _breakdown_text(item: dict, unit_price: float, qty: int, order_id: str | None = None) -> str:
    """「手取$4.79 仕入¥262 関税$0.20 送料$0.74 → 利益$2.85(送料後$2.11)」(数量分の合計)。
    利益は送料前と送料後の両方(CEO 2026-12-14)。送料は便の国際送料を重さで按分した1個あたり(unit_shipping)。
    手数料が取れないときは出さない。原価が無いときは手取りだけ。"""
    asin = item.get('ASIN')
    fees = fetch_fees(asin, unit_price) if asin else None
    if fees is None:
        return ''
    net = (unit_price - fees) * qty
    cost = _unit_cost_jpy(asin)
    if not cost:
        return f'手取${net:.2f} 仕入-(原価なし)'
    cost_jpy = cost * pr.JP_CONSUMPTION_TAX_FACTOR * qty
    duty = cost / pr.EXCHANGE_RATE * pr.duty_rate(asin) * qty   # 原産国別、税抜の仕入れ値にかける(CEO 2026-12-12)
    try:
        ship = _shipping_usd(asin, order_id) * qty
    except Exception:   # noqa: BLE001
        ship = None
    profit = net - cost_jpy / pr.EXCHANGE_RATE - duty
    ship_text = f' 送料${ship:.2f}' if ship is not None else ''
    after = f'(送料後${profit - ship:.2f})' if ship is not None else ''
    return f'手取${net:.2f} 仕入¥{cost_jpy:,.0f} 関税${duty:.2f}{ship_text} → 利益${profit:.2f}{after}'


def _price_text(item: dict) -> tuple[str, float | None]:
    """(「 $6.99」か、保留中で価格が無いときは現在の出品価格×数量の「 予定$6.99」, 1個の価格)。"""
    qty = int(item.get('QuantityOrdered') or 1)
    price = _price(item)
    if price is not None:
        return f' ${price:.2f}', price / qty
    unit = fetch_listing_price(item['SellerSKU']) if item.get('SellerSKU') else None
    if unit is None:
        return '', None
    return f" 予定${unit * qty:.2f}", unit


def _names(items: list[dict], with_stock: bool = False, order_id: str | None = None) -> str:
    """売れた通知(with_stock)は商品ごとに「名前 価格 → 在庫」の行と、手取り・仕入れ・関税・送料・利益の行。
    キャンセル等の通知は「名前 価格」だけを / でつなぐ。"""
    rows = None
    if with_stock:
        try:
            rows = {r['asin']: r for r in stock_ledger.stock_pipeline()}
        except Exception:   # 在庫が取れなくても、売れた通知は必ず出す
            rows = {}
    parts = []
    for item in items:
        qty = int(item.get('QuantityOrdered') or 1)
        row = (rows or {}).get(item.get('ASIN'))
        title = _short_name(row['name']) if row and row.get('name') else (item.get('Title') or item.get('ASIN') or '')[:TITLE_LENGTH]
        text = f'{title} ×{qty}' if qty > 1 else title
        price_text, unit = _price_text(item)
        text += price_text
        if with_stock:
            text += stock_text(item, rows)
            breakdown = _breakdown_text(item, unit, qty, order_id) if unit is not None else ''
            if breakdown:
                text += '\n' + breakdown
        parts.append(text)
    return ('\n' if with_stock else ' / ').join(parts)


def _short_name(name: str) -> str:
    try:
        import daily_report
        return daily_report.display_name(name)
    except Exception:   # noqa: BLE001
        return name


def _jst(raw: str | None) -> str:
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone(JST).strftime('%m/%d %H:%M')
    except Exception:
        return raw or ''


def format_new(order: dict, items: list[dict]) -> str:
    return f"【売れた {_jst(order.get('PurchaseDate'))}】{_names(items, with_stock=True, order_id=order.get('AmazonOrderId'))}"


def format_change(order: dict, items: list[dict], now: datetime) -> str:
    label = STATUS_LABEL[order.get('OrderStatus')]
    return f"【{label} {now.astimezone(JST):%m/%d %H:%M}】{_names(items)}"


def _line_sender():
    """送り先は notify.send が選ぶ(DISCORD_WEBHOOK_URL があればDiscord、無ければLINE)。"""
    import notify
    return notify.send


def run(dry_run: bool = False, baseline: bool = False, send=None, now: datetime | None = None) -> dict:
    """新規・状態変化を検出して通知する。通知に成功した注文だけ「確認済み」に記録する(失敗した分は次回また通知する)。"""
    of.init_ops_tables()
    now = now or datetime.now(timezone.utc)
    seen = _state()
    first_run = not seen and not baseline
    days = BASELINE_DAYS if (baseline or first_run) else LOOKBACK_DAYS
    orders = fetch_orders((now - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ'))
    result = {'fetched': len(orders), 'new': [], 'changed': [], 'sent': 0, 'baseline': baseline or first_run}
    if baseline or first_run:
        if not dry_run:
            _save_state({**seen, **{o['AmazonOrderId']: o.get('OrderStatus') for o in orders}})
        return result
    if send is None and not dry_run:
        send = _line_sender()
    for order in orders:
        order_id, status = order['AmazonOrderId'], order.get('OrderStatus')
        if order_id not in seen:
            kind = 'new'
        elif seen[order_id] != status:
            if status not in STATUS_LABEL:  # 保留中に戻るなど、通知しない変化は記録だけする
                if not dry_run:
                    seen[order_id] = status
                    _save_state(seen)
                continue
            kind = 'changed'
        else:
            continue
        items = fetch_items(order_id)
        message = format_new(order, items) if kind == 'new' else format_change(order, items, now)
        result['new' if kind == 'new' else 'changed'].append(order_id)
        result.setdefault('messages', []).append(message)
        if dry_run:
            continue
        send(message)
        result['sent'] += 1
        seen[order_id] = status
        _save_state(seen)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--baseline', action='store_true')
    args = parser.parse_args(argv)
    result = run(dry_run=args.dry_run, baseline=args.baseline)
    print(f"[INFO] 取得 {result['fetched']}件 / 新規 {len(result['new'])}件 / 状態変化 {len(result['changed'])}件 / "
          f"通知 {result['sent']}件{' (基準登録)' if result['baseline'] else ''}")
    for asin, live, snapshot in STOCK_CHECKS:
        print(f"[INFO] 在庫確認 {asin}: 販売可能 ライブ{'取得失敗' if live is None else f'{live}個'} / 在庫データ{snapshot}個")
    for message in result.get('messages', []):
        print(message)
        print('---')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
