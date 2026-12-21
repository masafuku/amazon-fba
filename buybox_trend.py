#!/usr/bin/env python3
"""カート価格の長い目での見方(読み取りのみ)。CEO 2026-12-22。

毎朝の price_strategy.py fetch が Keepa から取る商品データ(history=1・stats=365・offers。トークンは今までと同じ)の
カート価格の履歴(csv[18] BUY_BOX_SHIPPING = [Keepa分, 価格, 送料] の繰り返し)と、カートの持ち主の履歴
(buyBoxSellerIdHistory)から、次を出す:
  - 今のカート(送料込み)・持ち主・FBAか・送料
  - ふだんの価格 = 365日の日ごとの送料込み価格の中央値
  - 今の安値が何日続いているか(ふだんの85%未満を「安値」とする)
  - 過去の安値の回数と、続いた日数(すぐ戻ったか)
12/22 ボトル クロミの例: カート$47.32(Amazon Japan・送料無料、11/23に送料$20.51→0)、ふだん$69.58、
安値28日目、過去の安値は5回で1〜7日。→ 一時的な安値として待つ(CEO 12/22)。
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

LOW_RATIO = 0.85          # ふだんの価格のこの割合未満を「安値」とする
KEEPA_EPOCH_MIN = 21564000   # Keepa分 → Unix分


def _ts(km: int) -> datetime:
    return datetime.fromtimestamp((km + KEEPA_EPOCH_MIN) * 60, timezone.utc)


def daily_landed(csv18: list, now: datetime) -> dict:
    """日付 → その日のカートの送料込み価格(ドル、カートなしは None)。日の終わりの値で埋める。"""
    pts = [(_ts(csv18[i]), csv18[i + 1], csv18[i + 2]) for i in range(0, len(csv18) - 2, 3)]
    days: dict = {}
    for i, (d, price, ship) in enumerate(pts):
        end = pts[i + 1][0] if i + 1 < len(pts) else now
        x = d
        while x < end:
            days[x.date()] = round((price + max(ship, 0)) / 100, 2) if price > 0 else None
            x += timedelta(days=1)
    return days


def analyze(product: dict, now: datetime | None = None) -> dict | None:
    now = now or datetime.now(timezone.utc)
    csv = product.get('csv') or []
    csv18 = csv[18] if len(csv) > 18 and csv[18] else None
    if not csv18:
        return None
    days = daily_landed(csv18, now)
    since = (now - timedelta(days=365)).date()
    year = [v for d, v in days.items() if v and d >= since]
    if not year:
        return None
    usual = round(statistics.median(year), 2)
    thr = usual * LOW_RATIO
    episodes, cur = [], None
    for d in sorted(days):
        v = days[d]
        if v is not None and v < thr:
            if cur is None:
                cur = [d, d, v]
            else:
                cur[1], cur[2] = d, min(cur[2], v)
        elif cur:
            episodes.append(cur)
            cur = None
    st = product.get('stats') or {}
    price, ship = st.get('buyBoxPrice'), st.get('buyBoxShipping')
    cart = round((price + max(ship or 0, 0)) / 100, 2) if price and price > 0 else None
    low_now = bool(cur and cur[1] >= (now - timedelta(days=1)).date())
    if cur and not low_now:
        episodes.append(cur)
    past = [e for e in episodes if e[0] >= since]
    # 送料が変わった日(安値の始まりが送料の値下げかを見るため)
    pts = [(_ts(csv18[i]), csv18[i + 2]) for i in range(0, len(csv18) - 2, 3)]
    ship_change = next((d.date().isoformat() for (d, s), (_, s0) in zip(pts[1:][::-1], pts[:-1][::-1]) if s != s0), None)
    return {
        'cart': cart, 'cart_price': price / 100 if price and price > 0 else None,
        'cart_shipping': ship / 100 if ship is not None and ship >= 0 else None,
        'seller': st.get('buyBoxSellerId'), 'is_fba': st.get('buyBoxIsFBA'), 'is_amazon': st.get('buyBoxIsAmazon'),
        'usual': usual,
        'low_days': (cur[1] - cur[0]).days + 1 if low_now else 0,
        'low_since': cur[0].isoformat() if low_now else None,
        'past_lows': len(past), 'past_low_max_days': max(((b - a).days + 1 for a, b, _ in past), default=0),
        'last_shipping_change': ship_change,
        'monthly_sold': product.get('monthlySold'),
    }
