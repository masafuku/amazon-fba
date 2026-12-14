#!/usr/bin/env python3
"""商品ごとの1個あたり国際送料(ドル)。便の国際送料(TNKの請求額、請求前は見積り)を、その便の商品に
「重さと容積重量の大きいほう × 個数」で按分する(CEO 2026-12-14: 通知の送料は重さで按分)。
売れた1個は古い便の在庫から売れるとみなし(紛失は除く)、その便の1個あたり送料を使う。
こうすると、便を売り切ったときの送料の合計がその便の国際送料と一致する。まだ国際発送していない商品は送料モデルの見積り。

重さ・寸法は、仕入れ候補の記録(agent_candidates.data_json)→ SP-APIのカタログ(箱の寸法)の順に取る。
カタログの結果は ~/.cache/unit_dims.json に保存し、次からはAPIを呼ばない。どちらにも無い商品は、
その便の他の商品の中央値として按分する。関税はここに含めない(pricing_rule.duty_rate で別に出す)。

使い方: unit_shipping.py          # 商品ごとの1個あたり送料を表示する
        unit_shipping.py --json   # 最低価格用の送料 {ASIN: USD}(pricing_rule.py --shipping に渡す)
"""
from __future__ import annotations

import json
import sqlite3
import statistics
import time
from collections import defaultdict
from pathlib import Path

import ops_finance as of

DIMS_CACHE = Path.home() / '.cache' / 'unit_dims.json'
MIN_DIM_CM = 0.25   # これより薄い箱の寸法は壊れたデータとして使わない
_TO_CM = {'inches': 2.54, 'centimeters': 1.0, 'millimeters': 0.1}
_TO_KG = {'pounds': 0.45359237, 'kilograms': 1.0, 'grams': 0.001, 'ounces': 0.028349523}


def _billable(weight_kg, dims_cm) -> float | None:
    """FedExの請求重量の考え方: 重さと容積重量(縦×横×高さ÷5000)の大きいほう。"""
    vol_kg = None
    if dims_cm and len(dims_cm) == 3 and all(d and d >= MIN_DIM_CM for d in dims_cm):
        vol_kg = dims_cm[0] * dims_cm[1] * dims_cm[2] / of.INTL_SHIP_VOLUMETRIC_DIVISOR
    if not weight_kg and vol_kg is None:
        return None
    return max(weight_kg or 0.0, vol_kg or 0.0)


def _catalog_dims(asin: str) -> dict:
    """SP-APIのカタログから箱(package)の重さ・寸法。取れなければ空。"""
    from sp_api import client
    try:
        r = client._request(f'/catalog/2022-04-01/items/{asin}',
                            {'marketplaceIds': client.settings.marketplace_id, 'includedData': 'dimensions'})
    except Exception:   # noqa: BLE001  送料が出せないだけなので、通知は止めない
        return {}
    for entry in r.get('dimensions') or []:
        for kind in ('package', 'item'):
            d = entry.get(kind) or {}
            try:
                dims = [d[k]['value'] * _TO_CM[d[k]['unit']] for k in ('length', 'width', 'height')]
            except (KeyError, TypeError):
                dims = None
            w = d.get('weight') or {}
            kg = w.get('value') * _TO_KG[w['unit']] if w.get('value') and w.get('unit') in _TO_KG else None
            if _billable(kg, dims) is not None:
                return {'weight_kg': kg, 'dims_cm': dims, 'src': f'catalog_{kind}'}
    return {}


def billable_kg(conn: sqlite3.Connection, asin: str, cache: dict, fetch: bool = True) -> float | None:
    row = conn.execute('SELECT data_json FROM agent_candidates WHERE asin = ? AND data_json IS NOT NULL '
                       'ORDER BY created_at DESC LIMIT 1', (asin,)).fetchone()
    data = json.loads(row[0]) if row and row[0] else {}
    b = _billable(data.get('weight_kg') or data.get('weight_kg_sp_api'), data.get('dims_cm'))
    if b is not None:
        return b
    if asin not in cache and fetch:
        cache[asin] = _catalog_dims(asin)
        time.sleep(0.5)
    c = cache.get(asin) or {}
    return _billable(c.get('weight_kg'), c.get('dims_cm'))


def _load_cache() -> dict:
    try:
        return json.loads(DIMS_CACHE.read_text())
    except Exception:   # noqa: BLE001
        return {}


