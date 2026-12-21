"""固定済みの便の目標(dashboard_targets.json)を、原価=税込(×1.1)で一度だけ作り直す。

背景(CEO 2026-12-06): 利益の原価を消費税込みで数えることにした(月次レポートと揃える)。
目標は「発送時に固定して以後変えない(追記のみ)」ルールだが、この変更だけは例外として一度だけ作り直す。
- 元のファイルは dashboard_targets.json.bak-税抜-<日付> に残す
- 作り直した目標には 'cost_basis': 'tax_incl' と 'restated_on' を付ける(二重に掛けないための印)
- 関税(ship_usd の中身)は税抜の原価の12.5%のままなので変えない。変わるのは cost_usd・profit_usd・roi だけ

使い方:  python3 dashboard_targets_tax.py            # 何が変わるかを表示するだけ
         python3 dashboard_targets_tax.py --apply    # バックアップを取って書き換える
"""
from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ops_finance import JP_COST_TAX_FACTOR

DEFAULT = Path(__file__).with_name('dashboard_targets.json')
JST = timezone(timedelta(hours=9))


def restate(t: dict, factor: float, today: str) -> dict:
    """1便分の目標を税込に直した新しい辞書を返す(すでに税込なら、そのまま返す)。"""
    if t.get('cost_basis') == 'tax_incl':
        return t
    items = {a: {**it, 'cost_usd': round(it['cost_usd'] * factor, 4)} for a, it in (t.get('items') or {}).items()}
    cost = round(t['cost_usd'] * factor, 2)
    profit = round(t['proceeds_usd'] - cost - t['ship_usd'], 2)
    out = dict(t)
    out.update(items=items, cost_usd=cost, profit_usd=profit,
               roi=round(profit / (cost + t['ship_usd']), 4) if cost + t['ship_usd'] else None,
               cost_basis='tax_incl', restated_on=today)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--targets', default=str(DEFAULT))
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--today', default=datetime.now(JST).date().isoformat())
    args = ap.parse_args()
    path = Path(args.targets)
    data = json.loads(path.read_text())
    new = {cid: restate(t, JP_COST_TAX_FACTOR, args.today) for cid, t in data.items()}
    for cid, t in data.items():
        n = new[cid]
        if n is t:
            print(f'{cid}: すでに税込(変更なし)')
            continue
        print(f'{cid}: 原価 {t["cost_usd"]} → {n["cost_usd"]} / 利益 {t["profit_usd"]} → {n["profit_usd"]} / ROI {t["roi"]} → {n["roi"]}')
    if not args.apply:
        print('(確認だけ。書き換えるには --apply)')
        return
    backup = path.with_name(f'{path.name}.bak-税抜-{args.today}')
    if backup.exists():
        raise SystemExit(f'{backup} がすでにあります。二重に作り直さないよう中止')
    shutil.copy2(path, backup)
    path.write_text(json.dumps(new, ensure_ascii=False, indent=1))
    print(f'書き換えました。元は {backup}')


if __name__ == '__main__':
    main()
