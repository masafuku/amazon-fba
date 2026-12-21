#!/usr/bin/env python3
"""売り方の示唆(読み取りのみ。価格・出品は変えない)。CEO 2026-12-21。朝のまとめの「価格(ドライラン)」の置き換え。

出品中の在庫ごとに、Keepaの競合の価格帯(competitor_layers、毎朝 price_strategy.py fetch)・損益分岐点
(breakeven_daily)・今の出品(SP-API getItemOffers、新品)・売れるペース(60日のうち在庫があり出品も有効だった日)から、
次のどれかに分ける:
  少し下げればカート / 当社の価格が高い / Amazonに無い(送る数の目安) / 市場が余っている / 評価の問題 /
  カートを取れていない / 在庫が多い / 値下がり中 / 待てば上がる / おもちゃ分類 / 今のまま
FBMの在庫は数えない(配達が遅く競合になりにくい、CEO 12/21)。Keepaの記録にFBA/FBMの区別が無いので、
今の出品(SP-API)とおおむね同じ価格(3%以内)のFBMがいて、同じ価格のFBAがいない価格帯をFBMとみなす。

    PYTHONPATH=. python3 sell_advice.py         # 朝のまとめと同じ行
    PYTHONPATH=. python3 sell_advice.py --all   # 全商品の判定
"""
from __future__ import annotations

import json
import sqlite3
import statistics
import sys
import time
from collections import Counter
from datetime import date, timedelta

import ops_finance as of

# 価格を待つと決めた商品(朝のまとめに出さない)。決め直したら外す
HOLD = {
    'B076V623N9': 'カルカット ホワイト: 12/21 CEO「$8.90のまま待つ」',
    'B0DPBVGNXP': 'ボトル クロミ: 12/22 CEO「$62.83のまま待つ」(カートはAmazon Japan、1月上旬に見直す)',
    'B0DPBV36YQ': 'ボトル ポチャッコ: 12/22 CEO「$64.46のまま待つ」(カートはAmazon Japan、1月上旬に見直す)',
}
FBM_TOLERANCE = 0.03     # FBMの価格帯とみなす価格の近さ
MAX_LINES = 5            # 朝のまとめに出す件数
MAX_PER_KIND = 2
LOW_WAIT_DAYS = 45       # カートの安値がこの日数までなら「一時的な安値」として待つ(buybox_trend.py)
PAST_LOW_DAYS = 14       # 過去の安値がこの日数以内で戻っていること

MORNING = ['相場が下がった', '一時的な安値', '少し下げればカート', '当社の価格が高い', 'カートを取れていない', '在庫が多い', '値下がり中',
           '市場が余っている', '待てば上がる', '評価の問題']
SHIP = 'Amazonに無い(送る数の目安)'
TOY = 'おもちゃ分類'


def _short(full: str) -> str:
    import dashboard_snapshot as ds
    parts = (full or '').replace('　', ' ').split(' ')
    v = parts[-1] if len(parts) > 1 else ''
    if 'カルカット' in full:
        n = 'カルカット ' + v
    elif 'ブッククリップ' in full:
        n = 'ブッククリップ ' + v
    else:
        n = ds.short_name(full, v)
    for a, b in (('ステンレスボトル', 'ボトル'), ('スリム定規', '定規'), ('クルトガシャーペン', 'クルトガ'),
                 ('シール&ケース', 'シール')):
        n = n.replace(a, b)
    return n[:24]


def _live_offers(asins) -> dict:
    """今の出品(新品)。FBA/FBM・送料込み・カート・自社。"""
    from sp_api import client as spc
    live = {}
    for a in asins:
        try:
            pl = spc._request(f'/products/pricing/v0/items/{a}/offers',
                              {'MarketplaceId': spc.settings.marketplace_id, 'ItemCondition': 'New'}).get('payload') or {}
        except Exception:  # noqa: BLE001
            pl = {}
        offers = []
        for o in pl.get('Offers') or []:
            lp = (o.get('ListingPrice') or {}).get('Amount') or 0
            sh = (o.get('Shipping') or {}).get('Amount') or 0
            offers.append({'fba': bool(o.get('IsFulfilledByAmazon')), 'list': lp, 'landed': round(lp + sh, 2),
                           'bb': bool(o.get('IsBuyBoxWinner')), 'me': o.get('SellerId') == spc.settings.seller_id})
        live[a] = offers
        time.sleep(2.1)   # getItemOffers は 0.5回/秒
    return live


