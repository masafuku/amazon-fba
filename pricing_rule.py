#!/usr/bin/env python3
"""出品中の全SKUをAmazonの自動価格設定ルールに紐付ける。

SP-APIの認証情報はローカルの.envにしか無く、仕入れ原価の正本はAWSのDBにあるため、
原価は `--costs` のJSON({asin: 1個あたり原価の円(送料配分込み)})で受け取る。
既定は検証のみ(VALIDATION_PREVIEW)で何も反映しない。反映は --apply。

最低価格 = 損益分岐点 + 原価のMIN_ROI分の利益(販売手数料・FBA手数料はProduct Fees APIの実額、関税・国際送料の余裕を含む)。MIN_ROI=0なら損益分岐点ちょうど。
最高価格 = 現在価格の MAX_MULTIPLE 倍。

使い方:
    pricing_rule.py --costs costs.json              # 一覧と検証(反映しない)
    pricing_rule.py --costs costs.json --apply      # 反映
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time

from sp_api import client

EXCHANGE_RATE = 150.0
REFERRAL_FEE_RATE = 0.15
FBA_FEE_USD = 3.5
IMPORT_DUTY_RATE = 0.125
JP_CONSUMPTION_TAX_FACTOR = 1.1  # 免税事業者は仕入れの消費税を取り戻せないので、原価(台帳は税抜)を税込にする(CEO 2026-11-15)
INTL_SHIPPING_USD = round(10017 / 90 / EXCHANGE_RATE, 3)  # 1個あたり物流費。第一便の実額 (TNK請求書202610-2996 ¥9,267+国内送料約750)÷90個。関税は後日請求の可能性あり
MIN_ROI = 0.20  # 損益分岐点に原価の20%分の利益を上乗せ(価格競争に巻き込まれすぎないため。Tier合格ライン ROI20% と同じ)
MAX_MULTIPLE = 2.0


def _estimated_fees(price: float) -> dict:
    return {"referral": price * REFERRAL_FEE_RATE, "fba": FBA_FEE_USD, "other": 0.0}


def market_floor(roi_floor: float, break_even: float, buy_box: float | None) -> float:
    """最低価格 = バイボックス価格と損益分岐点の真ん中(セント単位で切り上げ)。
    ただし真ん中が「損益分岐点+原価のMIN_ROI分の利益」の下限を下回る場合は、その下限を使う。
    バイボックスが取れない商品も同じ下限。"""
    if buy_box is None:
        return roi_floor
    midpoint = math.ceil((buy_box + break_even) / 2 * 100 - 1e-9) / 100
    return max(midpoint, roi_floor)


def compute_bounds(unit_cost_jpy: float, current_price_usd: float, fee_fn=None, min_roi: float | None = None) -> tuple[float, float]:
    """fee_fn(price) -> {referral, fba, other}。省略時は概算(販売手数料15%・FBA $3.5)。
    手数料は価格に連動する(販売手数料率・FBAの価格帯)ので、価格を動かしながら収束させ、
    最後にその価格で利益が0以上であることを確かめる。min_roi省略時はMIN_ROI。"""
    fee_fn = fee_fn or _estimated_fees
    cost_usd = unit_cost_jpy * JP_CONSUMPTION_TAX_FACTOR / EXCHANGE_RATE
    roi = MIN_ROI if min_roi is None else min_roi
    other_costs = INTL_SHIPPING_USD + cost_usd * IMPORT_DUTY_RATE + cost_usd * (1 + roi)

    def profit(price: float) -> float:
        fees = fee_fn(price)
        return price - fees["referral"] - fees["fba"] - fees.get("other", 0.0) - other_costs

    price = current_price_usd
    for _ in range(6):
        fees = fee_fn(price)
        rate = fees["referral"] / price
        nxt = math.ceil((fees["fba"] + fees.get("other", 0.0) + other_costs) / (1 - rate) * 100) / 100
        if abs(nxt - price) < 0.005:
            break
        price = nxt
    minimum = price
    while profit(minimum) < 0:
        minimum = round(minimum + 0.01, 2)
    maximum = round(max(current_price_usd * MAX_MULTIPLE, minimum * 1.5), 2)
    return minimum, maximum


def make_fee_fn(asin: str):
    """実額の手数料を取る関数(API上限が毎秒1回なので間隔を空け、同じ価格はキャッシュ)。"""
    cache: dict = {}

    def fee_fn(price: float) -> dict:
        key = round(price, 2)
        if key not in cache:
            time.sleep(1.1)
            cache[key] = client.get_fees_estimate(asin, key)
        return cache[key]

    return fee_fn


def list_listings() -> list:
    rows, token = [], None
    while True:
        page = client.search_listings_items(next_token=token)
        for item in page.get("items", []):
            summary = (item.get("summaries") or [{}])[0]
            offers = item.get("offers") or []
            price = None
            for offer in offers:
                amount = (offer.get("price") or {}).get("amount")
                if amount is not None:
                    price = float(amount)
            if price is None:
                # FBAで在庫がまだ無い出品は一覧にofferが出ないので、出品データの価格(our_price)を読む
                attrs = client._request(
                    f"/listings/2021-08-01/items/{client.settings.seller_id}/{item['sku']}",
                    {"marketplaceIds": client.settings.marketplace_id, "includedData": "attributes"},
                ).get("attributes") or {}
                try:
                    price = float(attrs["purchasable_offer"][0]["our_price"][0]["schedule"][0]["value_with_tax"])
                except (KeyError, IndexError, TypeError, ValueError):
                    price = None
            rows.append({
                "sku": item["sku"],
                "asin": summary.get("asin"),
                "productType": summary.get("productType"),
                "status": summary.get("status"),
                "price": price,
            })
        token = (page.get("pagination") or {}).get("nextToken")
        if not token:
            return rows


# サンスター文具の知的財産の申し立て(2026-11-17・11-19)で出品を止めた7SKU。価格を付けると出品が復活するので、
# 自動価格設定の対象から外す(CEO 2026-11-20「異議申し立てはしない。出品は停止のまま」)。再開するときはここから外す。
# ナイトフォレスト(RJ-HH0F-RQC0)は12/7に再出品→12/9に出品削除したので停止のまま。ピーチベージュ(UE-OV76-X4YC)は2026-12-12にCEO指示で再出品したので外した。
STOPPED_SKUS = frozenset({
    "KADOMARU-PRO-1", "8F-QTEQ-C12Z", "KP-ZVF5-Z7K0", "UKANMURI-718736", "UKANMURI-718767",
    "RJ-HH0F-RQC0",
})


def main() -> None:
    parser = argparse.ArgumentParser(description="全SKUを自動価格設定ルールに紐付ける")
    parser.add_argument("--costs", required=True, help="{asin: 1個あたり原価(円)}のJSON")
    parser.add_argument("--rule-id", help="省略時は利用可能なルールが1つならそれを使う")
    parser.add_argument("--apply", action="store_true", help="実際に反映する(省略時は検証のみ)")
    parser.add_argument("--skip-sku", action="append", default=[], help="対象外にするSKU(最低価格を手で固定中のもの)。複数回指定可")
    args = parser.parse_args()

    with open(args.costs, encoding="utf-8") as f:
        costs = json.load(f)
    rule_id = args.rule_id
    listings = list_listings()
    if not rule_id:
        available = client.get_pricing_rule_ids(next(l["productType"] for l in listings if l["productType"]))
        if len(available) != 1:
            sys.exit(f"ルールを1つに決められません: {available}。--rule-id を指定してください。")
        rule_id = available[0]
    print(f"ルール: {rule_id} / {'反映' if args.apply else '検証のみ'}\n")

    floors: dict = {}
    for l in sorted(listings, key=lambda x: x["sku"]):
        label = f"{l['sku']} {l['asin']}"
        cost = costs.get(l["asin"])
        if l["sku"] in STOPPED_SKUS:
            print(f"SKIP {label}: 出品停止中(サンスターの申し立て)")
            continue
        if l["sku"] in args.skip_sku:
            print(f"SKIP {label}: 最低価格を固定中")
            continue
        if cost is None or l["price"] is None:
            print(f"SKIP {label}: {'原価なし' if cost is None else '現在価格なし'}")
            continue
        asin = l["asin"]
        try:
            if asin not in floors:
                fee_fn = make_fee_fn(asin)
                break_even, _ = compute_bounds(cost, l["price"], fee_fn, min_roi=0.0)
                roi_floor, _ = compute_bounds(cost, l["price"], fee_fn)
                time.sleep(2.2)
                buy_box = client.get_buy_box_price(asin)
                floors[asin] = (market_floor(roi_floor, break_even, buy_box), break_even, buy_box)
            floor, break_even, buy_box = floors[asin]
            _, maximum = compute_bounds(cost, l["price"], make_fee_fn(asin))
            minimum = floor
            maximum = round(max(maximum, minimum * 1.5), 2)
            fee_note = f"BB${buy_box:.2f} 損益分岐${break_even:.2f}" if buy_box else f"BBなし 損益分岐${break_even:.2f}"
        except client.SpApiError as exc:
            sys.exit(f"{label}: 価格・手数料の取得に失敗したため中止します: {str(exc)[:120]}")
        if minimum > l["price"]:
            note = f"（現在価格${l['price']:.2f}が最低価格を下回る → 現在価格も${minimum:.2f}に引き上げ）"
            current = minimum
        else:
            note, current = "", l["price"]
        try:
            result = client.enroll_pricing_rule(
                l["sku"], l["productType"], rule_id, current, minimum, maximum, validate_only=not args.apply)
            issues = [i.get("message") for i in result.get("issues", []) if i.get("severity") == "ERROR"]
            status = result.get("status")
        except client.SpApiError as exc:
            issues, status = [str(exc)[:200]], "ERROR"
        print(f"{status} {label}: 原価¥{cost:.0f} 現在${l['price']:.2f} → 最低${minimum:.2f} 最高${maximum:.2f} [{fee_note}] {note}{' ' + '; '.join(issues) if issues else ''}")


if __name__ == "__main__":
    main()
