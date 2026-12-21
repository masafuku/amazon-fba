#!/usr/bin/env python3
"""アカウントの健全性・返品・補填・滞留在庫・出品可否を毎日取って保存する(読み取りのみ。CEO 2026-12-20)。

AWSのcronで毎朝6:45(JST)に1回動かし、結果は8:30の朝のまとめに出す(daily_report が summary_lines を呼ぶ)。
Amazonのデータは何も変えない(レポートの作成依頼と、出品できるかの照会だけ)。

- 健全性: GET_V2_SELLER_PERFORMANCE_REPORT の accountHealthRating(点数・状態)→ account_health(日ごと)。
  200点以上でないとぺんてる等のブランド申請が通らないため、毎日の点数を残す([[pentel-hold-ahr]])。
- 返品: GET_FBA_FULFILLMENT_CUSTOMER_RETURNS_DATA(直近30日)→ fba_returns。
- 補填: GET_FBA_REIMBURSEMENTS_DATA(直近60日)→ fba_reimbursements。紛失の補填と、見つかった後の取り消し。
- 滞留: GET_STRANDED_INVENTORY_UI_DATA(今の状態)→ fba_stranded(毎回入れ替え)。出品を消した在庫と自動返送の期限。
- 出品可否: 自宅・発注済みの商品で、まだ出品できないもの(ブランド申請中など)を毎日照会し、出品できるようになったら知らせる。
- カート獲得率・アクセス数(GET_SALES_AND_TRAFFIC_REPORT)は、アプリに権限が無く403(2026-12-20)。権限を足したら追加する。

新しく見つかった行は first_seen に取得時刻が入り、まとめはそれで「前回から増えた分」を出す。
初回(表が空)に入れた過去の行は first_seen を空にして、まとめに出さない。

使い方(AWSの作業ディレクトリで):
    PYTHONPATH=. .venv/bin/python account_reports.py            # 取得して保存
    PYTHONPATH=. .venv/bin/python account_reports.py --summary  # 朝のまとめに出す行を表示(取得しない)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import sqlite3
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import ops_finance as of
import stock_ledger as sl

JST = timezone(timedelta(hours=9))
REPORTS = '/reports/2021-06-30'
POLL_SECONDS = 15
POLL_LIMIT = 60          # 15秒×60 = 最大15分待つ
RETURNS_DAYS = 30
REIMB_DAYS = 60
STRANDED_SOON_DAYS = 30  # 自動返送・廃棄までこの日数を切った滞留在庫は毎朝出す
RESTRICTION_STATE_KEY = 'restriction_watch'
POLICY_LABEL = {
    'listingPolicyViolations': '出品ポリシー違反', 'productAuthenticityCustomerComplaints': '真贋の苦情',
    'productConditionCustomerComplaints': '状態の苦情', 'productSafetyCustomerComplaints': '安全の苦情',
    'receivedIntellectualPropertyComplaints': '知的財産の申し立て', 'suspectedIntellectualPropertyViolations': '知的財産の疑い',
    'restrictedProductPolicyViolations': '制限商品', 'otherPolicyViolations': 'その他の違反', 'documentRequests': '書類の要求',
}
STRANDED_REASON = {'Deleted listing': '出品を削除', 'Inactive listing': '出品が停止', 'Listing issue': '出品の問題',
                   'Pricing error': '価格の問題', 'Suppressed': '出品が非表示'}
AHR_STATUS = {'GOOD': None, 'HEALTHY': None, 'WARNED': '注意', 'AT_RISK': '危険', 'CRITICAL': '重大'}
ACCOUNT_STATUS = {'NORMAL': None, 'AT_RISK': '停止の恐れ', 'DEACTIVATED': '停止中'}
AHR_OK = 200             # ブランド申請に必要な健全性の点数(ぺんてるの却下メール)

RETURN_REASON = {
    'NOT_AS_DESCRIBED': '説明と違う', 'DEFECTIVE': '不良', 'UNWANTED_ITEM': '不要になった',
    'DAMAGED_BY_CARRIER': '配送中の破損', 'DAMAGED_BY_FC': '倉庫での破損', 'ORDERED_WRONG_ITEM': '注文間違い',
    'FOUND_BETTER_PRICE': 'ほかで安く見つけた', 'MISSED_ESTIMATED_DELIVERY': '配達遅れ', 'QUALITY_UNACCEPTABLE': '品質',
    'SWITCHEROO': '別の物が返ってきた', 'APPAREL_TOO_SMALL': '小さい', 'APPAREL_TOO_LARGE': '大きい',
    'NO_REASON_GIVEN': '理由なし', 'UNDELIVERABLE_UNKNOWN': '配達できず', 'EXTRA_ITEM': '余分に届いた',
}
RETURN_DISPOSITION = {
    'SELLABLE': '在庫に戻った', 'CUSTOMER_DAMAGED': '販売不可(お客様の破損)', 'DEFECTIVE': '販売不可(不良)',
    'CARRIER_DAMAGED': '販売不可(配送の破損)', 'DAMAGED': '販売不可(破損)', 'EXPIRED': '販売不可(期限切れ)',
}
REIMB_REASON = {
    'Lost_Inbound': '納品で紛失', 'Lost_Warehouse': '倉庫で紛失', 'Damaged_Warehouse': '倉庫で破損',
    'Damaged_Inbound': '納品で破損', 'Reimbursement_Reversal': '補填の取り消し(見つかった)',
    'CustomerReturn': '返品が戻らない', 'CustomerServiceIssue': 'お客様対応', 'Removal_Order_Lost': '返送で紛失',
    'Removal_Order_Damaged': '返送で破損', 'FeeCorrection': '手数料の訂正', 'Lost_Outbound': '出荷で紛失',
}


def init_tables(conn: sqlite3.Connection) -> None:
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS account_health (
            snapshot_on TEXT PRIMARY KEY, ahr_score REAL, ahr_status TEXT, account_status TEXT,
            odr REAL, policy_json TEXT, fetched_at TEXT);
        CREATE TABLE IF NOT EXISTS fba_returns (
            return_date TEXT, order_id TEXT, sku TEXT, asin TEXT, product_name TEXT, quantity INTEGER,
            disposition TEXT, reason TEXT, status TEXT, lpn TEXT, comments TEXT, first_seen TEXT,
            PRIMARY KEY (order_id, sku, return_date, lpn));
        CREATE TABLE IF NOT EXISTS fba_reimbursements (
            reimbursement_id TEXT, sku TEXT, approval_date TEXT, reason TEXT, asin TEXT, product_name TEXT,
            amount_total REAL, qty_cash INTEGER, qty_inventory INTEGER, qty_total INTEGER,
            original_id TEXT, original_type TEXT, first_seen TEXT,
            PRIMARY KEY (reimbursement_id, sku));
        CREATE TABLE IF NOT EXISTS fba_stranded (
            sku TEXT PRIMARY KEY, asin TEXT, product_name TEXT, date_stranded TEXT, auto_removal_on TEXT,
            reason TEXT, fulfillable INTEGER, unfulfillable INTEGER, first_seen TEXT, fetched_at TEXT);
    ''')


# ---- レポートの取得 ----

def fetch_report(report_type: str, start: datetime | None = None, end: datetime | None = None,
                 options: dict | None = None) -> bytes:
    """レポートを作って、できあがるまで待ち、中身(展開済み)を返す。"""
    from sp_api import client as sp
    body = {'reportType': report_type, 'marketplaceIds': [sp.settings.marketplace_id]}
    if start:
        body['dataStartTime'] = start.strftime('%Y-%m-%dT%H:%M:%SZ')
    if end:
        body['dataEndTime'] = end.strftime('%Y-%m-%dT%H:%M:%SZ')
    if options:
        body['reportOptions'] = options
    report_id = sp._request(f'{REPORTS}/reports', method='POST', body=body)['reportId']
    for _ in range(POLL_LIMIT):
        time.sleep(POLL_SECONDS)
        r = sp._request(f'{REPORTS}/reports/{report_id}')
        status = r.get('processingStatus')
        if status == 'DONE':
            doc = sp._request(f"{REPORTS}/documents/{r['reportDocumentId']}")
            raw = urllib.request.urlopen(doc['url'], timeout=120).read()
            return gzip.decompress(raw) if doc.get('compressionAlgorithm') == 'GZIP' else raw
        if status in ('CANCELLED', 'FATAL'):
            # CANCELLED は「対象期間にデータが無い」ことが多い(返品0件など)
            return b''
    raise TimeoutError(f'{report_type} が {POLL_SECONDS * POLL_LIMIT}秒で終わりませんでした')


def _tsv(raw: bytes) -> list[dict]:
    text = raw.decode('utf-8-sig', errors='replace') if raw else ''
    if not text.strip():
        return []
    return list(csv.DictReader(io.StringIO(text), delimiter='\t'))


def _num(v, cast=float):
    try:
        return cast(v) if v not in (None, '') else None
    except ValueError:
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _is_empty(conn, table) -> bool:
    return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


# ---- 保存 ----

def save_health(conn, data: dict, today: str) -> dict:
    m = (data.get('performanceMetrics') or [{}])[0]
    ahr = m.get('accountHealthRating') or {}
    status = ','.join(s.get('status', '') for s in data.get('accountStatuses') or [])
    odr = ((m.get('orderDefectRate') or {}).get('afn') or {}).get('rate')
    policy = {k: (m.get(k) or {}).get('defectsCount', (m.get(k) or {}).get('count'))
              for k in ('listingPolicyViolations', 'productAuthenticityCustomerComplaints',
                        'productConditionCustomerComplaints', 'productSafetyCustomerComplaints',
                        'receivedIntellectualPropertyComplaints', 'suspectedIntellectualPropertyViolations',
                        'restrictedProductPolicyViolations', 'otherPolicyViolations', 'documentRequests')}
    row = {'snapshot_on': today, 'ahr_score': ahr.get('ahrScore'), 'ahr_status': ahr.get('ahrStatus'),
           'account_status': status, 'odr': odr, 'policy_json': json.dumps(policy, ensure_ascii=False),
           'fetched_at': _now_iso()}
    conn.execute('INSERT OR REPLACE INTO account_health VALUES (:snapshot_on, :ahr_score, :ahr_status, '
                 ':account_status, :odr, :policy_json, :fetched_at)', row)
    return row


def save_returns(conn, rows: list[dict]) -> int:
    seen = '' if _is_empty(conn, 'fba_returns') else _now_iso()
    n = 0
    for r in rows:
        n += conn.execute(
            'INSERT OR IGNORE INTO fba_returns VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (r.get('return-date'), r.get('order-id'), r.get('sku'), r.get('asin'), r.get('product-name'),
             _num(r.get('quantity'), int), r.get('detailed-disposition'), r.get('reason'), r.get('status'),
             r.get('license-plate-number') or '', r.get('customer-comments'), seen)).rowcount
    return n


def save_reimbursements(conn, rows: list[dict]) -> int:
    seen = '' if _is_empty(conn, 'fba_reimbursements') else _now_iso()
    n = 0
    for r in rows:
        n += conn.execute(
            'INSERT OR IGNORE INTO fba_reimbursements VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (r.get('reimbursement-id'), r.get('sku'), r.get('approval-date'), r.get('reason'), r.get('asin'),
             r.get('product-name'), _num(r.get('amount-total')), _num(r.get('quantity-reimbursed-cash'), int),
             _num(r.get('quantity-reimbursed-inventory'), int), _num(r.get('quantity-reimbursed-total'), int),
             r.get('original-reimbursement-id'), r.get('original-reimbursement-type'), seen)).rowcount
    return n


def _us_date(v: str | None) -> str | None:
    try:
        return datetime.strptime(v, '%m/%d/%Y').date().isoformat() if v else None
    except ValueError:
        return v


def save_stranded(conn, rows: list[dict]) -> int:
    """今の滞留在庫で入れ替える。前からあったSKUは first_seen を引き継ぐ。"""
    first = dict(conn.execute('SELECT sku, first_seen FROM fba_stranded'))
    seen = '' if not first and _is_empty(conn, 'fba_stranded') else _now_iso()
    now = _now_iso()
    conn.execute('DELETE FROM fba_stranded')
    for r in rows:
        sku = r.get('sku')
        if not sku:
            continue
        conn.execute('INSERT OR REPLACE INTO fba_stranded VALUES (?,?,?,?,?,?,?,?,?,?)',
                     (sku, r.get('asin'), r.get('product-name'), _us_date(r.get('date-stranded')),
                      _us_date(r.get('Date-to-take-auto-removal')), r.get('stranded-reason'),
                      _num(r.get('fulfillable-qty'), int) or 0, _num(r.get('unfulfillable-qty'), int) or 0,
                      first.get(sku, seen), now))
    return len(rows)


def _watch_asins(pipeline: list) -> dict:
    """出品可否を照会する商品: 手元・発注済み(Amazonに送る前)のもの。"""
    keys = ('awaiting_supplier', 'domestic_transit', 'at_home', 'planned')
    return {r['asin']: r['name'] for r in pipeline if r.get('asin') and any(r.get(k) for k in keys)}


def check_restrictions(conn, pipeline: list) -> list[str]:
    """出品できない→できる、に変わった商品の名前。状態は ledger_state に持つ。"""
    from sp_api import client as sp
    from sp_api.restrictions import STATUS_OK, summarize_restrictions
    prev = json.loads(sl._get_state(conn, RESTRICTION_STATE_KEY) or '{}')
    now_state, opened = {}, []
    for asin, name in _watch_asins(pipeline).items():
        try:
            status, _ = summarize_restrictions(sp.get_listings_restrictions(asin))
        except Exception:
            if asin in prev:
                now_state[asin] = prev[asin]
            continue
        now_state[asin] = status
        if status == STATUS_OK and prev.get(asin) not in (None, STATUS_OK):
            opened.append(name)
        time.sleep(1.0)   # 照会は1秒に約5回まで。余裕を持たせる
    sl._set_state(conn, RESTRICTION_STATE_KEY, json.dumps(now_state, ensure_ascii=False))
    sl._set_state(conn, RESTRICTION_STATE_KEY + '_opened',
                  json.dumps({'at': _now_iso(), 'names': opened}, ensure_ascii=False))
    return opened


def run() -> dict:
    of.init_ops_tables()
    now = datetime.now(timezone.utc)
    today = now.astimezone(JST).date().isoformat()
    end = now - timedelta(minutes=5)
    results, errors = {}, {}
    steps = [
        ('health', lambda: json.loads(fetch_report('GET_V2_SELLER_PERFORMANCE_REPORT') or b'{}')),
        ('returns', lambda: _tsv(fetch_report('GET_FBA_FULFILLMENT_CUSTOMER_RETURNS_DATA',
                                              now - timedelta(days=RETURNS_DAYS), end))),
        ('reimbursements', lambda: _tsv(fetch_report('GET_FBA_REIMBURSEMENTS_DATA', now - timedelta(days=REIMB_DAYS), end))),
        ('stranded', lambda: _tsv(fetch_report('GET_STRANDED_INVENTORY_UI_DATA'))),
    ]
    fetched = {}
    for key, fn in steps:   # 1つ失敗しても他は保存する
        try:
            fetched[key] = fn()
        except Exception as exc:  # noqa: BLE001
            errors[key] = str(exc)[:200]
    with sqlite3.connect(of.DB_PATH) as conn:
        init_tables(conn)
        if 'health' in fetched and fetched['health']:
            row = save_health(conn, fetched['health'], today)
            results['health'] = {'score': row['ahr_score'], 'status': row['ahr_status']}
        if 'returns' in fetched:
            results['returns_new'] = save_returns(conn, fetched['returns'])
        if 'reimbursements' in fetched:
            results['reimbursements_new'] = save_reimbursements(conn, fetched['reimbursements'])
        if 'stranded' in fetched:
            results['stranded'] = save_stranded(conn, fetched['stranded'])
        try:
            results['approved'] = check_restrictions(conn, sl.stock_pipeline())
        except Exception as exc:  # noqa: BLE001
            errors['restrictions'] = str(exc)[:200]
    if errors:
        results['errors'] = errors
    return results


# ---- 朝のまとめ ----

def _name(names: dict, asin: str | None, fallback: str | None) -> str:
    import daily_report
    n = names.get(asin)
    return daily_report.display_name(n) if n else (fallback or asin or '?')[:30]


def summary_lines(since_iso: str | None, names: dict | None = None, today: str | None = None) -> list[str]:
    """朝のまとめの「アカウント」の行。表がまだ無ければ空。"""
    names = names or {}
    since = since_iso or ''
    today_date = datetime.fromisoformat(today).date() if today else datetime.now(JST).date()
    out = []
    with sqlite3.connect(of.DB_PATH) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='account_health'").fetchone():
            return []
        rows = conn.execute('SELECT snapshot_on, ahr_score, ahr_status, policy_json, account_status FROM account_health '
                            'ORDER BY snapshot_on DESC LIMIT 2').fetchall()
        if rows and rows[0][1] is not None:
            day, score, status, policy, account = rows[0]
            diff = ''
            if len(rows) > 1 and rows[1][1] is not None and rows[1][1] != score:
                diff = f'（前回{score - rows[1][1]:+.0f}）'
            goal = '・申請できる点数' if score >= AHR_OK else f'・あと{AHR_OK - score:.0f}点で申請できる'
            marks = [m for m in (AHR_STATUS.get(status, status), ACCOUNT_STATUS.get(account, account)) if m]
            out.append(f'・健全性 {score:.0f}点{diff}{goal}' + (f'（{"・".join(marks)}）' if marks else ''))
            if len(rows) > 1:   # 違反・苦情の件数が増えたら1行ずつ
                now_p, old_p = json.loads(policy or '{}'), json.loads(rows[1][3] or '{}')
                for k, v in now_p.items():
                    if (v or 0) > (old_p.get(k) or 0):
                        out.append(f'・⚠ {POLICY_LABEL.get(k, k)}が{v - (old_p.get(k) or 0)}件増えた（計{v}件）')
        for asin, pname, qty, reason, disp in conn.execute(
                "SELECT asin, product_name, quantity, reason, disposition FROM fba_returns "
                "WHERE first_seen > ? ORDER BY return_date", (since,)):
            out.append(f'・返品: {_name(names, asin, pname)} {qty}個（{RETURN_REASON.get(reason, reason)}・'
                       f'{RETURN_DISPOSITION.get(disp, disp)}）')
        for asin, pname, reason, amount, qty in conn.execute(
                "SELECT asin, product_name, reason, amount_total, qty_total FROM fba_reimbursements "
                "WHERE first_seen > ? ORDER BY approval_date", (since,)):
            sign = '+' if (amount or 0) >= 0 else '−'
            out.append(f'・補填: {_name(names, asin, pname)} {abs(qty or 0)}個 {sign}${abs(amount or 0):.2f}'
                       f'（{REIMB_REASON.get(reason, reason)}）')
        for asin, pname, reason, qty, removal, first in conn.execute(
                'SELECT asin, product_name, reason, fulfillable + unfulfillable, auto_removal_on, first_seen '
                'FROM fba_stranded ORDER BY auto_removal_on'):
            left = (datetime.fromisoformat(removal).date() - today_date).days if removal else None
            if first > since or (left is not None and left <= STRANDED_SOON_DAYS):
                when = f'・{removal[5:].replace("-", "/").lstrip("0")}に自動返送、あと{left}日' if removal else ''
                out.append(f'・滞留: {_name(names, asin, pname)} {qty}個（{STRANDED_REASON.get(reason, reason)}{when}）')
        opened = json.loads(sl._get_state(conn, RESTRICTION_STATE_KEY + '_opened') or '{}')
        if opened.get('names') and opened.get('at', '') > since:
            import daily_report
            out.append('・出品できるようになった: ' + '、'.join(daily_report.display_name(n) for n in opened['names']))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description='健全性・返品・補填・滞留・出品可否を取得して保存(読み取りのみ)')
    parser.add_argument('--summary', action='store_true', help='朝のまとめの行を表示するだけ(取得しない)')
    parser.add_argument('--since', help='--summary で「新しい」とみなす時刻(ISO、省略時は24時間前)')
    args = parser.parse_args()
    if args.summary:
        since = args.since or (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        print('\n'.join(summary_lines(since)) or '(なし)')
        return
    print(json.dumps(run(), ensure_ascii=False))


if __name__ == '__main__':
    main()