def _rule_status() -> tuple[set, set]:
    """(出品中のASIN, 自動価格ルールに付いているASIN)。ルールに無い出品は手で値段を決めている。"""
    from sp_api import client as spc
    on_rule, listed, tok = set(), set(), None
    while True:
        prm = {'marketplaceIds': spc.settings.marketplace_id, 'includedData': 'summaries,attributes', 'pageSize': 20}
        if tok:
            prm['pageToken'] = tok
        res = spc._request(f'/listings/2021-08-01/items/{spc.settings.seller_id}', prm)
        for it in res.get('items') or []:
            asin = next((x.get('asin') for x in it.get('summaries') or [] if x.get('asin')), None)
            if not asin:
                continue
            listed.add(asin)
            for po in (it.get('attributes') or {}).get('purchasable_offer') or []:
                if po.get('automated_pricing_merchandising_rule_plan'):
                    on_rule.add(asin)
        tok = (res.get('pagination') or {}).get('nextToken')
        if not tok:
            return listed, on_rule
        time.sleep(0.6)


def _rank_drops30(asins) -> dict:
    """Keepaキャッシュの30日の順位上昇回数(トークンを使わない)。"""
    best = {}
    try:
        cc = sqlite3.connect('keepa_mcp/cache.sqlite3')
        rows = cc.execute("SELECT key, value, fetched_at FROM keepa_cache WHERE kind='product'").fetchall()
    except sqlite3.Error:
        return {}
    for key, val, ts in rows:
        if not any(a in key for a in asins):
            continue
        try:
            d = json.loads(val)
        except ValueError:
            continue
        for p in (d if isinstance(d, list) else (d.get('products') or [d])):
            if isinstance(p, dict) and p.get('asin') in asins and (p.get('stats') or {}).get('salesRankDrops30') is not None:
                if ts > best.get(p['asin'], (0, 0))[0]:
                    best[p['asin']] = (ts, p['stats']['salesRankDrops30'])
    return {k: v for k, (_, v) in best.items() if v}