def shipment_rates(conn: sqlite3.Connection | None = None, ships: list | None = None, fetch: bool = True) -> dict:
    """{ASIN: [(便の確認番号, 売れる個数(送った数−紛失), 1個あたりの国際送料USD), ...]}(古い便から順)。
    便の国際送料(実額か見積り)を、その便の商品に「請求重量 × 個数」で按分する。送料の分からない便は入れない。"""
    own = conn is None
    conn = conn or sqlite3.connect(of.DB_PATH)
    try:
        ships = of.get_shipment_pnl() if ships is None else ships
        ships = sorted(ships, key=lambda s: s.get('deliveryWindowStart') or '')
        lost = defaultdict(int)
        for ref, detail in conn.execute("SELECT ref, detail FROM ops_events WHERE event_type = 'fba_lost'"):
            x = json.loads(detail or '{}')
            lost[(ref, x.get('asin'))] += x.get('qty') or 0
        cache = _load_cache()
        before = dict(cache)
        rates = defaultdict(list)
        for s in ships:
            cost = s.get('intlShippingUsd') or 0.0
            qty = defaultdict(int)
            for it in s.get('items') or []:
                if it.get('asin') and (it.get('quantity') or 0) > 0:
                    qty[it['asin']] += it['quantity']
            if cost <= 0 or not qty:
                continue
            b = {a: billable_kg(conn, a, cache, fetch) for a in qty}
            known = [v for v in b.values() if v]
            fill = statistics.median(known) if known else 1.0
            b = {a: v or fill for a, v in b.items()}
            total = sum(b[a] * q for a, q in qty.items())
            cid = s.get('shipmentConfirmationId')
            for a, q in qty.items():
                rates[a].append((cid, max(q - lost[(cid, a)], 0), round(cost * b[a] / total, 4)))
        if cache != before:
            DIMS_CACHE.parent.mkdir(parents=True, exist_ok=True)
            DIMS_CACHE.write_text(json.dumps(cache, ensure_ascii=False))
        return dict(rates)
    finally:
        if own:
            conn.close()


def sold_before(conn: sqlite3.Connection, asin: str, purchase_date: str | None = None, exclude_order: str | None = None) -> int:
    """その商品がこれまでに売れた個数(キャンセルを除く)。purchase_date があればそれより前の注文だけ。"""
    row = conn.execute(
        """SELECT SUM(oi.quantity) FROM sp_order_items oi JOIN sp_orders o ON o.order_id = oi.order_id
           WHERE oi.asin = ? AND UPPER(IFNULL(o.order_status, '')) NOT IN ('CANCELED', 'CANCELLED')
             AND (? IS NULL OR o.purchase_date < ?) AND (? IS NULL OR oi.order_id != ?)""",
        (asin, purchase_date, purchase_date, exclude_order, exclude_order)).fetchone()
    return int(row[0] or 0)


def shipping_for(conn: sqlite3.Connection, asin: str, rates: dict, sold: int | None = None) -> float:
    """売れた1個の国際送料。古い便の在庫から売れるとみなし、これまでに売れた個数(sold)から、その1個が入っていた便の
    1個あたり送料を返す(CEO 2026-12-14)。全部の便を売り切った後は最後の便の値。便に入っていなければ送料モデルの見積り。"""
    lots = rates.get(asin)
    if lots:
        n = sold or 0
        for _, units, usd in lots:
            if n < units:
                return usd
            n -= units
        return lots[-1][2]
    b = billable_kg(conn, asin, _load_cache(), fetch=False)
    return of.estimate_intl_shipping_usd(b)['usd'] if b else of.INTL_SHIPPING_PER_UNIT_USD


def floor_shipping(conn: sqlite3.Connection, asin: str, rates: dict) -> float:
    """最低価格(固定値)に使う送料: まだ売れていない在庫が入っている便のうち、一番高い1個あたり送料。
    どの在庫が売れても赤字にならないように(CEO 2026-12-14)。売り切っていれば最後の便、便に無ければ見積り。"""
    lots = rates.get(asin)
    if not lots:
        return shipping_for(conn, asin, rates, 0)
    n = sold_before(conn, asin)
    left = []
    for _, units, usd in lots:
        if n < units:
            left.append(usd)
        n = max(n - units, 0)
    return max(left) if left else lots[-1][2]


def main() -> None:
    import sys
    if '--json' in sys.argv:   # pricing_rule.py --shipping 用: {ASIN: 最低価格に使う1個あたり送料}
        with sqlite3.connect(of.DB_PATH) as conn:
            rates = shipment_rates(conn)
            asins = [r[0] for r in conn.execute('SELECT DISTINCT asin FROM jp_purchase_records WHERE asin IS NOT NULL')]
            print(json.dumps({a: round(floor_shipping(conn, a, rates), 3) for a in asins}))
        return
    with sqlite3.connect(of.DB_PATH) as conn:
        rates = shipment_rates(conn)
        names = {a: n for a, n in conn.execute(
            "SELECT asin, MAX(product_name || ' ' || IFNULL(variant, '')) FROM jp_purchase_records WHERE asin IS NOT NULL GROUP BY asin")}
        for a, lots in sorted(rates.items(), key=lambda x: names.get(x[0], '')):
            now = shipping_for(conn, a, rates, sold_before(conn, a))
            print(f'{now:6.3f}(今)  ' + ' / '.join(f'{c} {u}個 ${usd:.3f}' for c, u, usd in lots) + f'  {names.get(a, a)}')


if __name__ == '__main__':
    main()
