#!/usr/bin/env python3
"""毎朝8:30(JST)にLINEへ1通だけ送るまとめ(CEO 2026-12-01)。Discordは send_daily_digest.py が朝7時・昼14時・夜21時に送る。

中身は 売上・★やること(ASIN未紐付けは1行)・在庫の変化。前回の締め(ledger_state の line_daily_sent_at)から今まで。

送る直前にSP-APIの同期(sp_api_sync.run_once)をする(CEO 2026-12-12)。3時間ごとの同期(6:00)の後、8:30の送信までの
注文がDBに無いまま送信時刻で締めていたため、6:00〜8:30の注文が翌日のまとめからも漏れていた。
締めの時刻は「注文の同期を始めた時刻の5分前」(Orders APIは直前数分の注文がまだ返らないことがある)。
売上もその時刻までの注文で数え、次回はその時刻から数えるので、漏れも二重計上も出ない。
使い方:  send_line_daily.py --dry-run  # 文面だけ表示。送らず、時刻も更新しない
         send_line_daily.py --no-sync  # 同期せずにDBの今の内容で作る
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
    ap.add_argument('--no-sync', action='store_true')
    args = ap.parse_args()
    of.init_ops_tables()
    if not args.no_sync:
        import sp_api_sync
        try:
            sp_api_sync.run_once()
        except Exception as exc:  # 同期に失敗してもまとめは送る(締めは最後に成功した同期の時刻になる)
            print(f'[WARN] 送信前の同期に失敗しました: {exc}')
        # 累積の行(daily_report.cumulative_line)はダッシュボードの表(sales_trend.csv)から読む。表は8時台に作るので、
        # その後この同期で入った注文が累積に入らず、売上の欄と「前日+$」が食い違っていた(12/18: 6個売れて+$1)。
        # 同期の直後に作り直して、売上の欄と同じ注文で累積を出す。失敗しても前の表のまま送る。
        import subprocess
        import sys
        try:
            subprocess.run([sys.executable, 'dashboard_snapshot.py'], check=True, timeout=600,
                           stdout=subprocess.DEVNULL)
        except Exception as exc:  # noqa: BLE001
            print(f'[WARN] ダッシュボードの表の作り直しに失敗しました: {exc}')
    synced = of.get_sp_sync_state().get('ordersSyncedAt')
    cutoff_dt = (datetime.strptime(synced, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
                 if synced else datetime.now(timezone.utc)) - timedelta(minutes=5)
    cutoff = cutoff_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    with sqlite3.connect(of.DB_PATH) as conn:
        since = sl._get_state(conn, STATE_KEY) or (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    text, _ = daily_report.build_report(since, label='朝', line_mode=True, until_iso=cutoff)
    print(f'[INFO] 対象期間: {since} 〜 {cutoff}')
    print(text)
    if args.dry_run:
        print('[INFO] --dry-run のため送信しません。')
        return
    from notify import _send_line
    target = _send_line([text])
    with sqlite3.connect(of.DB_PATH) as conn:
        sl._set_state(conn, STATE_KEY, cutoff)
    print(f'[INFO] 送信しました ({target})。')


if __name__ == '__main__':
    main()