def evaluate(conn: sqlite3.Connection, pipeline: list | None = None) -> list:
    """出品中の在庫ごとの判定(カードの一覧)。"""
    import daily_report as dr
    import fba_status
    import stock_ledger as sl
    today = date.today()
    since = (today - timedelta(days=59)).isoformat()
    buyable = of.buyable_days_by_asin(conn, since, today.isoformat())
    sold_b: dict = {}
    for a, d, q in conn.execute(
            "SELECT i.asin, substr(o.purchase_date,1,10), i.quantity FROM sp_order_items i JOIN sp_orders o ON o.order_id=i.order_id "
            "WHERE o.purchase_date >= ? AND IFNULL(o.order_status,'') != 'Canceled'", (since,)):
        if d in buyable.get(a, ()):
            sold_b[a] = sold_b.get(a, 0) + (q or 0)
    pipe = {r['asin']: r for r in (pipeline or sl.stock_pipeline())}
    stranded = {a for (a,) in conn.execute(
        'SELECT asin FROM fba_stranded WHERE fetched_at=(SELECT max(fetched_at) FROM fba_stranded)')}
    be = {a: (b, p) for a, b, p in conn.execute(
        'SELECT asin, breakeven_usd, our_price FROM breakeven_daily WHERE snapshot_on=(SELECT max(snapshot_on) FROM breakeven_daily)')}
    days = [d for (d,) in conn.execute('SELECT DISTINCT fetched_on FROM competitor_layers ORDER BY fetched_on DESC LIMIT 8')][::-1]
    if not days:
        return []
    hist: dict = {}
    for a, d, m, lj in conn.execute('SELECT asin, fetched_on, monthly_sold, layers_json FROM competitor_layers WHERE fetched_on >= ?', (days[0],)):
        hist.setdefault(a, []).append((d, m, json.loads(lj)))
    targets = [a for a in hist if a in pipe and a not in stranded]
    if not targets:
        return []
    transship: dict = {}   # 倉庫の間を移動中(今の値。DBの同期は3時間ごとで、受領直後の在庫が漏れる)
    for x in fba_status.fetch_inventory().values():
        if x.get('asin'):
            transship[x['asin']] = transship.get(x['asin'], 0) + (x.get('transshipment') or 0)
    drops30 = _rank_drops30(set(targets))
    live = _live_offers(targets)
    listed, on_rule = _rule_status()
    trend = {a: json.loads(j) for a, j in conn.execute(
        'SELECT asin, data_json FROM buybox_trend t WHERE fetched_on = (SELECT MAX(fetched_on) FROM buybox_trend WHERE asin = t.asin)')} \
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='buybox_trend'").fetchone() else {}

    def fbm_price(a, price):
        offs = [o for o in live.get(a, []) if not o['me']]
        near = lambda o: abs(o['list'] - price) <= price * FBM_TOLERANCE or abs(o['landed'] - price) <= price * FBM_TOLERANCE  # noqa: E731
        return any(near(o) and not o['fba'] for o in offs) and not any(near(o) and o['fba'] for o in offs)

    def med(xs):
        return statistics.median(xs) if xs else None

    cards = []
    for a in targets:
        h = sorted(hist[a])
        r = pipe[a]
        # FBMの在庫は数えない。12/22以降の記録はKeepaのFBAの印([価格, 出品者, 在庫, FBA出品者, FBA在庫])で、
        # それより前は今の出品との価格の一致で近似する
        h = [(d_, m_, [[l[0], l[3], l[4]] for l in ly if l[3]] if ly and len(ly[0]) >= 5
              else [l for l in ly if not fbm_price(a, l[0])]) for d_, m_, ly in h]
        name = dr.display_name(r['name'])
        tr = transship.get(a, 0)
        total = r['at_home'] + r['planned'] + r['at_tnk'] + r['intl_transit'] + r['fc_received_inbound'] + r['fba_available'] + tr
        b, price = be.get(a, (None, None))
        if not total or price is None:
            continue   # 在庫なし・出品していない(ブランド申請用など)
        monthly = h[-1][1]
        est = False
        isd = len(buyable.get(a, ()))             # 60日のうち購入可能だった日数
        sold = sold_b.get(a, 0)                   # その日に売れた数
        ours_m = sold / isd * 30 if isd else 0
        if monthly is None:   # Keepaの月販が表示なし(50未満)。順位上昇回数と当社のペースの大きい方(順位上昇は少なめに出る)
            if drops30.get(a) or ours_m:
                monthly, est = max(drops30.get(a) or 0, round(ours_m)), True
        daily = monthly / 30 if monthly else None
        cover = total / (sold / isd) if sold and isd else None
        tentative = sold < 5
        offs = live.get(a, [])
        bbo = next((o for o in offs if o['bb']), None)
        mine = next((o for o in offs if o['me']), None)
        if mine:
            price = mine['landed']   # 今の当社の価格(送料込み)。損益分岐の表の価格は前日のもの
        ref = price

        def under(layers):
            return sum(l[2] for l in layers if l[0] <= ref + 0.005)
        series = [under(x[2]) for x in h]
        first, last = med(series[:3]), med(series[-3:])   # Keepaの振れ対策で最初3日と最後3日の中央値
        sellers_first, sellers_last = sum(l[1] for l in h[0][2]), sum(l[1] for l in h[-1][2])
        low_first = h[0][2][0][0] if h[0][2] else None
        low_last = h[-1][2][0][0] if h[-1][2] else None
        above = next((l for l in h[-1][2] if l[0] > ref + 0.005), None)
        clear_days = last / daily if daily and last is not None else None
        grow = first is not None and last is not None and last >= max(first * 1.3, first + 5)
        shrink = first is not None and last is not None and last <= first * 0.7 and first - last >= 5
        comp_all = sum(l[2] for l in h[-1][2])
        mkt_cover = (comp_all + total) / daily if daily else None
        share = ours_m / monthly if monthly and isd else None
        drop = []
        if low_first and low_last and low_last < low_first * 0.95:
            drop.append(f'最安${low_first:.2f}→${low_last:.2f}')
        if sellers_last >= sellers_first + 2:
            drop.append(f'出品者{sellers_first}→{sellers_last}')
        if grow:
            drop.append(f'安い他社の在庫{first:.0f}→{last:.0f}個')
        long_stock = bool(cover and cover > 90)
        at_amazon = r['fba_available'] + tr + r['fc_received_inbound']
        pricey = bbo and not bbo['me'] and bbo['landed'] < price - 0.005
        mkt_sells = bool(monthly) and monthly >= 10 and ours_m < monthly * 0.5   # 市場が当社より売れている
        c = {'asin': a, 'name': _short(name), 'full': name, 'total': total, 'at_home': r['at_home'], 'price': price,
             'be': b, 'monthly': monthly, 'est': est, 'sold': sold, 'isd': isd, 'share': share, 'cover': cover,
             'mkt_cover': mkt_cover, 'cart': bbo, 'drop': drop, 'target': None,
             'cheaper': sum(l[2] for l in h[-1][2] if l[0] < price - 0.005),
             'same': sum(l[2] for l in h[-1][2] if abs(l[0] - price) <= 0.005),
             'manual': a in listed and a not in on_rule, 'hold': a in HOLD, 'trend': trend.get(a)}
        tr_ = trend.get(a) or {}
        kind = '今のまま'
        if a in dr.TOY_CATEGORY_ASINS:
            kind = TOY
        # カートが他社で、ふだんよりかなり安い(85%未満)。過去の安値がすぐ戻っていて、今回もまだ長くなければ待つ
        elif at_amazon and tr_.get('low_days') and not (mine and bbo and bbo['me']) \
                and tr_['low_days'] <= LOW_WAIT_DAYS and tr_.get('past_low_max_days', 0) <= PAST_LOW_DAYS:
            kind = '一時的な安値'
        elif at_amazon and tr_.get('low_days', 0) > LOW_WAIT_DAYS and not (mine and bbo and bbo['me']):
            kind = '相場が下がった'
        elif at_amazon and pricey and mkt_sells and bbo['fba']:
            kind = '当社の価格が高い'
        # カートがFBM(Amazon Japanの越境出品を含む)のときは比べない。APIの送料$20前後が、買い手の画面では無料に
        # 見えることがある(12/22 ボトル: API $47.32+$20.51、画面 $47.32・送料無料)ので、送料込みの比較が当てにならない
        elif at_amazon and mkt_sells and bbo and bbo['fba'] and not bbo['me'] and abs(bbo['landed'] - price) <= 0.005 and b \
                and isd >= 14 and share is not None and share < 0.10:
            step = 1.00 if price >= 30 else 0.50 if price >= 10 else 0.10
            target = round(bbo['landed'] - step, 2)
            if target >= b:
                kind, c['target'] = '少し下げればカート', target
        elif not at_amazon:
            kind = SHIP
        elif isd >= 14 and sold <= 1 and mkt_cover and mkt_cover > 90:
            kind = '市場が余っている'
        elif isd >= 14 and sold == 0 and (not low_last or price <= low_last + 0.005):
            kind = '評価の問題'
        elif long_stock and mkt_cover and mkt_cover > 90:
            kind = '市場が余っている'
        elif long_stock and mkt_cover and share is not None and share < 0.10 and isd >= 14:
            kind = 'カートを取れていない'
        elif long_stock and not tentative:
            kind = '在庫が多い'
        elif mkt_cover and mkt_cover > 180:
            kind = '市場が余っている'
        elif drop:
            kind = '値下がり中'
        elif above and (last == 0 or (clear_days is not None and clear_days <= 7 and (shrink or last <= 3))) \
                and above[0] - ref >= 0.20:
            kind, c['above'] = '待てば上がる', above[0]
        c['kind'] = kind
        # カートまで下げると赤字の「当社の価格が高い」は打つ手がないので朝には出さない
        c['actionable'] = kind != '当社の価格が高い' or bool(b and bbo['landed'] >= b)
        if kind == '少し下げればカート':
            c['gain'] = (c['target'] - b) * total
        elif kind == '当社の価格が高い' and c['actionable']:
            c['gain'] = (bbo['landed'] - b) * total
        else:
            c['gain'] = (price - b) * total if b else 0
        cards.append(c)
    return cards


