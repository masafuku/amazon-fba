"""「資金繰り」ページ用の表を作る(読み取りのみ。DB・出品・価格は変えない)。

出力(OUT_DIR):
  cashflow.csv        日ごとの支出・収入・累計(円)。グラフ用
  cashflow_items.csv  取引一覧(入金の内訳・商品別、SDの注文の中身つき)
  fs_data_cashflow_1.json / fs_data_cashflow_items_1.json  Safari用の埋め込み(dashboard_snapshot.write_embedsと同じ形)

方針(CEO 2026-12-01):
  支出 = SD: 発注日(税込) / TNK送料: 国際発送日(第1便は請求書の実額、請求前は見積り。関税は実額が請求された日に入れる=今は無し) /
         国内送料(自宅→TNK) / Amazon月額プラン(カード・仮定) / Keepa月額(€29、毎月2日)
  収入 = Amazon決済(Finances API)のうち入金済み。入金日はWiseの着金日(Amazon振込日の2日後。実績は下のWISE_ARRIVAL)
  円で統一し、最新のドル円・ユーロ円レートで全期間を換算する。
"""
from __future__ import annotations

import collections
import csv
import json
import sqlite3
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import dashboard_snapshot as ds
from sp_api import client as sp

DB = '/home/ubuntu/work/amazon-fba/keepa-csv-dashboard/keepa_imports.sqlite3'
OUT_DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('/home/ubuntu/dashboard_out')
FX_CACHE = Path('/home/ubuntu/.cache/dashboard_fx.json')
INTL_USD_JPY = 150.0      # 既存ダッシュボードの国際送料の見積もりが使うレート(円→ドル→円で元の円に戻すだけ)

# --- 手入力の前提(分かったら直す) ---
WISE_ARRIVAL = {'2026-11-09': '2026-11-12', '2026-11-23': '2026-11-25'}   # Amazon振込日 -> Wiseの着金日(CEOのスクショ)。無ければ+2日
WISE_LAG_DAYS = 2
AMAZON_SUBSCRIPTION_CARD = [('2026-08-17', 87.98, '2か月分(決済の8/17〜10/26期間)。カード明細は未確認の仮定(CEO 2026-12-01)')]
KEEPA_EUR = 29.0
KEEPA_FIRST = date(2026, 8, 2)
DOMESTIC = [   # (便, 日付, 円, 状態, メモ)  自宅→TNK
    ('第1便', '2026-10-02', 750.0, '仮', 'CEOの記憶。TNK着の日で仮置き'),
    ('第2便', '2026-10-20', 1890.0, '確定', 'ゆうパック120サイズ・持込(追跡1821-7493-6112)'),
    ('第3便', '2026-11-05', 1890.0, '仮', '第2便と同額で仮置き(CEO 2026-12-01)。TNK着の日'),
]
# SDの決済(sd_settlements.id) -> (取引先, 発注日)。金額が合わないものはここで決める。
SETTLEMENT_MAP = {1: ('丸進', '2026-08-26'), 2: ('コモライフ', '2026-08-22'), 3: ('Zoomy BUNGU', '2026-09-08'),
                  4: ('ハリマ共和物産', '2026-09-30'), 5: ('中三エス・ティ', '2026-09-22'), 6: ('丸進', '2026-10-06'),
                  7: ('Zoomy BUNGU', '2026-10-06'), 8: ('中三エス・ティ', '2026-10-20')}
TODAY = date.today()


def fetch_rates() -> dict:
    out = {}
    for base in ('USD', 'EUR'):
        for url in (f'https://api.frankfurter.dev/v1/latest?base={base}&symbols=JPY', f'https://api.frankfurter.app/latest?from={base}&to=JPY'):
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    j = json.load(r)
                out[base] = (float(j['rates']['JPY']), j.get('date'))
                break
            except Exception as exc:   # noqa: BLE001
                print('為替の取得に失敗', url, exc, file=sys.stderr)
    cache = {}
    if FX_CACHE.exists():
        cache = json.loads(FX_CACHE.read_text())
    for base in ('USD', 'EUR'):
        if base in out:
            cache[base] = {'rate': out[base][0], 'date': out[base][1]}
    if any(b not in cache for b in ('USD', 'EUR')):
        raise SystemExit('為替が取れず、前回の値も無い')
    FX_CACHE.parent.mkdir(parents=True, exist_ok=True)
    FX_CACHE.write_text(json.dumps(cache))
    return cache


def amt(x) -> float:
    return float((x or {}).get('CurrencyAmount', 0) or 0)


def d_(s) -> date:
    return date.fromisoformat(s)


