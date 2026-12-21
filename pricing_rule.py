#!/usr/bin/env python3
"""出品中の全SKUをAmazonの自動価格設定ルールに紐付ける。

SP-APIの認証情報はローカルの.envにしか無く、仕入れ原価の正本はAWSのDBにあるため、
原価は `--costs` のJSON({asin: 1個あたり原価の円(送料配分込み)})で受け取る。
既定は検証のみ(VALIDATION_PREVIEW)で何も反映しない。反映は --apply。

最低価格 = 損益分岐点(CEO 2026-11-15「最低=損益分岐点」、2026-12-12「損しない価格」)。販売手数料・FBA手数料はProduct Fees APIの実額、
原価は税込、関税は原産国別(中国製は実額ベースで33%)、国際送料はTNK請求の実額平均。
最高価格 = 現在価格の MAX_MULTIPLE 倍(最低価格の1.5倍を下回らない)。

使い方:
    pricing_rule.py --costs costs.json              # 一覧と検証(反映しない)
    pricing_rule.py --costs costs.json --apply      # 反映
    pricing_rule.py --costs costs.json --origin CN  # 中国製だけ
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time

import ops_finance as of
from sp_api import client

EXCHANGE_RATE = of.REPORTING_USD_JPY  # 為替は ops_finance に1か所(CEO 2026-12-14: ¥157)
REFERRAL_FEE_RATE = 0.15 * client.REFERRAL_FEE_JCT_FACTOR  # 15%+日本の消費税(APIが使えないときの概算)
FBA_FEE_USD = 3.5
IMPORT_DUTY_RATE = 0.125  # 日本製など(2026-07-24からの301条: 日本産はMFN込みで合計12.5%)
# 中国製: MFN+12.5%+2018年301条。第2便(ほぼ中国製で申告)の実額 関税¥14,657÷税抜原価約¥44,700≒33%
# (TNK請求書202611-2996)。商品別の実際の率が分かったものは CN_DUTY_BY_ASIN(下)。タイ・ベトナム製はMFN+12.5%だがMFNは未確認のため12.5%のまま。
IMPORT_DUTY_RATE_CN = 0.33
# 原産国はDBに項目がないので、中国製のASINをここで持つ(メモ product-country-of-origin、CEO申告 2026-11-14・12-05)。新商品は追加する
CN_ASINS = frozenset({
    "B0CNKCK41P", "B0CNKDLB27", "B0CNKDP9WP", "B0CNKCD1Z4", "B0CNKD7TNY",   # サンリオ スリム定規
    "B0CJ67JT51",                                                           # サンリオ クルトガ キティ
    "B0C1JBKCPD", "B0F6D93HL4", "B0F6D8YYPN", "B0F6D759XY", "B0F6D9HLMM",   # サンリオ ミニマスコットホルダー
    "B0DPBVGNXP", "B0DPBV36YQ",                                             # サンリオ カバー付ステンレスボトル
    "B0F4MCJ61J", "B085BRW4KH",                                             # サンリオ 前髪クリップ
    "B0GFW2CQGD",                                                           # サンリオ ポチャッコ 顔型メガネケース(SD商品ページ「生産地:中国」、2026-12-19。率は未確認なので33%の概算)
    "B0H3N7P4WF", "B0G2RBRV24", "B0G2RB53SZ",                               # ナカバヤシ パタップ
    "B0C7ZDBZDD", "B0C7Z94VS4", "B0C7ZDK2WC", "B0C7ZC94CQ", "B0C7Z9LTGX", "B0C7ZBLVKX",  # ウカンムリクリップ
})
JP_CONSUMPTION_TAX_FACTOR = 1.1  # 免税事業者は仕入れの消費税を取り戻せないので、原価(台帳は税抜)を税込にする(CEO 2026-11-15)
# 1個あたり国際物流費。TNK請求の実額の平均(2026-12-12): 第1便¥9,267/90個・第2便¥20,691/211個・第3便¥23,781/91個
# = ¥53,739÷392個 ≒ ¥137。便ごとの差が大きい(¥98〜¥261)ので、請求が来るたびに見直す。関税は IMPORT_DUTY_RATE で別に引く
INTL_SHIPPING_USD = round((9267 + 20691 + 23781) / (90 + 211 + 91) / EXCHANGE_RATE, 3)
MIN_ROI = 0.20  # 損益分岐点に原価の20%分の利益を上乗せ(価格競争に巻き込まれすぎないため。Tier合格ライン ROI20% と同じ)
MAX_MULTIPLE = 2.0


# 中国製のうち、税関の実際の率が分かった商品(CBP 7501 第2便・第3便、TNK 2026-12-14。CEO承認で採用)。
# 載っていない中国製は IMPORT_DUTY_RATE_CN(33%、未確認の概算)のまま
CN_DUTY_BY_ASIN = {
    # プラスチック製品 HS3926: MFN5.3% + 中国追加12.5% + 301条(List4A)7.5% = 25.3%
    "B0H3N7P4WF": 0.253, "B0G2RBRV24": 0.253, "B0G2RB53SZ": 0.253,          # パタップ
    "B0C7ZDBZDD": 0.253, "B0C7Z94VS4": 0.253, "B0C7ZDK2WC": 0.253,          # ウカンムリクリップ
    "B0C7ZC94CQ": 0.253, "B0C7Z9LTGX": 0.253, "B0C7ZBLVKX": 0.253,
    # 製図用具 HS9017: MFN5.3% + 中国追加12.5% + 301条25% = 42.8%
    "B0CNKCK41P": 0.428, "B0CNKDLB27": 0.428, "B0CNKDP9WP": 0.428,          # スリム定規
    "B0CNKCD1Z4": 0.428, "B0CNKD7TNY": 0.428,
}


def duty_rate(asin: str | None) -> float:
    """原産国別の関税率(原価に対する割合)。中国製は実績のある商品だけ商品ごとの率。"""
    if asin in CN_ASINS:
        return CN_DUTY_BY_ASIN.get(asin, IMPORT_DUTY_RATE_CN)
    return IMPORT_DUTY_RATE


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


def compute_bounds(unit_cost_jpy: float, current_price_usd: float, fee_fn=None, min_roi: float | None = None,
                   import_duty_rate: float | None = None, intl_shipping_usd: float | None = None) -> tuple[float, float]:
    """fee_fn(price) -> {referral, fba, other}。省略時は概算(販売手数料15%・FBA $3.5)。
    手数料は価格に連動する(販売手数料率・FBAの価格帯)ので、価格を動かしながら収束させ、
    最後にその価格で利益が0以上であることを確かめる。min_roi省略時はMIN_ROI。"""
    fee_fn = fee_fn or _estimated_fees
    cost_usd = unit_cost_jpy * JP_CONSUMPTION_TAX_FACTOR / EXCHANGE_RATE
    roi = MIN_ROI if min_roi is None else min_roi
    duty = IMPORT_DUTY_RATE if import_duty_rate is None else import_duty_rate
    # 関税は税抜の仕入れ値(申告額)にかかる。利益で引く原価は税込
    intl = INTL_SHIPPING_USD if intl_shipping_usd is None else intl_shipping_usd
    other_costs = intl + unit_cost_jpy / EXCHANGE_RATE * duty + cost_usd * (1 + roi)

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


def current_min_max(sku: str) -> tuple[float | None, float | None]:
    """出品に今入っている(最低価格, 最高価格)。無ければNone。"""
    attrs = client._request(
        f"/listings/2021-08-01/items/{client.settings.seller_id}/{sku}",
        {"marketplaceIds": client.settings.marketplace_id, "includedData": "attributes"},
    ).get("attributes") or {}
    def value(key: str) -> float | None:
        try:
            return float(attrs["purchasable_offer"][0][key][0]["schedule"][0]["value_with_tax"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    return value("minimum_seller_allowed_price"), value("maximum_seller_allowed_price")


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
    parser.add_argument("--shipping", help="{asin: 1個あたり国際送料(USD)}のJSON(AWSの unit_shipping.py --json。便の実額を重さで按分)。"
                                               "無い商品・省略時は一律の INTL_SHIPPING_USD")
    parser.add_argument("--rule-id", help="省略時は利用可能なルールが1つならそれを使う")
    parser.add_argument("--apply", action="store_true", help="実際に反映する(省略時は検証のみ)")
    parser.add_argument("--skip-sku", action="append", default=[], help="対象外にするSKU(最低価格を手で固定中のもの)。複数回指定可")
    parser.add_argument("--origin", choices=["CN", "other"], help="CN=中国製だけ、other=中国製以外だけ(省略時は全部)")
    parser.add_argument("--sku", action="append", default=[], help="このSKUだけを対象にする。複数回指定可")
    parser.add_argument("--keep-max", action="store_true", help="最高価格は今の値のまま(最低価格を下回るときだけ最低価格にする)")
    parser.add_argument("--raise-only", action="store_true", help="今の最低価格が損益分岐点より低いSKUだけ直す(手で上げた最低価格は下げない)")
    args = parser.parse_args()

    with open(args.costs, encoding="utf-8") as f:
        costs = json.load(f)
    shipping = {}
    if args.shipping:
        with open(args.shipping, encoding="utf-8") as f:
            shipping = json.load(f)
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
        if args.sku and l["sku"] not in args.sku:
            continue
        if args.origin and (l["asin"] in CN_ASINS) != (args.origin == "CN"):
            continue
        if cost is None or l["price"] is None:
            print(f"SKIP {label}: {'原価なし' if cost is None else '現在価格なし'}")
            continue
        asin = l["asin"]
        try:
            duty = duty_rate(asin)
            if asin not in floors:
                fee_fn = make_fee_fn(asin)
                break_even, _ = compute_bounds(cost, l["price"], fee_fn, min_roi=0.0, import_duty_rate=duty,
                                               intl_shipping_usd=shipping.get(asin))
                time.sleep(2.2)
                buy_box = client.get_buy_box_price(asin)
                floors[asin] = (break_even, buy_box)
            break_even, buy_box = floors[asin]
            # 最低価格 = 損益分岐点(CEO 2026-11-15)。旧「BBと損益分岐点の真ん中」(market_floor)は使わない
            minimum = break_even
            maximum = round(max(l["price"] * MAX_MULTIPLE, minimum * 1.5), 2)
            if args.keep_max or args.raise_only:
                existing_min, existing = current_min_max(l["sku"])
                if args.raise_only and existing_min is not None and existing_min >= minimum:
                    print(f"KEEP {label}: 今の最低${existing_min:.2f} ≥ 損益分岐${minimum:.2f}")
                    continue
                if args.keep_max and existing is not None:
                    maximum = max(existing, minimum)
            ship = shipping.get(asin, INTL_SHIPPING_USD)
            fee_note = (f"BB${buy_box:.2f}" if buy_box else "BBなし") + f" 関税{duty:.1%} 送料${ship:.2f}"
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