def _m(c) -> str:
    if not c['monthly']:
        return '月販不明'
    return f"月販{c['monthly']}" + ('+' if not c['est'] and c['monthly'] >= 50 else '')


def _rivals(c) -> str:
    return f"安い他社{c['cheaper']}個" + (f"・同値{c['same']}個" if c['same'] else '')


def _trend_text(t: dict) -> str:
    who = 'FBA' if t.get('is_fba') else 'FBM'
    ship = '・送料無料' if t.get('cart_shipping') == 0 and not t.get('is_fba') else ''
    past = f"・過去{t['past_lows']}回は最長{t['past_low_max_days']}日で戻った" if t.get('past_lows') else '・過去1年に安値なし'
    return f"カート${t['cart']:.2f}（{who}{ship}）・安値{t['low_days']}日目・ふだん${t['usual']:.2f}{past}"


def _line(c) -> str:
    k, p = c['kind'], c['price']
    if k == '少し下げればカート':
        why = 'FBMと同値・' + _rivals(c) if not c['cart']['fba'] else \
            _rivals(c) + (f"・取り分{c['share'] * 100:.0f}%" if c['share'] is not None else '')
        return f"・{c['name']}: ${p:.2f}→${c['target']:.2f}でカート狙い（{why}・利益${c['target'] - c['be']:.2f}・{_m(c)}）"
    if k == '当社の価格が高い':
        return f"・{c['name']}: ${p:.2f}→カート${c['cart']['landed']:.2f}（{_rivals(c)}・分岐${c['be']:.2f}・{_m(c)}）"
    if k == '市場が余っている':
        return f"・{c['name']}: 仕入れ止め（{_rivals(c)}・{_m(c)}・当社{c['total']}個・60日で{c['sold']}個）"
    if k == 'カートを取れていない':
        share = f"・取り分{c['share'] * 100:.0f}%" if c['share'] is not None else ''
        return f"・{c['name']}: カート未獲得（{_rivals(c)}{share}・当社{c['total']}個≒{c['cover']:.0f}日分）"
    if k == '在庫が多い':
        return f"・{c['name']}: 在庫が多い（当社{c['total']}個≒{c['cover']:.0f}日分・{_m(c)}）"
    if k == '値下がり中':
        return f"・{c['name']}: 値下がり中（{'・'.join(c['drop'])}）"
    if k == '待てば上がる':
        return f"・{c['name']}: 待てば上がる（{_rivals(c)}・上は${c['above']:.2f}）"
    if k == '評価の問題':
        return f"・{c['name']}: 最安でも売れない（{_m(c)}・60日で0個）"
    if k in ('一時的な安値', '相場が下がった'):
        return f"・{c['name']}: {'待つ' if k == '一時的な安値' else '値下げを検討'}（{_trend_text(c['trend'])}）"
    return f"・{c['name']}: {k}"


