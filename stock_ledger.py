#!/usr/bin/env python3
"""在庫台帳。メールをイベントとして取り込み、ASINごとの在庫パイプラインを返す。

パイプライン: SD注文 -> 仕入先出荷 -> 自宅着 -> FBA納品プラン(TNK入庫/国際輸送) -> FBA在庫 -> 販売
- 仕入れ側は jp_purchase_records(SD受付番号単位)に状態列を持たせる
- FBA側は SP-API同期済みの sp_inbound_shipment(_items)/sp_fba_inventory/sp_order_items
- TNK・Amazonのメールは ops_events にだけ記録し、集計時に参照する
メールが来ないのは自宅着だけなので mark_received() で口頭報告を登録する。

使い方(AWS上で実行。DBはAWSが正本。手順は .claude/skills/mail-check/SKILL.md):
    stock_ledger.py since                    # 次回Gmail検索の開始日
    stock_ledger.py ingest emails.json       # [{id, subject, sender, date, body}, ...] 新しい動き+要対応を表示
    stock_ledger.py stock [--json]
    stock_ledger.py alerts
    stock_ledger.py received --tracking 140418920994 [--on 2026-10-10] [--undo]
    stock_ledger.py brand SUN-STAR pending --note "再申請中"
    stock_ledger.py map-sd 15913004S3 B0CBDKXTD2
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import ops_finance as of
import sd_email_parser as sdp

JST = timezone(timedelta(hours=9))

SD_ORDERED = 'sd_ordered'
SD_SHIP_SCHEDULED = 'sd_ship_scheduled'
SD_SHIPPED = 'sd_shipped'
HOME_RECEIVED = 'home_received'
TNK_ARRIVED = 'tnk_arrived'
TNK_SHIPPED = 'tnk_shipped'
BRAND_APPROVED = 'brand_approved'
BRAND_REJECTED = 'brand_rejected'
BRAND_DROPPED = 'brand_dropped'   # 却下のまま見送り(CEO判断)。要対応に出さない
BRAND_PENDING = 'brand_pending'
LISTING_CREATED = 'listing_created'
FBA_CHECKED_IN = 'fba_checked_in'
PRICE_SUPPRESSED = 'price_suppressed'
PAID_SETTLED = 'paid_settled'
PAID_RECEIVED = 'paid_received'
FBA_RECEIVING = 'fba_receiving'
FBA_CLOSED = 'fba_closed'
FBA_IN_STOCK = 'fba_in_stock'
FBA_STOCK_OUT = 'fba_stock_out'

# 在庫日数がこれを下回ったら発注の目安(SD発注->FBA到着の実績が約10〜14日)
REORDER_COVER_DAYS = 14

# SP-APIのshipment statusのうち「FCが受け取った」もの
FC_RECEIVED_STATUSES = {'DELIVERED', 'CHECKED_IN', 'RECEIVING', 'CLOSED'}

ITEM_BLOCK_SPLIT = re.compile(r'(?=\[\s*発注日\s*\])')
SD_FIELDS = {
    'orderDate': r'発注日\s*\]\s*([0-9]{4})/([0-9]{2})/([0-9]{2})',
    'sdReceptionNo': r'受付番号\s*\]\s*([0-9]+)',
    'sdProductNo': r'SD品番\s*\]\s*(\S+)',
    'productName': r'商品名\s*\]\s*(.+)',
    'janCode': r'JANコード\s*\][ \t　]*([0-9]+)',
    'variant': r'内訳\s*\]\s*(.+)',
    'quantity': r'注文点数\s*\]\s*([0-9,]+)点',
    'unitPriceJpy': r'注文単価\s*\]\s*[\\¥]?([0-9,]+)',
    'amountJpy': r'注文(?:金額|合計)\s*\]\s*[\\¥]?([0-9,]+)',
    'expectedShipDate': r'出荷予定日\s*\]\s*([0-9]{4})/([0-9]{2})/([0-9]{2})',
}
SUPPLIER_NAME = re.compile(r'出展企業名\s*[：:]\s*(.+)')
CARRIER = re.compile(r'■配送業者\s*\n\s*(\S+)')
TRACKING = re.compile(r'■送り状番号\s*\n\s*([0-9-]+)')
ACTUAL_SHIPPING = re.compile(r'送\s*料\s*\]\s*[\\¥]?([0-9,]+)')
COUPON = re.compile(r'クーポン利用\s*\]\s*(-?[0-9,]+)')
TNK_FIELD = re.compile(r'^\s*([^:\n]+?)\s*:\s*(.+?)\s*$', re.MULTILINE)
BRAND_SUBJECT = re.compile(r'Brand Approval Request for (.+?)\s*$')
LISTING_SUBJECT = re.compile(r'Amazon Listing Created - (\S+)')
PAID_DATE = re.compile(r'決済確定日\s*\]\s*([0-9]{4})/([0-9]{2})/([0-9]{2})')
PAID_AMOUNT = re.compile(r'合計金額\s*\]\s*[\\¥￥]?\s*([0-9,]+)')
PRICE_ROW = re.compile(r'\|\s*(B0[0-9A-Z]{8})\s*\|\s*(\S+)\s*\|\s*(.+?)\s*\|\s*[¥$￥]\s*([0-9,.]+)\s*\|')
FBA_INBOUND_SUBJECT = re.compile(r'FBA Inbound Shipment (Checked-In|Receiving|Closed) \((FBA\w+)\)')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jst_date(iso: str | None) -> str | None:
    if not iso:
        return None
    dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST).date().isoformat()


def _num(value):
    return None if value is None else float(value.replace(',', ''))


def classify(subject: str) -> str | None:
    subject = subject or ''
    if 'ご注文内容控え' in subject:
        return SD_ORDERED
    if '出荷予定日のご連絡' in subject:
        return SD_SHIP_SCHEDULED
    if '出荷完了いたしました' in subject:
        return SD_SHIPPED
    if 'TNK Logistics' in subject and '到着しました' in subject:
        return TNK_ARRIVED
    if 'TNK Logistics' in subject and '発送しました' in subject:
        return TNK_SHIPPED
    if BRAND_SUBJECT.search(subject):
        return 'brand'
    if LISTING_SUBJECT.search(subject):
        return LISTING_CREATED
    if FBA_INBOUND_SUBJECT.search(subject):
        return 'fba_inbound'
    if '価格の誤設定' in subject:
        return PRICE_SUPPRESSED
    if 'Paid' in subject and '決済確定のお知らせ' in subject:
        return PAID_SETTLED
    if 'Paid' in subject and 'ご入金ありがとうございます' in subject:
        return PAID_RECEIVED
    return None


def parse_sd_items(body: str) -> list:
    """出荷予定日・出荷完了メールの商品行。各行は[発注日]から始まる。"""
    supplier_match = SUPPLIER_NAME.search(body)
    supplier = supplier_match.group(1).strip() if supplier_match else None
    items = []
    for block in ITEM_BLOCK_SPLIT.split(body):
        if '受付番号' not in block:
            continue
        fields = {}
        for key, pattern in SD_FIELDS.items():
            m = re.search(pattern, block)
            if not m:
                fields[key] = None
            elif key in ('orderDate', 'expectedShipDate'):
                fields[key] = '-'.join(m.groups())
            else:
                fields[key] = m.group(1).strip()
        items.append({
            'orderDate': fields['orderDate'],
            'sdReceptionNo': fields['sdReceptionNo'],
            'supplierName': supplier,
            'sdProductNo': fields['sdProductNo'],
            'productName': fields['productName'],
            'janCode': fields['janCode'],
            'variant': fields['variant'],
            'unitPriceJpy': _num(fields['unitPriceJpy']),
            'quantity': int(_num(fields['quantity'])) if fields['quantity'] else None,
            'amountJpy': _num(fields['amountJpy']),
            'expectedShipDate': fields['expectedShipDate'],
        })
    return items


def parse_sd_shipment(body: str) -> dict:
    carrier = CARRIER.search(body)
    tracking = TRACKING.search(body)
    shipping = ACTUAL_SHIPPING.search(body)
    coupon = COUPON.search(body)
    net_shipping = max((_num(shipping.group(1)) if shipping else 0.0) - (abs(_num(coupon.group(1))) if coupon else 0.0), 0.0)
    return {
        'carrier': carrier.group(1) if carrier else None,
        'trackingNo': tracking.group(1).replace('-', '') if tracking else None,
        'netShippingJpy': net_shipping,
    }


def parse_tnk(body: str) -> dict:
    fields = dict(TNK_FIELD.findall(body))

    def get(label):
        return fields.get(label)

    def kg(label):
        value = get(label)
        return float(value.replace('kg', '').strip()) if value else None

    service = get('配送方法')
    tracking_no = get('追跡番号')
    if not tracking_no and service:
        # 配送方法が空のメールは「配送方法: 追跡番号: 123…」と1行に並ぶので、サービス欄から番号を拾う
        embedded = re.match(r'追跡番号\s*:\s*(\d+)$', service)
        if embedded:
            tracking_no, service = embedded.group(1), None
    return {
        'fbaShipmentId': get('FBAシップメントID'),
        'date': get('受付日') or get('発送日'),
        'boxes': int(get('荷受けした箱数') or get('発送した箱数') or 0) or None,
        'fc': get('宛先FC名'),
        'plannedShipDate': get('発送予定日'),
        'volumetricKg': kg('容積重量'),
        'actualKg': kg('実重量'),
        'courier': get('クーリエ'),
        'service': service,
        'trackingNo': tracking_no,
    }


def parse_brand(subject: str, body: str) -> tuple[str, str]:
    brand = BRAND_SUBJECT.search(subject).group(1).strip()
    lowered = (body or '').lower()
    if 'not eligible' in lowered:
        return brand, BRAND_REJECTED
    if 'approved your application' in lowered or 'you are now approved' in lowered:
        return brand, BRAND_APPROVED
    return brand, BRAND_PENDING


def _record_event(conn, source_id, event_type, occurred_on, ref, detail) -> bool:
    cur = conn.execute(
        '''INSERT OR IGNORE INTO ops_events (source_id, event_type, occurred_on, ref, detail, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (source_id, event_type, occurred_on, ref, json.dumps(detail, ensure_ascii=False), _now()),
    )
    return cur.rowcount == 1


def _resolve_asins(conn) -> None:
    conn.execute(
        '''UPDATE jp_purchase_records SET asin = (
               SELECT asin FROM sd_product_asin_map m WHERE m.sd_product_no = jp_purchase_records.sd_product_no)
           WHERE asin IS NULL AND sd_product_no IN (SELECT sd_product_no FROM sd_product_asin_map)'''
    )


def _upsert_purchases(records: list) -> None:
    for record in records:
        of.upsert_jp_purchase_record({k: record.get(k) for k in (
            'orderDate', 'sdReceptionNo', 'supplierName', 'sdProductNo', 'productName',
            'janCode', 'variant', 'unitPriceJpy', 'quantity', 'amountJpy')})


def ingest_email(email: dict) -> list:
    """email: {id, subject, sender, date(ISO), body}。新しく記録したイベントの説明を返す。"""
    of.init_ops_tables()
    kind = classify(email.get('subject'))
    if not kind:
        return []
    body = email.get('body') or ''
    source_id = email['id']
    received_on = _jst_date(email.get('date'))
    new_events = []

    if kind == SD_ORDERED:
        order_date = sdp.extract_order_date(body) or received_on
        records = sdp.parse_email_body(body, order_date=order_date)
        _upsert_purchases(records)
        for (supplier, net) in {(r['supplierName'], r['netShippingJpy']) for r in records}:
            if net and net > 0:
                of.allocate_order_shipping(supplier, order_date, net)
        with sqlite3.connect(of.DB_PATH) as conn:
            for r in records:
                if _record_event(conn, source_id, SD_ORDERED, order_date, r['sdReceptionNo'], {'qty': r['quantity']}):
                    new_events.append(f"注文 {r['supplierName']} {r['productName']} {r.get('variant') or ''} ×{r['quantity']}")
            _resolve_asins(conn)

    elif kind in (SD_SHIP_SCHEDULED, SD_SHIPPED):
        items = parse_sd_items(body)
        _upsert_purchases(items)
        shipment = parse_sd_shipment(body) if kind == SD_SHIPPED else {}
        with sqlite3.connect(of.DB_PATH) as conn:
            for item in items:
                if kind == SD_SHIP_SCHEDULED:
                    conn.execute('UPDATE jp_purchase_records SET expected_ship_date = ? WHERE sd_reception_no = ?',
                                 (item['expectedShipDate'], item['sdReceptionNo']))
                    occurred = item['expectedShipDate']
                    label = f"出荷予定 {item['expectedShipDate']}"
                else:
                    conn.execute(
                        '''UPDATE jp_purchase_records SET supplier_shipped_at = ?, carrier = ?, tracking_no = ?
                           WHERE sd_reception_no = ?''',
                        (received_on, shipment['carrier'], shipment['trackingNo'], item['sdReceptionNo']),
                    )
                    occurred = received_on
                    label = f"仕入先出荷 {shipment['carrier']} {shipment['trackingNo']}"
                if _record_event(conn, source_id, kind, occurred, item['sdReceptionNo'], {'qty': item['quantity'], **shipment}):
                    new_events.append(f"{label} {item['supplierName']} {item['productName']} {item['variant'] or ''} ×{item['quantity']}")
            _resolve_asins(conn)
        if shipment.get('netShippingJpy'):
            for (supplier, order_date) in {(i['supplierName'], i['orderDate']) for i in items}:
                of.allocate_order_shipping(supplier, order_date, shipment['netShippingJpy'])

    elif kind in (TNK_ARRIVED, TNK_SHIPPED):
        info = parse_tnk(body)
        with sqlite3.connect(of.DB_PATH) as conn:
            if _record_event(conn, source_id, kind, info['date'] or received_on, info['fbaShipmentId'], info):
                verb = 'TNK入庫' if kind == TNK_ARRIVED else f"TNK発送 {info['courier']} {info['trackingNo']} 実重量{info['actualKg']}kg"
                new_events.append(f"{verb} {info['fbaShipmentId']} → {info['fc']}")

    elif kind == 'brand':
        brand, event_type = parse_brand(email['subject'], body)
        with sqlite3.connect(of.DB_PATH) as conn:
            if _record_event(conn, source_id, event_type, received_on, brand, {'subject': email['subject']}):
                new_events.append({BRAND_APPROVED: 'ブランド承認', BRAND_REJECTED: 'ブランド却下', BRAND_PENDING: 'ブランド審査中'}[event_type] + f' {brand}')

    elif kind == 'fba_inbound':
        step, shipment_id = FBA_INBOUND_SUBJECT.search(email['subject']).groups()
        event_type = {'Checked-In': FBA_CHECKED_IN, 'Receiving': FBA_RECEIVING, 'Closed': FBA_CLOSED}[step]
        with sqlite3.connect(of.DB_PATH) as conn:
            if _record_event(conn, source_id, event_type, received_on, shipment_id, {'via': 'email'}):
                new_events.append({FBA_CHECKED_IN: 'FBA着荷', FBA_RECEIVING: 'FBA受領開始', FBA_CLOSED: 'FBA受領完了'}[event_type] + f' {shipment_id}')

    elif kind == PRICE_SUPPRESSED:
        marketplace = 'amazon.co.jp' if 'amazon.co.jp' in body.lower() else 'amazon(不明)'
        with sqlite3.connect(of.DB_PATH) as conn:
            for asin, sku, title, price in PRICE_ROW.findall(body):
                if _record_event(conn, source_id, PRICE_SUPPRESSED, received_on, sku,
                                 {'asin': asin, 'price': price, 'marketplace': marketplace, 'title': title}):
                    new_events.append(f'価格の誤設定で出品停止 {marketplace} {sku} {price}')

    elif kind == PAID_SETTLED:
        date_match, amount_match = PAID_DATE.search(body), PAID_AMOUNT.search(body)
        if date_match and amount_match:
            settled_on = '-'.join(date_match.groups())
            amount = _num(amount_match.group(1))
            with sqlite3.connect(of.DB_PATH) as conn:
                cur = conn.execute(
                    'INSERT OR IGNORE INTO sd_settlements (source_id, settled_on, amount_jpy, month) VALUES (?, ?, ?, ?)',
                    (source_id, settled_on, amount, settled_on[:7]))
                if cur.rowcount == 1:
                    new_events.append(f'Paid決済確定 {settled_on} ¥{amount:,.0f}')

    elif kind == PAID_RECEIVED:
        with sqlite3.connect(of.DB_PATH) as conn:
            if _record_event(conn, source_id, PAID_RECEIVED, received_on, source_id, {'note': '入金確認(金額はメールに無い)'}):
                # 入金メールには月も金額もないので、請求書発行済み(当月より前)で一番古い未払いの月に当てる。違えば paid で直す。
                this_month = received_on[:7]
                row = conn.execute('SELECT month, SUM(amount_jpy) FROM sd_settlements WHERE paid_on IS NULL AND month < ? '
                                   'GROUP BY month ORDER BY month LIMIT 1', (this_month,)).fetchone()
                if row:
                    conn.execute('UPDATE sd_settlements SET paid_on = ?, paid_note = ? WHERE month = ?',
                                 (received_on, 'Paid入金メールから自動(最古の未払い月に充当)', row[0]))
                    new_events.append(f'Paid入金確認 {received_on} → {row[0]}分 ¥{row[1]:,.0f} を入金済みにした（違う月なら paid で直す）')
                else:
                    new_events.append(f'Paid入金確認 {received_on}（未払いの月がないので登録なし）')

    elif kind == LISTING_CREATED:
        sku = LISTING_SUBJECT.search(email['subject']).group(1)
        with sqlite3.connect(of.DB_PATH) as conn:
            if _record_event(conn, source_id, LISTING_CREATED, received_on, sku, {}):
                new_events.append(f'出品作成 {sku}')

    return new_events


def mark_received(*, tracking_no: str | None = None, reception_nos: list | None = None, on: str | None = None,
                  undo: bool = False) -> int:
    """自宅着の口頭報告を登録する(undo=Trueで取り消し)。送り状番号か受付番号で指定。"""
    of.init_ops_tables()
    on = on or datetime.now(JST).date().isoformat()
    with sqlite3.connect(of.DB_PATH) as conn:
        if tracking_no:
            rows = conn.execute('SELECT sd_reception_no FROM jp_purchase_records WHERE tracking_no = ?',
                                (tracking_no.replace('-', ''),)).fetchall()
        else:
            rows = [(r,) for r in reception_nos or []]
        for (reception_no,) in rows:
            conn.execute('UPDATE jp_purchase_records SET received_at = ? WHERE sd_reception_no = ?',
                         (None if undo else on, reception_no))
            if undo:
                conn.execute('DELETE FROM ops_events WHERE event_type = ? AND ref = ?', (HOME_RECEIVED, reception_no))
            else:
                _record_event(conn, f'manual:{_now()}', HOME_RECEIVED, on, reception_no, {'tracking_no': tracking_no})
    return len(rows)


def _get_state(conn, key):
    row = conn.execute('SELECT value FROM ledger_state WHERE key = ?', (key,)).fetchone()
    return row[0] if row else None


def _set_state(conn, key, value):
    conn.execute('INSERT INTO ledger_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                 (key, value))


def ingest_batch(emails: list) -> list:
    """複数メールを取り込み、取り込み位置(最新メールの日時)を進める。"""
    new_events = []
    for email in emails:
        new_events += ingest_email(email)
    dates = [e['date'] for e in emails if e.get('date')]
    with sqlite3.connect(of.DB_PATH) as conn:
        _set_state(conn, 'last_ingest_at', _now())
        latest = max(dates + [_get_state(conn, 'last_email_date') or ''])
        if latest:
            _set_state(conn, 'last_email_date', latest)
    return new_events


def gmail_since(default_days: int = 14) -> str:
    """次回のGmail検索の開始日(after:YYYY/MM/DD)。取り込み済みの最新メールの1日前から
    (重複取り込みは無害なので、取りこぼしを避ける側に倒す)。"""
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        latest = _get_state(conn, 'last_email_date')
    if latest:
        start = datetime.fromisoformat(latest.replace('Z', '+00:00')).astimezone(JST).date() - timedelta(days=1)
    else:
        start = datetime.now(JST).date() - timedelta(days=default_days)
    return start.strftime('%Y/%m/%d')


def record_brand_status(brand: str, status: str, note: str = '', on: str | None = None) -> None:
    """再申請など、メール以外で分かったブランド状況を登録する。"""
    event_type = {'approved': BRAND_APPROVED, 'rejected': BRAND_REJECTED, 'pending': BRAND_PENDING,
                  'dropped': BRAND_DROPPED}[status]
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        _record_event(conn, f'manual:{_now()}', event_type, on or datetime.now(JST).date().isoformat(), brand, {'note': note})


def mark_month_paid(month: str, on: str, note: str = '') -> int:
    """その月(ご利用月)の決済確定分を、入金済みにする。"""
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        return conn.execute('UPDATE sd_settlements SET paid_on = ?, paid_note = ? WHERE month = ?', (on, note, month)).rowcount


def payments_summary(today: str | None = None) -> dict:
    """月ごとの決済確定額と支払い状況、未出荷(未決済)の仕入れの見込み額。"""
    of.init_ops_tables()
    today_date = datetime.fromisoformat(today).date() if today else datetime.now(JST).date()
    this_month = today_date.strftime('%Y-%m')
    with sqlite3.connect(of.DB_PATH) as conn:
        months = []
        for month, total, count, paid_on, paid_note, unpaid in conn.execute(
                'SELECT month, SUM(amount_jpy), COUNT(*), MAX(paid_on), MAX(paid_note), SUM(paid_on IS NULL) '
                'FROM sd_settlements GROUP BY month ORDER BY month'):
            if not unpaid:
                status = '入金済み'
            elif month >= this_month:
                status = '当月分(請求書は翌月初3営業日)'
            else:
                status = '請求書発行済み・入金未確認'
            months.append({'month': month, 'total': total, 'notices': count, 'paid_on': paid_on, 'note': paid_note, 'status': status})
        pending = conn.execute(
            'SELECT supplier_name, order_date, SUM(amount_jpy) * 1.1 FROM jp_purchase_records '
            'WHERE supplier_shipped_at IS NULL AND received_at IS NULL GROUP BY supplier_name, order_date').fetchall()
    return {'months': months,
            'unsettled': [{'supplier': a, 'order_date': b, 'estimated_total_incl_tax': round(c or 0)} for a, b, c in pending],
            'unpaid_total': sum(m['total'] for m in months if m['paid_on'] is None)}


DOMESTIC_TRANSIT_ALERT_DAYS = 3
INTL_TRANSIT_ALERT_DAYS = 10


def alerts(today: str | None = None) -> list:
    """人が対応すべきことの一覧。"""
    of.init_ops_tables()
    today_date = datetime.fromisoformat(today).date() if today else datetime.now(JST).date()
    today_iso = today_date.isoformat()
    result = []
    with sqlite3.connect(of.DB_PATH) as conn:
        other_channel = {r[0] for r in conn.execute("SELECT ref FROM ops_events WHERE event_type = 'channel_other'")}

        for brand, event_type, on in conn.execute(
            '''SELECT ref, event_type, occurred_on FROM ops_events e
               WHERE event_type IN (?, ?, ?, ?) AND id = (
                   SELECT id FROM ops_events WHERE ref = e.ref AND event_type IN (?, ?, ?, ?)
                   ORDER BY occurred_on DESC, id DESC LIMIT 1)''',
            (BRAND_APPROVED, BRAND_REJECTED, BRAND_PENDING, BRAND_DROPPED) * 2,
        ):
            if event_type == BRAND_REJECTED:
                result.append(f'ブランド却下: {brand}（{on}）。仕入れ済み・発注予定があれば再申請か販路変更を判断')
            elif event_type == BRAND_PENDING:
                result.append(f'ブランド審査中: {brand}（{on}〜）。結果が出るまで納品プランに入れない')

        for reception, supplier, name, variant, expected in conn.execute(
            '''SELECT sd_reception_no, supplier_name, product_name, variant, expected_ship_date FROM jp_purchase_records
               WHERE supplier_shipped_at IS NULL AND received_at IS NULL AND length(expected_ship_date) = 10
                 AND expected_ship_date < ?''', (today_iso,)
        ):
            result.append(f'出荷予定日超過: {supplier} {name} {variant or ""}（予定{expected}）')

        limit = (today_date - timedelta(days=DOMESTIC_TRANSIT_ALERT_DAYS)).isoformat()
        for supplier, carrier, tracking, shipped, count in conn.execute(
            '''SELECT supplier_name, carrier, tracking_no, supplier_shipped_at, COUNT(*) FROM jp_purchase_records
               WHERE received_at IS NULL AND supplier_shipped_at IS NOT NULL AND supplier_shipped_at <= ?
               GROUP BY supplier_name, carrier, tracking_no, supplier_shipped_at''', (limit,)
        ):
            result.append(f'国内輸送{(today_date - datetime.fromisoformat(shipped).date()).days}日経過: {supplier} {carrier} {tracking}（{count}行）。届いていれば「届いた」、未着なら追跡確認')

        for reception, name, variant in conn.execute(
            'SELECT sd_reception_no, product_name, variant FROM jp_purchase_records WHERE asin IS NULL'
        ):
            if reception not in other_channel:
                result.append(f'ASIN未紐付け: {name} {variant or ""}（受付番号{reception}）。出品するならmap-sdで紐付け')

        intl_limit = (today_date - timedelta(days=INTL_TRANSIT_ALERT_DAYS)).isoformat()
        for confirmation_id, shipped_on in conn.execute(
            '''SELECT e.ref, e.occurred_on FROM ops_events e JOIN sp_inbound_shipments s ON s.shipment_confirmation_id = e.ref
               WHERE e.event_type = ? AND e.occurred_on <= ? AND UPPER(IFNULL(s.status, '')) NOT IN ({})'''.format(
                ','.join('?' * len(FC_RECEIVED_STATUSES))),
            (TNK_SHIPPED, intl_limit, *FC_RECEIVED_STATUSES),
        ):
            result.append(f'FBA受領待ち{(today_date - datetime.fromisoformat(shipped_on).date()).days}日: {confirmation_id}（TNK発送{shipped_on}）。Seller Centralで受領状況を確認')
    recent = (today_date - timedelta(days=14)).isoformat()
    with sqlite3.connect(of.DB_PATH) as conn:
        for sku, on, detail in conn.execute(
                "SELECT ref, occurred_on, detail FROM ops_events WHERE event_type = ? AND occurred_on >= ? ORDER BY occurred_on DESC",
                (PRICE_SUPPRESSED, recent)):
            info = json.loads(detail or '{}')
            result.append(f"価格の誤設定で出品停止({on}): {info.get('marketplace')} {sku} 価格{info.get('price')}。"
                          "国際出品(Build International Listings)の接続を確認")
    this_month = today_date.strftime('%Y-%m')
    for m in payments_summary(today)['months']:
        if m['paid_on'] is None and m['month'] < this_month:
            result.append(f"SDの支払い未確認: {m['month']}分 ¥{m['total']:,.0f}（請求書は発行済み。払ったら paid --month {m['month']} で登録）")
    # 相場での利益低下(ROI)は価格戦略の話なので、要対応ではなく価格の提案(price_strategy.build_price_digest)に出す(CEO 2026-11-11)
    return result


def set_sd_product_asin(sd_product_no: str, asin: str) -> None:
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        conn.execute('''INSERT INTO sd_product_asin_map (sd_product_no, asin) VALUES (?, ?)
                        ON CONFLICT(sd_product_no) DO UPDATE SET asin = excluded.asin''', (sd_product_no, asin))
        _resolve_asins(conn)


def _shipment_stage(conn, confirmation_id: str | None, sp_status: str | None) -> str:
    events = {row[0] for row in conn.execute('SELECT event_type FROM ops_events WHERE ref = ?', (confirmation_id,))}
    if (sp_status or '').upper() in FC_RECEIVED_STATUSES or events & {FBA_CHECKED_IN, FBA_RECEIVING, FBA_CLOSED}:
        return 'fc_received'
    if TNK_SHIPPED in events:
        return 'intl_transit'
    if TNK_ARRIVED in events:
        return 'at_tnk'
    return 'planned'


def stock_pipeline(today: str | None = None) -> list:
    """ASINごとの在庫パイプライン。数量の意味:
    awaiting_supplier=未出荷 / domestic_transit=仕入先出荷済み・自宅未着 / at_home=自宅にあり納品プラン未割当 /
    planned=納品プラン済み・TNK未着 / at_tnk / intl_transit / fba_available=FBA販売可能 / sold_30d"""
    of.init_ops_tables()
    today_date = datetime.fromisoformat(today).date() if today else datetime.now(JST).date()
    since = (today_date - timedelta(days=30)).isoformat()
    rows = {}

    def row_for(asin, name=None):
        if asin not in rows:
            rows[asin] = {'asin': asin, 'name': name, 'awaiting_supplier': 0, 'domestic_transit': 0, 'received': 0,
                          'planned': 0, 'at_tnk': 0, 'intl_transit': 0, 'fc_received_inbound': 0, 'fc_arrived': 0,
                          'fba_available': 0, 'sold_30d': 0, 'shipments': []}
        if name and not rows[asin]['name']:
            rows[asin]['name'] = name
        return rows[asin]

    with sqlite3.connect(of.DB_PATH) as conn:
        for asin, sd_no, name, variant, qty, shipped, received in conn.execute(
            '''SELECT asin, sd_product_no, product_name, variant, quantity, supplier_shipped_at, received_at
               FROM jp_purchase_records ORDER BY order_date DESC'''
        ):
            label = ' '.join(x for x in (name, variant) if x)
            row = row_for(asin or f'(未紐付け:{sd_no})', label)
            if received:
                row['received'] += qty or 0
            elif shipped:
                row['domestic_transit'] += qty or 0
            else:
                row['awaiting_supplier'] += qty or 0

        for confirmation_id, sp_status, asin, sku, qty in conn.execute(
            '''SELECT s.shipment_confirmation_id, s.status, i.asin, i.sku, i.quantity
               FROM sp_inbound_shipment_items i JOIN sp_inbound_shipments s ON s.shipment_id = i.shipment_id
               WHERE UPPER(IFNULL(s.status, '')) NOT IN ('CANCELLED', 'DELETED', 'ERROR')'''
        ):
            stage = _shipment_stage(conn, confirmation_id, sp_status)
            row = row_for(asin, sku)
            # FCに着いた便の数は足さない(受領済みの分はFBA在庫と二重になる)。受領中の数はAmazonの在庫データから取る
            if stage == 'fc_received':
                row['fc_arrived'] += qty or 0
            else:
                row[stage] += qty or 0
            row['shipments'].append({'id': confirmation_id, 'stage': stage, 'qty': qty})

        for asin, sku, qty, receiving in conn.execute(
                'SELECT asin, sku, fulfillable_quantity, inbound_receiving_quantity FROM sp_fba_inventory'):
            row = row_for(asin, sku)
            row['fba_available'] = qty or 0
            row['fc_received_inbound'] = receiving or 0

        for asin, qty in conn.execute(
            '''SELECT i.asin, SUM(i.quantity) FROM sp_order_items i JOIN sp_orders o ON o.order_id = i.order_id
               WHERE o.purchase_date >= ? AND IFNULL(o.order_status, '') != 'Canceled' GROUP BY i.asin''', (since,)
        ):
            row_for(asin)['sold_30d'] = qty or 0

        in_stock_days = of.in_stock_days_by_asin(conn, since, today_date.isoformat())

    result = []
    for row in rows.values():
        sent = row['planned'] + row['at_tnk'] + row['intl_transit'] + row['fc_arrived']
        row['at_home'] = max(row['received'] - sent, 0)
        pipeline_total = (row['at_home'] + row['planned'] + row['at_tnk'] + row['intl_transit']
                          + row['fc_received_inbound'] + row['fba_available'])
        # 30日で割ると在庫切れの期間の分だけ販売ペースが低く出るので、在庫があった日数で割る
        row['in_stock_days'] = in_stock_days.get(row['asin'], 0)
        daily = row['sold_30d'] / row['in_stock_days'] if row['in_stock_days'] else 0   # 在庫0日=予約注文のみ
        row['days_of_cover'] = round(pipeline_total / daily, 1) if daily else None
        row['cover_tentative'] = row['days_of_cover'] is not None and row['in_stock_days'] < of.MIN_IN_STOCK_DAYS
        result.append(row)
    result.sort(key=lambda r: (r['days_of_cover'] is None, r['days_of_cover'] or 0, r['asin']))
    return result


def record_sp_changes() -> list:
    """sp_api_sync.pyの最後に呼ぶ。前回同期との差分(FBA受領・在庫化・在庫切れ)をイベントにする。
    初回は基準となるスナップショットを保存するだけ。"""
    of.init_ops_tables()
    today = datetime.now(JST).date().isoformat()
    source_id = f'sp_sync:{_now()}'
    new_events = []
    with sqlite3.connect(of.DB_PATH) as conn:
        shipments = {cid: (status or '').upper() for cid, status in
                     conn.execute('SELECT shipment_confirmation_id, status FROM sp_inbound_shipments')}
        inventory = {asin: qty or 0 for asin, qty in conn.execute('SELECT asin, fulfillable_quantity FROM sp_fba_inventory')}
        previous = _get_state(conn, 'sp_snapshot')
        _set_state(conn, 'sp_snapshot', json.dumps({'shipments': shipments, 'inventory': inventory}))
        if previous is None:
            return []
        previous = json.loads(previous)
        for cid, status in shipments.items():
            if status == previous['shipments'].get(cid):
                continue
            if status == 'CLOSED':
                event_type = FBA_CLOSED
            elif status in FC_RECEIVED_STATUSES:
                event_type = FBA_RECEIVING
            else:
                continue
            if _record_event(conn, source_id, event_type, today, cid, {'status': status}):
                new_events.append(f'{event_type} {cid}')
        # 売り切れて在庫一覧から消えたASINも在庫切れとして扱う
        for asin in previous['inventory'].keys() - inventory.keys():
            if previous['inventory'][asin] > 0 and _record_event(
                    conn, source_id, FBA_STOCK_OUT, today, asin, {'before': previous['inventory'][asin]}):
                new_events.append(f'{FBA_STOCK_OUT} {asin}')
        for asin, qty in inventory.items():
            before = previous['inventory'].get(asin, 0)
            if before > 0 and qty == 0:
                event_type, detail = FBA_STOCK_OUT, {'before': before}
            elif before == 0 and qty > 0:
                event_type, detail = FBA_IN_STOCK, {'qty': qty}
            else:
                continue
            if _record_event(conn, source_id, event_type, today, asin, detail):
                new_events.append(f'{event_type} {asin}')
    return new_events


def _short(name: str | None, length: int = 18) -> str:
    name = re.sub(r'【[^】]*】', '', name or '').strip()
    return name if len(name) <= length else name[:length] + '…'


def movements(since_iso: str, names: dict, include_stock_changes: bool = True) -> list:
    """前回通知以降の動き(発注・出荷・入庫・ブランド等)を、便・企業ごとにまとめた1行ずつのリスト。
    include_stock_changes=Falseなら、ASINごとのFBA在庫化・在庫切れは含めない(在庫の変化として別に書くとき)。"""
    groups = {}

    def add(key, label, qty=0, items=None):
        group = groups.setdefault(key, {'label': label, 'qty': 0, 'items': set()})
        group['qty'] += qty or 0
        if items:
            group['items'].add(items)

    with sqlite3.connect(of.DB_PATH) as conn:
        purchases = {r[0]: r[1:] for r in conn.execute(
            'SELECT sd_reception_no, supplier_name, quantity, amount_jpy, carrier, tracking_no FROM jp_purchase_records')}
        for event_type, occurred_on, ref, detail in conn.execute(
            'SELECT event_type, occurred_on, ref, detail FROM ops_events WHERE recorded_at > ? ORDER BY id', (since_iso,)
        ):
            detail = json.loads(detail or '{}')
            supplier, qty, amount, carrier, tracking = purchases.get(ref, (None, None, None, None, None))
            if event_type == SD_ORDERED:
                add((event_type, supplier), f'発注 {supplier}', qty, ref)
                groups[(event_type, supplier)].setdefault('amount', 0)
                groups[(event_type, supplier)]['amount'] += amount or 0
            elif event_type == SD_SHIP_SCHEDULED:
                add((event_type, supplier, occurred_on), f'出荷予定 {supplier} {occurred_on}', qty, ref)
            elif event_type == SD_SHIPPED:
                add((event_type, supplier, tracking), f'仕入先出荷 {supplier}（{carrier} {tracking}）', qty, ref)
            elif event_type == HOME_RECEIVED:
                add((event_type, supplier), f'自宅着 {supplier}', qty, ref)
            elif event_type == TNK_ARRIVED:
                add((event_type, ref), f"TNK入庫 {ref}（{detail.get('boxes')}箱）")
            elif event_type == TNK_SHIPPED:
                add((event_type, ref), f"国際発送 {ref}（{detail.get('courier')} {detail.get('trackingNo')} 実重量{detail.get('actualKg')}kg）")
            elif event_type == FBA_CHECKED_IN:
                add((event_type, ref), f'FBA着荷 {ref}')
            elif event_type == FBA_RECEIVING:
                add((event_type, ref), f'FBA受領開始 {ref}')
            elif event_type == FBA_CLOSED:
                add((event_type, ref), f'FBA受領完了 {ref}')
            elif event_type == FBA_IN_STOCK and include_stock_changes:
                add((event_type, ref), f"FBA在庫化 {_short(names.get(ref))} {detail.get('qty')}個")
            elif event_type == FBA_STOCK_OUT and include_stock_changes:
                add((event_type, ref), f'在庫切れ {_short(names.get(ref))}')
            elif event_type in (BRAND_APPROVED, BRAND_REJECTED, BRAND_PENDING):
                label = {BRAND_APPROVED: '承認', BRAND_REJECTED: '却下', BRAND_PENDING: '審査中'}[event_type]
                add((event_type, ref), f'ブランド{label} {ref}')
            elif event_type == LISTING_CREATED:
                add((event_type, ref), f'出品作成 {ref}')
            elif event_type == PRICE_SUPPRESSED:
                add((event_type, ref), f"価格誤設定で出品停止 {detail.get('marketplace')} {ref}")

    result = []
    for group in groups.values():
        text = group['label']
        if group['items']:
            text += f" {len(group['items'])}品{group['qty']}個"
        if group.get('amount'):
            text += f" ¥{group['amount']:,.0f}"
        result.append(text)
    return result


def build_ledger_digest(since_iso: str | None, today: str | None = None) -> str:
    """LINEダイジェスト冒頭の「在庫・物流」欄。前回通知以降の動き・販売・要対応・在庫。"""
    of.init_ops_tables()
    since_iso = since_iso or (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    pipeline = stock_pipeline(today=today)
    names = {r['asin']: r['name'] for r in pipeline}
    moved = movements(since_iso, names)
    with sqlite3.connect(of.DB_PATH) as conn:
        sales = conn.execute(
            '''SELECT i.asin, SUM(i.quantity), SUM(i.item_price_usd) FROM sp_order_items i
               JOIN sp_orders o ON o.order_id = i.order_id
               WHERE o.purchase_date > ? AND IFNULL(o.order_status, '') != 'Canceled'
               GROUP BY i.asin ORDER BY SUM(i.quantity) DESC''', (since_iso,)
        ).fetchall()

    lines = ['【在庫・物流】', '■動き'] + [f'・{m}' for m in moved or ['なし']]

    if sales:
        units = sum(r[1] or 0 for r in sales)
        revenue = sum(r[2] or 0 for r in sales)
        top = '、'.join(f'{_short(names.get(a), 12)} {q}' for a, q, _ in sales[:3])
        lines += ['■販売', f'・{units}個 ${revenue:,.2f}（{top}）']

    found = alerts(today=today)
    if found:
        lines.append('■要対応')
        lines += [f'・{a}' for a in found]

    stock_lines = []
    for row in pipeline:
        inbound = row['planned'] + row['at_tnk'] + row['intl_transit'] + row['fc_received_inbound']
        if not (row['fba_available'] or inbound or row['at_home']):
            continue
        parts = []
        if row['fba_available']:
            parts.append(f"FBA{row['fba_available']}")
        if inbound:
            parts.append(f'納品中{inbound}')
        if row['at_home']:
            parts.append(f"自宅{row['at_home']}")
        cover = row['days_of_cover']
        mark = '▲発注目安 ' if cover is not None and cover < REORDER_COVER_DAYS else ''
        cover_text = f" 在庫{cover}日{'(参考)' if row['cover_tentative'] else ''}" if cover is not None else ''
        stock_lines.append(f"・{mark}{_short(row['name'])} {'/'.join(parts)}{cover_text}")
    if stock_lines:
        lines.append('■在庫')
        lines += stock_lines
    return '\n'.join(lines)


def format_pipeline(rows: list) -> str:
    columns = [('awaiting_supplier', '未出荷'), ('domestic_transit', '国内輸送'), ('at_home', '自宅'),
               ('planned', '納品プラン'), ('at_tnk', 'TNK'), ('intl_transit', '国際輸送'),
               ('fc_received_inbound', 'FC受領中'), ('fba_available', 'FBA在庫'), ('sold_30d', '30日販売')]
    lines = []
    for row in rows:
        parts = [f'{label}{row[key]}' for key, label in columns if row[key]]
        cover = (f" 在庫日数{row['days_of_cover']}{'(参考)' if row['cover_tentative'] else ''}"
                 f"(在庫あり{row['in_stock_days']}日)" if row['days_of_cover'] is not None else '')
        lines.append(f"{row['asin']} {row['name'] or ''}: {' / '.join(parts) or '在庫なし'}{cover}")
    return '\n'.join(lines)


COST_TYPES = {
    'placement': 'Amazon納品のプレースメント手数料',
    'freight': 'TNK国際運賃',
    'fuel': '燃油サーチャージ',
    'handling': '発送代行費',
    'customs_docs': '通関書類作成費',
    'domestic': '国内送料(自宅→TNK)',
    'other': 'その他',
}
USD_JPY = of.REPORTING_USD_JPY  # 為替(CEO 2026-12-14: ¥157)。ops_finance に1か所


def record_shipment_cost(confirmation_id: str, cost_type: str, amount: float, currency: str = 'USD', note: str = '') -> None:
    """便(Amazonの納品ID)ごとの費用の実額を登録する。同じ便・同じ種別は上書き(再登録で直せる)。"""
    if cost_type not in COST_TYPES:
        raise ValueError(f"費用の種別は {', '.join(COST_TYPES)} のどれかです: {cost_type}")
    currency = currency.upper()
    if currency not in ('USD', 'JPY'):
        raise ValueError('通貨は USD か JPY です')
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        conn.execute(
            '''INSERT INTO shipment_costs (confirmation_id, cost_type, amount, currency, note, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(confirmation_id, cost_type) DO UPDATE SET
                 amount = excluded.amount, currency = excluded.currency, note = excluded.note, recorded_at = excluded.recorded_at''',
            (confirmation_id, cost_type, float(amount), currency, note, _now()))


def shipment_costs_summary() -> list[dict]:
    """便ごとの費用の一覧。合計は米ドル換算(円は USD_JPY で割る)。"""
    of.init_ops_tables()
    with sqlite3.connect(of.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute('SELECT * FROM shipment_costs ORDER BY confirmation_id, cost_type').fetchall()
    by_shipment: dict[str, dict] = {}
    for row in rows:
        entry = by_shipment.setdefault(row['confirmation_id'], {'confirmation_id': row['confirmation_id'], 'items': [], 'total_usd': 0.0})
        usd = row['amount'] if row['currency'] == 'USD' else row['amount'] / USD_JPY
        entry['items'].append({'type': row['cost_type'], 'amount': row['amount'], 'currency': row['currency'], 'note': row['note'], 'usd': usd})
        entry['total_usd'] += usd
    return list(by_shipment.values())


def format_shipment_costs(summary: list[dict]) -> str:
    if not summary:
        return '登録された便の費用はありません'
    lines = []
    for shipment in summary:
        lines.append(f"{shipment['confirmation_id']}  合計 約${shipment['total_usd']:,.2f}(¥は{USD_JPY:.0f}円/$で換算)")
        for item in shipment['items']:
            amount = f"${item['amount']:,.2f}" if item['currency'] == 'USD' else f"¥{item['amount']:,.0f}"
            note = f"  {item['note']}" if item['note'] else ''
            lines.append(f"  {COST_TYPES[item['type']]}: {amount}{note}")
    return '\n'.join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description='在庫台帳')
    sub = parser.add_subparsers(dest='command', required=True)
    ingest = sub.add_parser('ingest', help='メールJSON配列(ファイルまたは標準入力)を取り込み、警告も出す')
    ingest.add_argument('path', nargs='?')
    sub.add_parser('since', help='次回Gmail検索の開始日(YYYY/MM/DD)')
    sub.add_parser('alerts')
    digest = sub.add_parser('digest', help='LINEダイジェストの在庫・物流欄をプレビュー')
    digest.add_argument('--since', help='ISO日時(省略時は前回のダイジェスト送信時刻)')
    brand = sub.add_parser('brand', help='メール以外で分かったブランド状況を登録')
    brand.add_argument('name')
    brand.add_argument('status', choices=['approved', 'rejected', 'pending', 'dropped'],
                       help='dropped=却下のまま見送り(要対応に出さない)')
    brand.add_argument('--note', default='')
    stock = sub.add_parser('stock')
    stock.add_argument('--json', action='store_true')
    received = sub.add_parser('received')
    received.add_argument('--tracking')
    received.add_argument('--reception', nargs='*')
    received.add_argument('--on')
    received.add_argument('--undo', action='store_true')
    sub.add_parser('payments', help='SD(Paid)の月ごとの決済額と支払い状況')
    paid = sub.add_parser('paid', help='その月のSD請求を入金済みにする')
    paid.add_argument('--month', required=True, help='ご利用月 YYYY-MM')
    paid.add_argument('--on', required=True, help='入金日 YYYY-MM-DD')
    paid.add_argument('--note', default='')
    mapping = sub.add_parser('map-sd')
    mapping.add_argument('sd_product_no')
    mapping.add_argument('asin')
    cost = sub.add_parser('ship-cost', help='便ごとの費用の実額を登録(同じ便・同じ種別は上書き)')
    cost.add_argument('confirmation_id', help='Amazonの納品ID 例: FBA19RGV6RMN')
    cost.add_argument('cost_type', choices=list(COST_TYPES))
    cost.add_argument('amount', type=float)
    cost.add_argument('--currency', default='USD', choices=['USD', 'JPY'])
    cost.add_argument('--note', default='')
    sub.add_parser('ship-costs', help='便ごとの費用の一覧と合計')
    args = parser.parse_args()

    if args.command == 'ingest':
        if args.path:
            with open(args.path, encoding='utf-8') as f:
                emails = json.load(f)
        else:
            emails = json.load(sys.stdin)
        new_events = ingest_batch(emails)
        print(f'== 新しい動き({len(new_events)}件)')
        print('\n'.join(new_events) or 'なし')
        print('== 要対応')
        print('\n'.join(alerts()) or 'なし')
    elif args.command == 'since':
        print(gmail_since())
    elif args.command == 'ship-cost':
        record_shipment_cost(args.confirmation_id, args.cost_type, args.amount, args.currency, args.note)
        print('ok')
    elif args.command == 'ship-costs':
        print(format_shipment_costs(shipment_costs_summary()))
    elif args.command == 'alerts':
        print('\n'.join(alerts()) or 'なし')
    elif args.command == 'digest':
        print(build_ledger_digest(args.since or of.get_last_digest_sent_at()))
    elif args.command == 'brand':
        record_brand_status(args.name, args.status, args.note)
        print('ok')
    elif args.command == 'stock':
        rows = stock_pipeline()
        print(json.dumps(rows, ensure_ascii=False, indent=1) if args.json else format_pipeline(rows))
    elif args.command == 'received':
        count = mark_received(tracking_no=args.tracking, reception_nos=args.reception, on=args.on, undo=args.undo)
        print(f"{count}行の自宅着を{'取り消しました' if args.undo else '登録しました'}")
    elif args.command == 'payments':
        summary = payments_summary()
        for m in summary['months']:
            paid_text = ''
            if m['paid_on']:
                paid_text = f" 入金日{m['paid_on']}" + (f"（{m['note']}）" if m['note'] else '')
            print(f"{m['month']}  決済{m['notices']}件 ¥{m['total']:>9,.0f}  {m['status']}{paid_text}")
        print(f"未払い(決済確定済み)の合計: ¥{summary['unpaid_total']:,.0f}")
        for u in summary['unsettled']:
            print(f"未決済(未出荷): {u['supplier']} {u['order_date']} 約¥{u['estimated_total_incl_tax']:,}（税込の見込み）")
    elif args.command == 'paid':
        print(f"{mark_month_paid(args.month, args.on, args.note)}件を入金済みにしました")
    elif args.command == 'map-sd':
        set_sd_product_asin(args.sd_product_no, args.asin)
        print('ok')


if __name__ == '__main__':
    main()
