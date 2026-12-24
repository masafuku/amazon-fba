#!/usr/bin/env python3
"""価格の提案(ドライラン)。価格は一切変更しない。反映はCEOの承認後に手で行う(pricing-rule スキル)。

1日1回(AWSのcron):
- fetch(検索ループ scripts/run_all_day.sh の中で朝4時、セラーマイニングの後): 在庫がある/輸送中のASINについて、Keepaで競合の出品(価格・在庫)を取り、価格帯ごとに
  まとめて competitor_layers に保存する(自社の出品は除く。約11トークン/ASIN。トークンが足りなければ待つ)。
- propose(朝、price_review.py の後): 最新の競合の価格帯・自社の売れ行き(在庫あり日数で割る)・在庫・
  手数料の実額での利益から、SKUごとに値上げ/値下げ/据え置きを決めて price_proposals に保存する。

判断(decide):
- 値上げ: 今の最低価格より上の各価格帯の1セント下を候補にし、それより安い他社在庫が市場の CLEAR_DAYS 日分
  以内で売り切れ、1個の利益が MIN_GAIN 以上増えるもののうち、利益が最大の価格。上げ幅は MAX_RAISE まで。
  手数料が上がって利益が減る価格帯(例: $10.00〜$10.85)は、利益で比べるので自然に避けられる。
- 値下げ: 在庫(輸送中を含む)が OVERSTOCK_DAYS 日分を超え、LOW_STOCK_UNITS 個以上あるとき、最安の他社の
  1セント下(下げ幅は MAX_CUT まで)。損益分岐点を下回るなら出さない。30日の見込み利益(売れる見込み×1個の利益)
  が今の価格より多いときだけ。値下げ後の売れ行きは「最安層の出品者と同じ割合で市場の販売を分ける」と仮定する。
- 評価の問題: 在庫ありで NO_SALE_DAYS 日以上売れず、すでに最安(同額含む)なら、値下げせず「評価の問題」とする。
- 在庫が少ない商品は値下げしない(CEO 2026-11-10)。

使い方:
    price_strategy.py fetch      # 競合の価格帯をKeepaから取る
    price_strategy.py propose    # 提案を作って表示する
    price_strategy.py report     # 保存済みの最新の提案を表示する
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import ops_finance as of
import price_review as prv
import buybox_trend
import stock_ledger

CLEAR_DAYS = 7            # 値上げ先より安い他社在庫が、市場のこの日数分以内なら値上げ
UNKNOWN_MARKET_UNITS = 10 # 市場の販売数が分からないときは、安い他社在庫がこの個数以下なら値上げ
MIN_GAIN = 0.10           # 1個の利益がこれ以上増える値上げだけ提案する
MAX_RAISE = 0.20          # 1回の値上げ幅の上限
OVERSTOCK_DAYS = 60       # 在庫がこの日数分を超えたら値下げを検討
LOW_STOCK_UNITS = 10      # 在庫がこれ未満なら値下げしない
MAX_CUT = 0.10            # 1回の値下げ幅の上限
NO_SALE_DAYS = 14         # 在庫ありでこの日数売れなければ「売れない」とみなす
KEEPA_TOKENS_PER_ASIN = 11
# 競合取得は1商品ずつ(2026-12-06 CEO)。予備を割り込む量を1回あたり11に抑える
FETCH_BATCH_SIZE = 1
FETCH_STATE_KEY = 'competitor_fetched_on_jst'
JST = timezone(timedelta(hours=9))
ALREADY_FETCHED_EXIT = 10   # fetch --once-per-day で今日の分が取得済みのときの終了コード(検索ループが見る)


def keep(reason: str) -> dict:
    return {"action": "keep", "target": None, "reason": reason}


def decide(cur_min: float, cur_price: float | None, layers: list, monthly_sold: int | None,
           stock: int, sold_30d: int, in_stock_days: int, profit) -> dict:
    """1SKUの提案。layers=[[価格, 出品者数, 在庫], ...](安い順、自社を除く)。profit(価格)=1個の利益(原価が無ければNone)。"""
    now = profit(cur_min)
    if now is None:
        return keep("原価が無い")
    market_daily = monthly_sold / 30 if monthly_sold else None
    our_rate = sold_30d / in_stock_days if in_stock_days else None
    cur_price = cur_price or cur_min
    lowest = layers[0] if layers else None

    if in_stock_days >= NO_SALE_DAYS and sold_30d == 0 and (lowest is None or cur_price <= lowest[0]):
        return {"action": "feedback", "target": None,
                "reason": f"在庫あり{in_stock_days}日で0個、すでに最安。値下げではなくセラー評価の問題"}

    cover = (stock / our_rate if our_rate else math.inf) if our_rate is not None and in_stock_days >= NO_SALE_DAYS else None
    if cover is not None and cover > OVERSTOCK_DAYS and stock >= LOW_STOCK_UNITS and lowest is not None:
        if cur_price <= lowest[0]:
            return keep(f"在庫{stock}個(約{cover:.0f}日分)だが、すでに最安")
        target = round(max(lowest[0] - 0.01, cur_price * (1 - MAX_CUT)), 2)
        cut_profit = profit(target)
        if cut_profit is None or cut_profit <= 0:
            return keep(f"在庫{stock}個(約{cover:.0f}日分)だが、${target:.2f}では赤字")
        share_rate = market_daily / (lowest[1] + 1) if market_daily else 0
        rate_cut = max(our_rate or 0, share_rate)
        keep30 = min(stock, (our_rate or 0) * 30) * profit(cur_price)
        cut30 = min(stock, rate_cut * 30) * cut_profit
        if cut30 > keep30:
            cover_text = f"売り切るのに約{cover:.0f}日" if cover != math.inf else "売れていない"
            return {"action": "cut", "target": target,
                    "reason": f"在庫が多い({stock}個、{cover_text})。最安の他社${lowest[0]:.2f}({lowest[1]}社{lowest[2]}個)より安くして、"
                              f"30日の利益を${keep30:.0f}→${cut30:.0f}に"}
        return keep(f"在庫{stock}個(約{cover:.0f}日分)だが、値下げしても見込み利益が増えない")

    best = None
    for price, sellers, units, *_ in layers:
        target = round(min(price - 0.01, cur_min * (1 + MAX_RAISE)), 2)
        if target <= cur_min + 0.005:
            continue
        cheaper = sum(l[2] for l in layers if l[0] < target)
        ok = cheaper / market_daily <= CLEAR_DAYS if market_daily else cheaper <= UNKNOWN_MARKET_UNITS
        if not ok:
            break   # これより上の候補は、安い在庫がさらに多い
        gain = profit(target)
        if gain is not None and gain >= now + MIN_GAIN and (best is None or gain > best[1]):
            above = next((l for l in layers if l[0] > target), None)
            best = (target, gain, cheaper, above)
    if best:
        target, gain, cheaper, above = best
        if not cheaper:
            clear = "うちより安い他社の在庫は無い"
        elif market_daily:
            clear = f"${target:.2f}より安い他社の在庫は{cheaper}個だけ(約{max(cheaper / market_daily, 1):.0f}日で売り切れる)"
        else:
            clear = f"${target:.2f}より安い他社の在庫は{cheaper}個だけ"
        above_text = f"。次に安い他社は${above[0]:.2f}({above[2]}個)" if above else "。上に他社なし"
        return {"action": "raise", "target": target, "reason": clear + above_text}
    return keep("値上げ・値下げの余地なし")


def _offer_layers(product: dict, my_seller_id: str) -> list:
    live = set(product.get("liveOffersOrder") or [])
    layers: dict = {}
    for i, offer in enumerate(product.get("offers") or []):
        if i not in live or offer.get("sellerId") == my_seller_id or offer.get("condition") != 1:
            continue
        csv = offer.get("offerCSV") or []
        if len(csv) < 3:
            continue
        price = round(csv[-2] / 100 + (csv[-1] / 100 if csv[-1] > 0 else 0), 2)
        stock = offer.get("stockCSV") or []
        # [価格, 出品者数, 在庫, FBAの出品者数, FBAの在庫](後ろ2つは 2026-12-22 から。FBMは配達が遅く競合になりにくい)
        layer = layers.setdefault(price, [price, 0, 0, 0, 0])
        units = stock[-1] if len(stock) >= 2 else 0
        layer[1] += 1
        layer[2] += units
        if offer.get("isFBA"):
            layer[3] += 1
            layer[4] += units
    return [layers[p] for p in sorted(layers)]


def _stock_rows() -> dict:
    rows = {}
    for r in stock_ledger.stock_pipeline():
        total = (r['at_home'] + r['planned'] + r['at_tnk'] + r['intl_transit'] + r['fc_received_inbound'] + r['fba_available'])
        rows[r['asin']] = {**r, 'total': total}
    return rows


def _jst_today() -> str:
    return datetime.now(JST).date().isoformat()


def fetched_today() -> bool:
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        return stock_ledger._get_state(conn, FETCH_STATE_KEY) == _jst_today()


def _amazon_stock_asins() -> set:
    """Amazonの倉庫にある在庫(販売可能・移動中・受領中・調査中)のASIN。台帳の在庫は販売可能と受領中しか数えず、
    倉庫の間を移動中だけの商品が抜けていた(2026-12-23: 第4便のシール ポチャッコ29個など)。取れなければ空。"""
    from sp_api import client as spc
    asins, token = set(), None
    try:
        for _ in range(20):
            data = spc.get_inventory_summaries(next_token=token)
            for x in (data.get('payload') or {}).get('inventorySummaries') or []:
                d = x.get('inventoryDetails') or {}
                n = ((d.get('fulfillableQuantity') or 0) + (d.get('inboundReceivingQuantity') or 0)
                     + ((d.get('reservedQuantity') or {}).get('totalReservedQuantity') or 0)
                     + ((d.get('researchingQuantity') or {}).get('totalResearchingQuantity') or 0))
                if n > 0 and x.get('asin'):
                    asins.add(x['asin'])
            token = (data.get('pagination') or {}).get('nextToken')
            if not token:
                break
            time.sleep(0.6)
    except Exception as exc:  # noqa: BLE001  台帳の在庫だけで続ける
        print(f'Amazonの在庫が取れませんでした: {exc}')
    return asins


def fetch_targets() -> list:
    """取得する商品: 台帳に在庫がある商品 + Amazonの倉庫に在庫がある商品 + 売り時を見張る商品(sell_timing.WATCH)。"""
    import sell_timing
    asins = {a for a, r in _stock_rows().items() if r['total'] > 0 and not a.startswith('(')}
    asins |= _amazon_stock_asins()
    asins |= set(sell_timing.WATCH)
    return sorted(asins)


def fetch() -> tuple[list, list]:
    """Keepaのトークンは検索ループ(scripts/run_all_day.sh)と共有なので、ループの中から1日1回呼ぶ(朝4時、
    セラーマイニングの後)。ループの外から並行して呼ぶと、トークンを取り合って両方が遅くなる。
    1商品ずつ取り、失敗した商品は飛ばして続ける(12/22: Keepaの応答待ちのタイムアウト1回で全体が止まり、その日の分が0件)。
    今日すでに取れた商品は取り直さない。全部取れた日だけ「取得済み」にするので、失敗した分は次のサイクルでやり直す。
    戻り値: (取れた商品, 失敗した商品)"""
    from keepa_mcp import keepa_client as k
    from keepa_mcp.config import settings as keepa_settings
    from keepa_mcp.server import TOKEN_RESERVE
    from sp_api.config import settings as sp_settings

    of.init_ops_tables()
    today = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(of.DB_PATH, timeout=60) as conn:
        have = {a for (a,) in conn.execute('SELECT asin FROM competitor_layers WHERE fetched_on = ?', (today,))}
    asins = [a for a in fetch_targets() if a not in have]
    done, failed = [], []
    for i in range(0, len(asins), FETCH_BATCH_SIZE):
        batch = asins[i:i + FETCH_BATCH_SIZE]
        # 検索ループと同じく、残高が予備(TOKEN_RESERVE)以上になるまで待ってから取る(必要数は足さない)
        try:
            while k.get_token_status(keepa_settings.keepa_api_key)['tokens_left'] < TOKEN_RESERVE:
                time.sleep(60)
            # history=1・stats=365 はトークンが増えない(12/22 確認: 1商品8トークンで従来と同じ)。カート価格の長い目での見方に使う
            products = k.get_products(keepa_settings.keepa_api_key, 'US', asins=batch, stats_days=365, history=True,
                                      offers_limit=20, include_stock=True)
        except Exception as exc:  # noqa: BLE001
            print(f'取得失敗 {batch}: {exc}')
            failed += batch
            continue
        for p in products:
            try:
                trend = buybox_trend.analyze(p)
            except Exception:  # noqa: BLE001
                trend = None
            with sqlite3.connect(of.DB_PATH, timeout=60) as conn:
                conn.execute('INSERT OR REPLACE INTO competitor_layers (fetched_on, asin, monthly_sold, layers_json) VALUES (?, ?, ?, ?)',
                             (today, p['asin'], p.get('monthlySold'), json.dumps(_offer_layers(p, sp_settings.seller_id))))
                if trend:
                    conn.execute('INSERT OR REPLACE INTO buybox_trend (fetched_on, asin, data_json) VALUES (?, ?, ?)',
                                 (today, p['asin'], json.dumps(trend)))
            done.append(p['asin'])
    if not failed:
        with sqlite3.connect(of.DB_PATH, timeout=60) as conn:
            stock_ledger._set_state(conn, FETCH_STATE_KEY, _jst_today())
    return done, failed


def propose(fee_fn=None) -> list:
    of.init_ops_tables()
    fee_fn = fee_fn or prv._fee_fn()
    stock = _stock_rows()
    today = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(of.DB_PATH) as conn:
        costs = prv._costs(conn)
        snaps = conn.execute(
            '''SELECT sku, asin, our_price, min_price FROM price_snapshots
               WHERE snapshot_on = (SELECT MAX(snapshot_on) FROM price_snapshots)''').fetchall()
        layers = {a: (m, json.loads(j)) for a, m, j in conn.execute(
            '''SELECT asin, monthly_sold, layers_json FROM competitor_layers c WHERE fetched_on = (
                   SELECT MAX(fetched_on) FROM competitor_layers WHERE asin = c.asin) AND fetched_on >= ?''',
            ((datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat(),))}
        results = []
        for sku, asin, price, min_price in snaps:
            row = stock.get(asin)
            if asin not in layers or not row or not row['total'] or min_price is None:
                continue
            monthly, lay = layers[asin]
            p = decide(min_price, price, lay, monthly, row['total'], row['sold_30d'], row['in_stock_days'],
                       lambda x: prv.unit_profit(x, fee_fn(asin, x), costs.get(asin), asin=asin))
            profit_now = prv.unit_profit(min_price, fee_fn(asin, min_price), costs.get(asin), asin=asin)
            profit_target = prv.unit_profit(p['target'], fee_fn(asin, p['target']), costs.get(asin), asin=asin) if p['target'] else None
            conn.execute(
                '''INSERT OR REPLACE INTO price_proposals
                   (proposed_on, sku, asin, action, current_min, target, profit_now, profit_target, reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (today, sku, asin, p['action'], min_price, p['target'], profit_now, profit_target, p['reason']))
            results.append({**p, 'sku': sku, 'name': row.get('name') or sku, 'current_min': min_price,
                            'profit_now': profit_now, 'profit_target': profit_target})
    return results


def _short_name(name: str) -> str:
    """在庫台帳の商品名(商品名+内訳)で重なる語を1回にする(例: 「ウカンムリクリップ ウカンムリクリップ　ピーチ」)。"""
    words = []
    for w in re.split(r'[\s　]+', name or ''):
        if w and w not in words:
            words.append(w)
    return ' '.join(words)


def latest_proposals(conn: sqlite3.Connection) -> tuple[str | None, list]:
    day = conn.execute('SELECT MAX(proposed_on) FROM price_proposals').fetchone()[0]
    if not day:
        return None, []
    names = {r['asin']: _short_name(r['name']) for r in stock_ledger.stock_pipeline()}
    rows = []
    for sku, asin, action, cur, target, pn, pt, reason in conn.execute(
        'SELECT sku, asin, action, current_min, target, profit_now, profit_target, reason FROM price_proposals WHERE proposed_on = ?', (day,)
    ):
        rows.append({'sku': sku, 'name': names.get(asin) or sku, 'action': action, 'current_min': cur, 'target': target,
                     'profit_now': pn, 'profit_target': pt, 'reason': reason})
    return day, rows


def format_lines(rows: list) -> list:
    label = {'raise': '値上げ', 'cut': '値下げ', 'feedback': '評価の問題'}
    lines = []
    for r in sorted(rows, key=lambda r: ['raise', 'cut', 'feedback', 'keep'].index(r['action'])):
        if r['action'] == 'keep':
            continue
        price = f" 最低${r['current_min']:.2f}→${r['target']:.2f}" if r['target'] else ''
        profit = (f" 利益${r['profit_now']:.2f}→${r['profit_target']:.2f}"
                  if r['target'] and r['profit_now'] is not None and r['profit_target'] is not None else '')
        lines.append(f"・{label[r['action']]} {r['name']}{price}{profit}")
        lines.append(f"  {r['reason']}")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description="価格の提案(ドライラン。価格は変更しない)")
    parser.add_argument("cmd", choices=["fetch", "propose", "report"])
    parser.add_argument("--once-per-day", action="store_true", help="fetch: 今日(JST)の分が取得済みなら何もせず終了コード10")
    args = parser.parse_args()
    if args.cmd == "fetch":
        if args.once_per_day and fetched_today():
            raise SystemExit(ALREADY_FETCHED_EXIT)
        done, failed = fetch()
        print(f"競合の価格帯を取得: {done}")
        if failed:
            print(f"取れなかった商品(次のサイクルでやり直す): {failed}")
            raise SystemExit(1)
        return
    if args.cmd == "propose":
        propose()
    with sqlite3.connect(of.DB_PATH) as conn:
        day, rows = latest_proposals(conn)
    print(f"提案 {day}")
    print("\n".join(format_lines(rows) or ["提案はありません。"]))


if __name__ == "__main__":
    main()