def summary_lines(conn: sqlite3.Connection, pipeline: list | None = None, cards: list | None = None) -> list:
    """朝のまとめの行(最大 MAX_LINES 件＋まとめ行)。"""
    cards = evaluate(conn, pipeline) if cards is None else cards
    cands = sorted([c for c in cards if c['kind'] in MORNING and c['actionable'] and not c['manual'] and not c['hold']],
                   key=lambda c: -c['gain'])
    pick, per = [], Counter()
    for c in cands:   # 1種類につき最大2件、見込める利益の大きい順
        if per[c['kind']] < MAX_PER_KIND and len(pick) < MAX_LINES:
            pick.append(c)
            per[c['kind']] += 1
    for c in cands:
        if c not in pick and len(pick) < MAX_LINES:
            pick.append(c)
    pick.sort(key=lambda c: MORNING.index(c['kind']))
    lines = [_line(c) for c in pick]
    rest = [c for c in cands if c not in pick]
    manual = [c for c in cards if c['manual'] and c['kind'] not in (TOY, SHIP)]   # 出品中で手で値段を決めているもの
    tail = []
    if rest:
        tail.append(f'ほか{len(rest)}件')
    if manual:
        tail.append('様子見: ' + '・'.join(
            f"{c['name']}${c['price']:.2f}" + (f"（カート安値{c['trend']['low_days']}日目・ふだん${c['trend']['usual']:.0f}）"
                                              if (c.get('trend') or {}).get('low_days') else '') for c in manual))
    if tail:
        lines.append('・' + '／'.join(tail))
    tail = []
    toys = [c for c in cards if c['kind'] == TOY]
    if toys:
        tail.append(f'おもちゃ{len(toys)}件は売り切り')
    for c in cards:
        if c['kind'] == SHIP and c['sold'] and c['isd']:
            pace = c['sold'] / c['isd']
            where = '自宅' if c['at_home'] == c['total'] else '自宅〜輸送中'
            tail.append(f"{c['name']}は次便{pace * 60:.0f}個目安（{where}{c['total']}個・月{pace * 30:.0f}個ペース）")
    if tail:
        lines.append('・' + '／'.join(tail))
    return lines


def main() -> None:
    with sqlite3.connect(of.DB_PATH) as conn:
        cards = evaluate(conn)
        if '--all' in sys.argv:
            for c in sorted(cards, key=lambda c: (c['kind'], c['name'])):
                print(f"{c['kind']}\t{c['name']}\t${c['price']:.2f}\t分岐{c['be']}\t在庫{c['total']}\t60日{c['sold']}"
                      f"(購入可能{c['isd']}日)\t{_m(c)}\t安い他社{c['cheaper']}・同値{c['same']}"
                      f"{'・手動' if c['manual'] else ''}{'・保留' if c['hold'] else ''}")
            print()
        print('\n'.join(summary_lines(conn, cards=cards)))


if __name__ == '__main__':
    main()