def main() -> None:
    fx = fetch_rates()
    USD = fx['USD']['rate']
    EUR = fx['EUR']['rate']
    conn = sqlite3.connect(DB)
    items = []        # 取引一覧の行
    spend_day = collections.defaultdict(lambda: collections.defaultdict(float))
    paid_sd_day = collections.defaultdict(float)
    uid = [0]

    def nid():
        uid[0] += 1
        return f'r{uid[0]}'

    def add(date_, kind, group, label, jpy, status='確定', note='', usd=None, level=0, parent='', additive=1, extra=None):
        r = dict(id=nid(), parent=parent, level=level, date=date_, kind=kind, group=group, label=label, jpy=round(jpy), usd=('' if usd is None else round(usd, 2)),
                 status=status, note=note, additive=additive, cum_net='')
        items.append(r)
        return r['id']

    # ---------- SD(発注日・税込) ----------
    sett = {sid: (src, so, amt_, paid) for sid, src, so, amt_, paid in conn.execute('select id, source_id, settled_on, amount_jpy, paid_on from sd_settlements')}
    rows = conn.execute('''select supplier_name, order_date, sd_reception_no, product_name, variant, quantity, amount_jpy, asin, supplier_shipped_at
                           from jp_purchase_records order by order_date, supplier_name, sd_reception_no''').fetchall()
    # 同じ注文でも仕入先の出荷が別なら別の決済になる(例: 中三 9/22注文の4件は10/6出荷、はさみ10点は11/30出荷)。出荷日で分ける
    groups = collections.OrderedDict()
    for sup, od, rec, pn, var, q, a, asin, shipped in rows:
        groups.setdefault((sup, od, shipped or ''), []).append((rec, ds.short_name(pn, var), q, a or 0.0))
    settled = {}   # (supplier, order_date, shipped) -> (決済額, 支払日, 決済id)  決済は、金額が一番近い出荷グループに当てる
    for sid, (sup, od) in SETTLEMENT_MAP.items():
        if sid not in sett:
            continue
        cand = [k for k in groups if k[0] == sup and k[1] == od and k not in settled]
        if not cand:
            continue
        k = min(cand, key=lambda k: abs(round(sum(l[3] for l in groups[k]) * 1.1) - sett[sid][2]))
        settled[k] = (sett[sid][2], sett[sid][3], sid)
    unmatched_settlements = [sid for sid in sett if sid not in SETTLEMENT_MAP]
    for (sup, od, shipped), lines in groups.items():
        gross = round(sum(l[3] for l in lines) * 1.1)
        st, note, paid_on = '未払い', '', None
        total = gross
        if (sup, od, shipped) in settled:
            pay, paid_on, sid = settled[(sup, od, shipped)]
            total = pay
            st = '支払済' if paid_on else '未払い'
            if abs(pay - gross) > 5:
                note = f'決済額。記録は¥{gross:,}(差¥{gross - pay:,.0f}は値引き等と思われる)'
            if paid_on:
                paid_sd_day[paid_on] += pay
        pid = add(od, 'spend', 'SD仕入れ', f'{sup}（{d_(od).month}/{d_(od).day}注文・{len(lines)}件）', total, st,
                  note or (f'支払日 {paid_on}' if paid_on else ('未払い' + ('(出荷済み・翌月請求)' if shipped else '(仕入先が未出荷)'))))
        spend_day[od]['sd'] += total
        for rec, name, q, a in lines:
            add(od, 'spend', 'SD仕入れ', f'{name} ×{q}', a * 1.1, '', '', level=1, parent=pid)
    for sid in unmatched_settlements:   # 取引先を特定できない決済(新しく増えたもの)は、そのまま支払日に出す
        src, so, a, paid = sett[sid]
        if paid and a:
            add(paid, 'spend', 'SD仕入れ', f'SD決済（取引先未特定・{so}）', a, '支払済', f'sd_settlements id={sid}。SETTLEMENT_MAPに足す')
            spend_day[paid]['sd'] += a
            paid_sd_day[paid] += a

    # ---------- TNK国際送料(発送日) ----------
    shp = list(csv.DictReader(open(OUT_DIR / 'shipments.csv', encoding='utf-8')))
    tnk_actual = {'第1便': ('請求書202610-2996(¥9,267)の実額。請求期限11/20・CEOが11/23に支払い済みと連絡', 9267.0)}
    for s in shp:
        if not s['d_intl']:
            continue
        mm, dd = (int(x) for x in s['d_intl'].split('/'))
        dt = date(2026, mm, dd).isoformat()
        if s['ship'] in tnk_actual:
            note, jpy = tnk_actual[s['ship']]
            st = '確定'
        else:
            jpy = float(s['intl_only']) * INTL_USD_JPY
            note, st = '見積り(請求前)。請求書が届いたら実額に直す。関税は実額の請求後に別行で入れる', '見積り'
        add(dt, 'spend', 'TNK国際送料', f"TNK国際送料 {s['ship']}（{s['units']}個）", jpy, st, note)
        spend_day[dt]['tnk'] += jpy

    # ---------- 国内送料(自宅→TNK) ----------
    for ship, dt, jpy, st, note in DOMESTIC:
        add(dt, 'spend', '国内送料', f'国内送料 {ship}（自宅→TNK）', jpy, st, note)
        spend_day[dt]['dom'] += jpy

    # ---------- 月額(Amazonカード仮定・Keepa) ----------
    for dt, usd, note in AMAZON_SUBSCRIPTION_CARD:
        add(dt, 'spend', '月額', 'Amazon月額プラン料（カード・仮定）', usd * USD, '仮', note, usd=usd)
        spend_day[dt]['sub'] += usd * USD
    k = KEEPA_FIRST
    while k <= TODAY:
        add(k.isoformat(), 'spend', '月額', 'Keepa月額（€29）', KEEPA_EUR * EUR, '確定', f'領収書は毎月2日。円は最新レート(¥{EUR:.2f}/€)換算でカード明細と少し違う')
        spend_day[k.isoformat()]['sub'] += KEEPA_EUR * EUR
        k = date(k.year + (k.month == 12), k.month % 12 + 1, 2)

    # ---------- Amazon決済(収入) ----------
    sku_name = {}
    for sku, asin in conn.execute('select distinct sku, asin from sp_order_items where sku is not null'):
        r = conn.execute('select product_name, variant from jp_purchase_records where asin=? order by order_date desc limit 1', (asin,)).fetchone()
        sku_name[sku] = ds.short_name(*r) if r else sku
    start = (datetime.now(timezone.utc) - timedelta(days=220)).strftime('%Y-%m-%dT%H:%M:%SZ')
    gs = sp._request('/finances/v0/financialEventGroups', params={'FinancialEventGroupStartedAfter': start, 'MaxResultsPerPage': 100})['payload']['FinancialEventGroupList']
    gs = sorted([g for g in gs if g['OriginalTotal']['CurrencyCode'] == 'USD'], key=lambda g: g['FinancialEventGroupStart'])
    income_day = collections.defaultdict(float)
    posted_day = collections.defaultdict(float)
    pending_usd = 0.0

    def fee_bucket(t):
        if t == 'Commission':
            return '販売手数料'
        if t.startswith('FBA') and t != 'FBAInboundConvenienceFee':
            return 'FBA出荷手数料'
        return 'その他の手数料'

    for g in gs:
        gid = g['FinancialEventGroupId']
        g0, g1 = g['FinancialEventGroupStart'][:10], (g.get('FinancialEventGroupEnd') or '')[:10]
        cats = collections.defaultdict(float)
        prods = collections.defaultdict(lambda: collections.defaultdict(float))
        tok = None
        while True:
            p = {'MaxResultsPerPage': 100}
            if tok:
                p['NextToken'] = tok
            time.sleep(1.2)
            r = sp._request(f'/finances/v0/financialEventGroups/{gid}/financialEvents', params=p)['payload']
            fe = r['FinancialEvents']

            def pdate(ev):
                return (ev.get('PostedDate') or g['FinancialEventGroupStart'])[:10]
            for ev in fe.get('ShipmentEventList') or []:
                d0 = pdate(ev)
                for it in ev.get('ShipmentItemList') or []:
                    nm = sku_name.get(it.get('SellerSKU'), it.get('SellerSKU') or '不明')
                    q = it.get('QuantityShipped') or 0
                    prods[nm]['qty'] += q
                    for ch in it.get('ItemChargeList') or []:
                        t = ch['ChargeType']
                        if t == 'Principal':
                            cats['商品代'] += amt(ch['ChargeAmount']); prods[nm]['sales'] += amt(ch['ChargeAmount']); posted_day[d0] += amt(ch['ChargeAmount'])
                        elif t == 'ShippingCharge':
                            cats['送料(購入者負担)'] += amt(ch['ChargeAmount']); prods[nm]['sales'] += amt(ch['ChargeAmount']); posted_day[d0] += amt(ch['ChargeAmount'])
                    for f in it.get('ItemFeeList') or []:
                        b = fee_bucket(f['FeeType'])
                        cats[b] += amt(f['FeeAmount']); prods[nm]['fee'] += amt(f['FeeAmount']); posted_day[d0] += amt(f['FeeAmount'])
                    for pr in it.get('PromotionList') or []:
                        cats['プロモーション'] += amt(pr.get('PromotionAmount')); prods[nm]['promo'] += amt(pr.get('PromotionAmount')); posted_day[d0] += amt(pr.get('PromotionAmount'))
            for ev in fe.get('RefundEventList') or []:
                d0 = pdate(ev)
                for it in ev.get('ShipmentItemAdjustmentList') or []:
                    nm = sku_name.get(it.get('SellerSKU'), it.get('SellerSKU') or '不明')
                    for ch in it.get('ItemChargeAdjustmentList') or []:
                        if ch['ChargeType'] in ('Principal', 'ShippingCharge'):
                            cats['返金(差引)'] += amt(ch['ChargeAmount']); prods[nm]['refund'] += amt(ch['ChargeAmount']); posted_day[d0] += amt(ch['ChargeAmount'])
                    for f in it.get('ItemFeeAdjustmentList') or []:
                        cats['返金(差引)'] += amt(f['FeeAmount']); prods[nm]['refund'] += amt(f['FeeAmount']); posted_day[d0] += amt(f['FeeAmount'])
            for ev in fe.get('ServiceFeeEventList') or []:
                d0 = pdate(ev)
                for f in ev.get('FeeList') or []:
                    t = f.get('FeeType', '')
                    b = {'Subscription': '月額プラン料', 'FBAStorageFee': '保管料', 'FBAInboundConvenienceFee': '入庫の手数料'}.get(t, 'その他の費用')
                    cats[b] += amt(f['FeeAmount']); posted_day[d0] += amt(f['FeeAmount'])
            tok = r.get('NextToken')
            if not tok:
                break
        total = amt(g['OriginalTotal'])
        if g['ProcessingStatus'] == 'Open':
            pending_usd += total
            continue
        if g.get('FundTransferStatus') != 'Succeeded':
            continue   # 入金なし(債務の繰越など)。月額はAmazonカード仮定の行で扱う
        xfer = (g.get('FundTransferDate') or g1)[:10]
        arrive = WISE_ARRIVAL.get(xfer) or (d_(xfer) + timedelta(days=WISE_LAG_DAYS)).isoformat()
        if d_(arrive) > TODAY:
            pending_usd += total
            continue
        income_day[arrive] += total * USD
        diff = total - sum(cats.values())
        pid = add(arrive, 'income', 'Amazon入金', f'Amazon入金（決済 {d_(g0).month}/{d_(g0).day}〜{d_(g1).month}/{d_(g1).day}）', total * USD, '確定',
                  f'Amazon振込 {xfer} → Wise着金 {arrive}。${total:,.2f}を最新レートで円換算', usd=total)
        order = ['商品代', '送料(購入者負担)', '販売手数料', 'FBA出荷手数料', '返金(差引)', 'プロモーション', '月額プラン料', '保管料', '入庫の手数料', 'その他の手数料', 'その他の費用']
        for c in order:
            if abs(cats.get(c, 0)) > 0.004:
                add(arrive, 'income', 'Amazon入金', c, cats[c] * USD, '', '', usd=cats[c], level=1, parent=pid)
        if abs(diff) > 0.004:
            add(arrive, 'income', 'Amazon入金', '差(突き合わせ)', diff * USD, '', '消費税を除いた集計と決済合計のずれ。原因は未確認', usd=diff, level=1, parent=pid)
        hid = add(arrive, 'income', 'Amazon入金', '商品別の内訳（上と同じ金額を売れた商品で分けたもの）', 0, '', '商品に紐付かない費用は含まない。合計には足さない', level=1, parent=pid, additive=0)
        for nm, v in sorted(prods.items(), key=lambda kv: -(kv[1]['sales'] + kv[1]['refund'])):
            net = v['sales'] + v['fee'] + v['promo'] + v['refund']
            if abs(v['sales']) < 0.004 and abs(v['refund']) < 0.004:
                continue
            add(arrive, 'income', 'Amazon入金', f"{nm}（売れた{int(v['qty'])}個）", net * USD, '',
                f"売上${v['sales']:,.2f} 手数料${v['fee']:,.2f} 返金${v['refund']:,.2f} プロモ${v['promo']:,.2f}", usd=net, level=2, parent=hid, additive=0)
    if pending_usd:
        add(TODAY.isoformat(), 'income', 'Amazon入金', '入金待ち（進行中の決済・累計に入れない）', pending_usd * USD, '入金待ち', f'${pending_usd:,.2f}。次の入金は決済が締まった数日後', usd=pending_usd, additive=0)

    # ---------- 日別 ----------
    top = [r for r in items if r['level'] == 0]
    first = min(d_(r['date']) for r in top)
    days = []
    cur, cs, ci, cp, csd, csdpaid = first, 0.0, 0.0, 0.0, 0.0, 0.0
    while cur <= TODAY:
        ds_ = cur.isoformat()
        sp_ = spend_day[ds_]
        sd, tnk, dom, sub = sp_['sd'], sp_['tnk'], sp_['dom'], sp_['sub']
        sday = sd + tnk + dom + sub
        inc = income_day.get(ds_, 0.0)
        post = posted_day.get(ds_, 0.0) * USD
        cs += sday; ci += inc; cp += post; csdpaid += paid_sd_day.get(ds_, 0.0)
        days.append(dict(date=ds_, spend_sd=round(sd), spend_tnk=round(tnk), spend_dom=round(dom), spend_sub=round(sub), spend_day=round(sday),
                         income_day=round(inc), income_posted_day=round(post), cum_spend=round(cs), cum_income=round(ci), cum_net=round(ci - cs),
                         cum_posted=round(cp), cum_sd_paid=round(csdpaid), usdjpy=USD, eurjpy=EUR, fx_date=fx['USD']['date'], pending_jpy=round(pending_usd * USD)))
        cur += timedelta(days=1)
    byday = {r['date']: r for r in days}
    # 取引一覧の累計の差(その行の日付の終わり時点)
    for r in items:
        if r['level'] == 0 and r['additive']:
            r['cum_net'] = byday[r['date']]['cum_net']
    items.sort(key=lambda r: (r['date'], 0 if r['kind'] == 'income' else 1, int(r['id'][1:])), reverse=False)
    # 親の直後に子が来る順(日付昇順でも同じ親の子は連続させる)
    byparent = collections.defaultdict(list)
    for r in items:
        if r['parent']:
            byparent[r['parent']].append(r)
    ordered = []

    def walk(r):
        ordered.append(r)
        for c in byparent.get(r['id'], []):
            walk(c)
    for r in items:
        if not r['parent']:
            walk(r)
    for i, r in enumerate(ordered):
        r['order'] = i

    def write_csv(name, rows_, cols):
        p = OUT_DIR / f'{name}.csv'
        with open(p, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for r in rows_:
                w.writerow(r)
        return p
    write_csv('cashflow', days, list(days[0].keys()))
    write_csv('cashflow_items', ordered, ['order', 'id', 'parent', 'level', 'date', 'kind', 'group', 'label', 'jpy', 'usd', 'status', 'additive', 'cum_net', 'note'])
    # 月次レポート用のお金の出入り(月ごと)。同じ取引一覧から作る(CEO 2026-12-06)。月は month_summary.csv(dashboard_snapshot.py が作る)に合わせる
    msum = OUT_DIR / 'month_summary.csv'
    if msum.exists():
        import dashboard_monthly
        months = [r['month'] for r in csv.DictReader(open(msum, encoding='utf-8'))]
        write_csv('month_money', dashboard_monthly.build_money(ordered, months, USD), list(dashboard_monthly.MONEY_COLS))
    # Safari用の埋め込み(dashboard_snapshot.write_embedsと同じ形式)
    for name in ('cashflow', 'cashflow_items'):
        text = (OUT_DIR / f'{name}.csv').read_text(encoding='utf-8')
        parts = [text[i:i + 180000] for i in range(0, len(text), 180000)] or ['']
        if len(parts) > 1 and name == 'cashflow':
            raise SystemExit('cashflow.csv が1ファイルに収まらない')
        for i, part in enumerate(parts, 1):
            js = ('window.FS_CSV = window.FS_CSV || {};\n'
                  f'window.FS_CSV[{json.dumps(name)}] = (window.FS_CSV[{json.dumps(name)}] || []).concat([{json.dumps(part, ensure_ascii=False)}]);\n')
            (OUT_DIR / f'fs_data_{name}_{i}.json').write_text(json.dumps({'text': js}, ensure_ascii=False), encoding='utf-8')
        print(name, '埋め込み', len(parts), '個')
    last = days[-1]
    print(json.dumps({'days': len(days), 'items': len(ordered), 'usdjpy': USD, 'eurjpy': EUR, 'cum_spend': last['cum_spend'], 'cum_income': last['cum_income'],
                      'cum_net': last['cum_net'], 'pending_jpy': last['pending_jpy'], 'unmatched_settlements': unmatched_settlements}, ensure_ascii=False))


if __name__ == '__main__':
    main()
