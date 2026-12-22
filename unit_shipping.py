#!/usr/bin/env python3
"""商品ごとの1個あたり国際送料(ドル)。便の国際送料(TNKの請求額、請求前は見積り)のうち、便ごとの固定費は
個数で均等に割り、残りを「重さと容積重量の大きいほう × 個数」で按分する(CEO 2026-12-14・12-22)。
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


def _volumetric(dims_cm) -> float | None:
    """容積重量(縦×横×高さ÷5000)。寸法が無いか壊れていればNone。"""
    if dims_cm and len(dims_cm) == 3 and all(d and d >= MIN_DIM_CM for d in dims_cm):
        return dims_cm[0] * dims_cm[1] * dims_cm[2] / of.INTL_SHIP_VOLUMETRIC_DIVISOR
    return None


def _billable(weight_kg, dims_cm) -> float | None:
    """FedExの請求重量の考え方: 重さと容積重量(縦×横×高さ÷5000)の大きいほう。"""
    vol_kg = _volumetric(dims_cm)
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


def item_kg(conn: sqlite3.Connection, asin: str, cache: dict, fetch: bool = True) -> tuple[float | None, float | None]:
    """(実際の重さkg, 容積重量kg)。仕入れ候補のデータを使い、重さか寸法が抜けていればAmazonのカタログで補う
    (CEO 2026-12-15: パタップ イエローは候補データに寸法が無く、ブルーと同じ箱なのに送料が軽く出ていた)。"""
    row = conn.execute('SELECT data_json FROM agent_candidates WHERE asin = ? AND data_json IS NOT NULL '
                       'ORDER BY created_at DESC LIMIT 1', (asin,)).fetchone()
    data = json.loads(row[0]) if row and row[0] else {}
    w = data.get('weight_kg') or data.get('weight_kg_sp_api')
    v = _volumetric(data.get('dims_cm'))
    if w is None or v is None:
        if asin not in cache and fetch:
            cache[asin] = _catalog_dims(asin)
            time.sleep(0.5)
        c = cache.get(asin) or {}
        w = w or c.get('weight_kg')
        v = v if v is not None else _volumetric(c.get('dims_cm'))
    return w, v


def billable_kg(conn: sqlite3.Connection, asin: str, cache: dict, fetch: bool = True) -> float | None:
    w, v = item_kg(conn, asin, cache, fetch)
    if not w and v is None:
        return None
    return max(w or 0.0, v or 0.0)


def _load_cache() -> dict:
    try:
        return json.loads(DIMS_CACHE.read_text())
    except Exception:   # noqa: BLE001
        return {}


# 容積で料金が決まった便の按分(CEO 2026-12-15): 商品の箱は直方体ではなく、緩衝材なしで詰めて送るので、
# カタログの外寸から出した容積重量を3割減で見る(第2・3便で「実重量と容積×0.7の大きいほう」の合計が箱の実重量と一致)。
# 直方体の箱に入った商品は外寸のまま。
PACKED_VOLUME_FACTOR = 0.7
BOXED_ASINS = {
    'B0DPBVGNXP',  # サンリオ カバー付ステンレスボトル クロミ(箱入り)
    'B0DPBV36YQ',  # サンリオ カバー付ステンレスボトル ポチャッコ(箱入り)
    'B0D1KVCBZV',  # サンリオ B6リングノート キティ
    'B0D1KVCMQ1',  # サンリオ B6リングノート シナモロール
    'B076V61X3J',  # コクヨ ソフトリング 方眼ドット
    'B0012O7K8I',  # コクヨ キャンパス ルーズリーフ B5
    'B01NCXA9V8',  # 日本香堂 毎日香 小型 バラ(箱入り)
}


# 便ごとに重さと関係なくかかる固定費(CEO 2026-12-22): 発送代行¥1,500 + 国内送料約¥2,000 + 運賃の最初の0.5kg分約¥5,500。
# 便の送料のうちこの分は個数で均等に割り、残りを重さで按分する(軽い小物の送料がほぼ0になるのを防ぐ)。便の合計は請求額のまま。
SHIPMENT_FIXED_JPY = 9000


def packed_volume_factor(asin: str) -> float:
    return 1.0 if asin in BOXED_ASINS else PACKED_VOLUME_FACTOR


def shipment_rates(conn: sqlite3.Connection | None = None, ships: list | None = None, fetch: bool = True) -> dict:
    """{ASIN: [(便の確認番号, 売れる個数(送った数−紛失), 1個あたりの国際送料USD), ...]}(古い便から順)。
    便の国際送料(実額か見積り)のうち固定費(SHIPMENT_FIXED_JPY、便の送料が上限)は個数で均等に割り、
    残りをその便の商品に「重さ × 個数」で按分する(CEO 2026-12-22)。送料の分からない便は入れない。
    使う重さは便の箱で決める(CEO 2026-12-15): 箱の料金が実重量で決まった便(実重量 ≥ 容積重量)は商品の実際の重さ、
    容積重量で決まった便は、商品ごとに実重量と「容積重量×0.7(箱入りは×1)」の大きいほう(CEO 2026-12-15)。
    箱の重さが分からない便は、商品ごとに大きいほう。"""
    own = conn is None
    conn = conn or sqlite3.connect(of.DB_PATH)
    try:
        ships = of.get_shipment_pnl() if ships is None else ships
        ships = sorted(ships, key=lambda s: s.get('deliveryWindowStart') or '')
        lost = defaultdict(int)
        for ref, detail in conn.execute("SELECT ref, detail FROM ops_events WHERE event_type = 'fba_lost'"):
            x = json.loads(detail or '{}')
            lost[(ref, x.get('asin'))] += x.get('qty') or 0
        box = {}
        for ref, detail in conn.execute("SELECT ref, detail FROM ops_events WHERE event_type = 'tnk_shipped'"):
            x = json.loads(detail or '{}')
            if x.get('actualKg') and x.get('volumetricKg'):
                box[ref] = 'weight' if x['actualKg'] >= x['volumetricKg'] else 'volume'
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
            cid = s.get('shipmentConfirmationId')
            basis = box.get(cid)
            b = {}
            for a in qty:
                w, v = item_kg(conn, a, cache, fetch)
                if basis == 'weight':
                    b[a] = w or v
                elif basis == 'volume':
                    b[a] = max(w or 0.0, (v or 0.0) * packed_volume_factor(a)) or None
                else:
                    b[a] = max(w or 0.0, v or 0.0) or None
            known = [v for v in b.values() if v]
            fill = statistics.median(known) if known else 1.0
            b = {a: v or fill for a, v in b.items()}
            total = sum(b[a] * q for a, q in qty.items())
            units = sum(qty.values())
            fixed = min(SHIPMENT_FIXED_JPY / of.REPORTING_USD_JPY, cost)
            for a, q in qty.items():
                per = fixed / units + (cost - fixed) * b[a] / total
                rates[a].append((cid, max(q - lost[(cid, a)], 0), round(per, 4)))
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
