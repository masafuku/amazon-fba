#!/usr/bin/env python3
"""出品を止めて寝かせている在庫の「売り時」判定(読み取りのみ。出品・価格は変えない)。CEO 2026-12-21。

毎朝の price_strategy.py fetch が Keepa から取る競合の価格帯(competitor_layers: [価格, 出品者数, 在庫])と、
dashboard_snapshot.py が毎朝計算する損益分岐点(breakeven_daily)から、
「目標価格(損益分岐点 + TARGET_MARGIN)より安い他社の在庫が、市場の何日分あるか」で4段階に分ける:
  今      : 目標価格より安い他社の在庫が0個(今出せば目標価格以上で売れる)
  売り時  : SELL_DAYS 日分以下
  もうすぐ: SOON_DAYS 日分以下
  待ち    : それより多い
Keepaの在庫数は日によって大きく振れる(例: 12/19 17個 → 12/20 60個)ので、前日より進んだ判定は「1日目」と付け、
2日続いたら確定とする。再出品はCEOの承認後に手で行う。

    python3 sell_timing.py     # 朝のまとめと同じ行を表示する
"""
from __future__ import annotations

import json
import sqlite3

import ops_finance as of

# 見張る商品(出品なしで寝かせている在庫)。売り切ったら外す
WATCH = {
    'B0C7ZDBZDD': 'ウカンムリ ウォータリークリア',   # 12/23 再出品→削除(他社$11の在庫が売れて値が戻るまで待つ)
    'B0C7Z94VS4': 'ウカンムリ ダークフォグ',
    'B0076FJ7SS': 'かどまるPRO',                     # 12/23 CEO「年内に売る、売り時が来たら教えて」。12/26から検討
}
TARGET_MARGIN = 1.00   # 目標価格 = 損益分岐点 + $1(CEO 2026-12-21)
TARGET_PRICE = {       # 商品ごとに決めた目標価格(損益分岐点+$1より優先)
    'B0C7Z94VS4': 11.00,   # ダークフォグ: カート$11以上で売れるときに知らせる(CEO 2026-12-23)
}
SELL_DAYS = 2
SOON_DAYS = 7
LEVELS = ['待ち', 'もうすぐ', '売り時', '今']


def judge(layers: list, monthly_sold: int | None, target: float) -> dict:
    """layers=[[価格, 出品者数, 在庫], ...](安い順、自社を除く)。"""
    cheaper = sum(l[2] for l in layers if l[0] < target)
    daily = monthly_sold / 30 if monthly_sold else None
    days = cheaper / daily if daily else None
    if cheaper == 0:
        level = 3
    elif days is not None and days <= SELL_DAYS:
        level = 2
    elif days is not None and days <= SOON_DAYS:
        level = 1
    else:
        level = 0
    above = next((l for l in layers if l[0] >= target), None)
    return {'level': level, 'cheaper': cheaper, 'days': days, 'above': above,
            'lowest': layers[0] if layers else None}


def _rows(conn: sqlite3.Connection, asin: str) -> list:
    return conn.execute('SELECT fetched_on, monthly_sold, layers_json FROM competitor_layers WHERE asin = ? '
                        'ORDER BY fetched_on DESC LIMIT 2', (asin,)).fetchall()


def summary_lines(conn: sqlite3.Connection, stock: dict | None = None) -> list:
    """朝のまとめの「売り時」欄。stock={asin: 当社の在庫}(無ければ在庫は出さない)。"""
    lines = []
    for asin, name in WATCH.items():
        be = conn.execute('SELECT breakeven_usd FROM breakeven_daily WHERE asin = ? ORDER BY snapshot_on DESC LIMIT 1',
                          (asin,)).fetchone()
        rows = _rows(conn, asin)
        if not be or not rows:
            lines.append(f'・{name}: 判定できません（{"損益分岐点" if not be else "他社の在庫"}が無い）')
            continue
        target = TARGET_PRICE.get(asin) or round(be[0] + TARGET_MARGIN, 2)
        today = judge(json.loads(rows[0][2]), rows[0][1], target)
        prev = judge(json.loads(rows[1][2]), rows[1][1], target) if len(rows) > 1 else None
        word = LEVELS[today['level']]
        if today['level'] >= 2 and (prev is None or prev['level'] < today['level']):
            word += '（1日目・明日も同じなら確定）'
        if today['cheaper']:
            low = today['lowest']
            days = f'≒{today["days"]:.0f}日分' if today['days'] is not None else ''
            detail = f'${target:.2f}より安い他社 {today["cheaper"]}個{days}（最安${low[0]:.2f}）'
        else:
            detail = f'${target:.2f}より安い他社なし'
        if today['above']:
            detail += f'、次の他社${today["above"][0]:.2f}（{today["above"][2]}個）'
        else:
            detail += '、上に他社なし'
        own = f'・当社{stock[asin]}個' if stock and stock.get(asin) is not None else ''
        lines.append(f'・{name}: {word} — {detail}。損益分岐${be[0]:.2f}{own}')
    return lines


def main() -> None:
    import stock_ledger as sl
    of.init_ops_tables()
    stock = {r['asin']: r['fba_available'] for r in sl.stock_pipeline()}
    with sqlite3.connect(of.DB_PATH) as conn:
        print('\n'.join(summary_lines(conn, stock)))


if __name__ == '__main__':
    main()
