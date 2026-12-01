#!/usr/bin/env python3
"""毎朝8:30(JST)にLINEへ1通だけ送るまとめ(CEO 2026-12-01)。Discordは send_daily_digest.py が朝7時・昼14時・夜21時に送る。

中身は 売上・★やること(ASIN未紐付けは1行)・在庫の変化。前回LINEに送った時刻(ledger_state の line_daily_sent_at)から今まで。
使い方:  send_line_daily.py --dry-run  # 文面だけ表示。送らず、時刻も更新しない
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timedelta, timezone

import daily_report
import ops_finance as of
import stock_ledger as sl

STATE_KEY = 'line_daily_sent_at'


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        since = sl._get_state(conn, STATE_KEY) or (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    text, _ = daily_report.build_report(since, label='朝', line_mode=True)
    print(f'[INFO] 対象期間: {since} 〜 現在')
    print(text)
    if args.dry_run:
        print('[INFO] --dry-run のため送信しません。')
        return
    from notify import _send_line
    target = _send_line([text])
    with sqlite3.connect(of.DB_PATH) as conn:
        sl._set_state(conn, STATE_KEY, datetime.now(timezone.utc).isoformat())
    print(f'[INFO] 送信しました ({target})。')


if __name__ == '__main__':
    main()
