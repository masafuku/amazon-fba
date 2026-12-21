"""出品中の商品の「Amazon全体の月の販売数」と競合の数を集めて dashboard_market.json に保存する(CEO 2026-12-19)。

アーティファクト「FBA在庫と販売」の一覧に、全体の月販・当社のシェア・競合数・在庫の残り日数を出すため。
月の販売数はゆっくり変わるので週1回(月曜の朝、dashboard_snapshot.py の前)に実行する。読み取りのみ。

    PYTHONPATH=. .venv/bin/python dashboard_market.py            # AWSで実行
    PYTHONPATH=. .venv/bin/python dashboard_market.py --dry-run  # 保存せずに表示

- 月販: Keepaの「過去1か月の購入数」(monthlySold)。無い商品は30日のランキング上昇回数を「推定」として使う
  (1回の上昇=1個以上売れた、の下限)。Keepaは1商品1トークン。残りが少ないときは回復を待つ
  (バックグラウンドの処理なので、手作業用の残りに手を付けない)。
- 競合: SP-APIの getItemOffers(新品)の出品者数と、うちFBAの数。当社も含む。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ops_finance as of

OUT = Path(__file__).with_name('dashboard_market.json')
JST = timezone(timedelta(hours=9))
KEEPA_RESERVE = 10   # これ以上の残りがあるときだけ使う([[keepa-token-reserve-policy]]: 背景の処理が引く)


def listed_asins(conn) -> list[str]:
    """出品中(FBAに在庫・入荷中がある、または一度でも送った)のASIN。"""
    rows = conn.execute("SELECT DISTINCT asin FROM sp_fba_inventory WHERE asin IS NOT NULL AND asin != ''").fetchall()
    return sorted({r[0] for r in rows})


def keepa_sales(asin: str) -> dict:
    from keepa_mcp import server
    from keepa_mcp.keepa_client import get_token_status
    key = server._require_api_key()
    server._wait_for_budget(key, 1, get_token_status(key).get('tokens_left') or 0, reserve=KEEPA_RESERVE)
    d = server.get_product_detail(asin)
    d = d.get('result', d)
    if d.get('error'):
        return {'error': str(d['error'])[:120]}
    ms, drops = d.get('monthly_sold'), d.get('sales_rank_drops_30')
    return {'monthly_sold': ms if ms else (drops or None), 'estimated': not ms and bool(drops),
            'rank': d.get('sales_rank'), 'drops_30': drops}


def offer_counts(asin: str) -> dict:
    from sp_api import client
    from sp_api.config import settings
    p = client._request(f"/products/pricing/v0/items/{asin}/offers",
                        {"MarketplaceId": settings.marketplace_id, "ItemCondition": "New", "CustomerType": "Consumer"}).get('payload') or {}
    n = p.get('Summary', {}).get('NumberOfOffers') or []
    return {'offers': sum(int(x.get('OfferCount', 0)) for x in n),
            'offers_fba': sum(int(x.get('OfferCount', 0)) for x in n if x.get('fulfillmentChannel') == 'Amazon')}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--asin', action='append', help='このASINだけ(試し用)')
    args = ap.parse_args(argv)
    with sqlite3.connect(of.DB_PATH) as conn:
        asins = args.asin or listed_asins(conn)
    old = json.loads(OUT.read_text()) if OUT.exists() else {}
    today = datetime.now(JST).date().isoformat()
    out = dict(old)
    for a in asins:
        row = {'fetched': today}
        try:
            row.update(keepa_sales(a))
        except Exception as exc:   # noqa: BLE001  1商品の失敗で全体を止めない(前回の値を残す)
            row['error'] = f'keepa: {exc}'[:150]
        try:
            row.update(offer_counts(a))
        except Exception as exc:   # noqa: BLE001
            row['error'] = (row.get('error', '') + f' offers: {exc}')[:200]
        time.sleep(2.1)   # getItemOffers は毎秒0.5回まで
        if row.get('error') and a in old:
            out[a] = {**old[a], 'last_error': row['error']}
        else:
            out[a] = row
        print(a, json.dumps(out[a], ensure_ascii=False))
    if not args.dry_run:
        OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps({'asins': len(asins), 'saved': not args.dry_run, 'out': str(OUT)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
