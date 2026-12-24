#!/usr/bin/env python3
"""sp_api_sync.py — 1サイクル実行して終了するスクリプト(daily_scan.py/
send_daily_digest.pyと同じ設計)。cron等で定期実行する想定(例: 3時間おき)。

処理の流れ:
  1. sp_sync_state から前回同期時刻(なければ7日前)を読む
  2. Orders API: LastUpdatedAfter以降の注文を取得 -> sp_orders にupsert
  3. Orders API (getOrderItems): 直近取得した注文ごとに商品明細(ASIN/数量/単価)を
     取得 -> sp_order_items にupsert(商品ごとのP&Lに必要)
  4. Finances API: 直近取得した注文ごとに実手数料を取得 -> sp_financial_events にupsert
  5. FBA Inventory API: 現在の在庫スナップショットを取得 -> sp_fba_inventory を洗い替え
  6. Fulfillment Inbound API(v2024-03-20): 納品プラン一覧・便ごとの詳細・商品明細を
     取得 -> sp_inbound_shipments/sp_inbound_shipment_items にupsert(納品便ごとの
     P&Lに必要)
  7. sp_sync_state を更新

認証情報(LWA_CLIENT_ID/LWA_CLIENT_SECRET/SP_API_REFRESH_TOKEN)が未設定の場合は
何もせずログだけ出して正常終了する(daily_scan.py側の自動巡回やダッシュボードの
起動を妨げないため、ここでは例外を投げない)。

Keepaには一切依存しない(sp_api/, ops_financeの新設テーブル関数のみを使う)。
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import ops_finance as of
import market_prices
import stock_ledger
from sp_api import client as sp_client
from sp_api.config import settings as sp_settings

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
logger = logging.getLogger("sp_api_sync")

DEFAULT_LOOKBACK_DAYS = 7
ORDERS_SYNC_OVERLAP_HOURS = 1


def sync_orders(since_iso: str) -> list:
    """Orders APIを全ページ取得し、sp_ordersにupsertする。取得したorder_idのリストを返す。"""
    collected = []
    next_token = None
    while True:
        payload = sp_client.get_orders(since_iso, next_token=next_token)
        orders = payload.get("payload", {}).get("Orders", [])
        for o in orders:
            items_total_usd = None
            amount = o.get("OrderTotal", {}).get("Amount")
            if amount is not None:
                items_total_usd = float(amount)
            collected.append({
                "orderId": o["AmazonOrderId"],
                "purchaseDate": o.get("PurchaseDate"),
                "asin": None,  # OrdersAPIのOrders結果自体はASINを含まない(OrderItemsは別API、MVPではSKUのみ扱う)
                "sku": None,
                "quantity": None,
                "itemPriceUsd": items_total_usd,
                "orderStatus": o.get("OrderStatus"),
            })
        next_token = payload.get("payload", {}).get("NextToken")
        if not next_token:
            break
    if collected:
        of.upsert_sp_orders(collected)
    return [o["orderId"] for o in collected]


def sync_order_items(order_ids: list) -> None:
    """注文ごとにgetOrderItemsを呼び、sp_order_itemsにupsertする(商品ごとのP&Lに必要)。
    呼び出し量がgetOrders呼び出しの上に注文数だけ増えるため、SP-APIの操作ごとの
    レート制限(429)を避ける軽いディレイを挟む(フルのトークンバケット制御は
    過剰と判断、429が頻発するようなら見直す)。"""
    for order_id in order_ids:
        payload = sp_client.get_order_items(order_id)
        order_items = payload.get("payload", {}).get("OrderItems", [])
        items = []
        for oi in order_items:
            qty = oi.get("QuantityOrdered")
            item_price = oi.get("ItemPrice", {}).get("Amount")
            # ItemPriceはその明細行の合計額(単価×数量)なので、単価に換算して保存
            # (compute_finance_summary側はitem_price_usd×quantityで売上を出すため)。
            unit_price_usd = None
            if item_price is not None and qty:
                unit_price_usd = float(item_price) / qty
            items.append({
                "asin": oi.get("ASIN"),
                "sku": oi.get("SellerSKU"),
                "quantity": qty,
                "itemPriceUsd": unit_price_usd,
            })
        if items:
            of.upsert_sp_order_items(order_id, items)
        time.sleep(0.5)


def sync_inbound_shipments() -> list:
    """Fulfillment Inbound API(v2024-03-20)。全納品プランを取得し、プランごとに
    埋め込みのshipments一覧・商品明細(items)・便ごとの詳細(destination/納品期間/
    FBA Shipment ID)を取得してsp_inbound_shipments/sp_inbound_shipment_itemsに
    upsertする。v0系(Orders/Finances)とはレスポンス形式が異なりpayloadでラップ
    されない点に注意。"""
    plan_ids = []
    next_token = None
    while True:
        payload = sp_client.get_inbound_plans(next_token=next_token)
        plan_ids.extend(p["inboundPlanId"] for p in payload.get("inboundPlans", []))
        next_token = payload.get("pagination", {}).get("nextToken")
        if not next_token:
            break

    failed_plans = []
    for plan_id in plan_ids:
        try:
            plan = sp_client.get_inbound_plan(plan_id)
            items_payload = sp_client.get_inbound_plan_items(plan_id)
            items = [
                {"asin": i.get("asin"), "sku": i.get("msku"), "quantity": i.get("quantity")}
                for i in items_payload.get("items", [])
            ]
            for shipment_summary in plan.get("shipments", []) or []:
                shipment_id = shipment_summary["shipmentId"]
                detail = sp_client.get_inbound_shipment(plan_id, shipment_id)
                status = detail.get("status")
                if detail.get("shipmentConfirmationId") and status in ("SHIPPED", "IN_TRANSIT", "DELIVERED", "CHECKED_IN", "RECEIVING"):
                    # 2024-03-20のstatusはFC受領後もSHIPPEDのまま進まないため、旧API(v0)で補う
                    try:
                        status = sp_client.get_inbound_shipment_status_v0(detail["shipmentConfirmationId"]) or status
                    except Exception as exc:
                        logger.warning(f"v0のShipmentStatus取得に失敗({detail['shipmentConfirmationId']}): {exc}")
                window = detail.get("selectedDeliveryWindow", {}) or {}
                destination = detail.get("destination", {}) or {}
                of.upsert_sp_inbound_shipment(
                    {
                        "shipmentId": shipment_id,
                        "planId": plan_id,
                        "shipmentConfirmationId": detail.get("shipmentConfirmationId"),
                        "status": status,
                        "destinationFc": destination.get("warehouseId"),
                        "deliveryWindowStart": window.get("startDate"),
                        "deliveryWindowEnd": window.get("endDate"),
                        "createdAt": plan.get("createdAt"),
                    },
                    items,
                )
        except sp_client.SpApiError as exc:
            # AWD(Amazon Warehousing and Distribution)のプランはこのAPIの操作に対応していない。
            # 本アプリはAWDを使わないので同期の対象外とし、失敗扱いにしない。
            if "Amazon Warehousing and Distribution" in str(exc):
                logger.info(f"AWDの納品プランは同期対象外(スキップ): {plan_id}")
                continue
            # 1つのプランが失敗しても残りは同期する(失敗プランは次回の同期で再試行)
            failed_plans.append(plan_id)
            logger.warning(f"納品プランの同期に失敗({plan_id}): {exc}")
            continue
        time.sleep(0.5)
    if failed_plans:
        logger.warning(f"納品プラン: {len(failed_plans)}件が失敗(次回再試行)")
    refresh_shipped_statuses()
    return failed_plans


def refresh_shipped_statuses() -> None:
    """listInboundPlansはACTIVEなプランしか返さず、発送済みの便は一覧から外れて状態が
    止まる。取消(CANCELLED)も同様に一覧から消えるため、WORKING/READY_TO_SHIPの便も含め、
    FC受領・取消まで進む便のstatusを旧API(v0)で直接更新する。"""
    with sqlite3.connect(of.DB_PATH) as conn:
        rows = conn.execute(
            "SELECT shipment_id, shipment_confirmation_id, status FROM sp_inbound_shipments "
            "WHERE shipment_confirmation_id IS NOT NULL AND UPPER(IFNULL(status, '')) IN "
            "('WORKING', 'READY_TO_SHIP', 'SHIPPED', 'IN_TRANSIT', 'DELIVERED', 'CHECKED_IN', 'RECEIVING')"
        ).fetchall()
        for shipment_id, confirmation_id, status in rows:
            try:
                latest = sp_client.get_inbound_shipment_status_v0(confirmation_id)
            except Exception as exc:
                logger.warning(f"v0のShipmentStatus取得に失敗({confirmation_id}): {exc}")
                continue
            if latest and latest.upper() != status.upper():
                conn.execute("UPDATE sp_inbound_shipments SET status = ? WHERE shipment_id = ?", (latest, shipment_id))
                logger.info(f"納品便 {confirmation_id}: {status} -> {latest}")
        conn.commit()


def orders_without_fees(days: int = 60) -> set:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(of.DB_PATH) as conn:
        return {r[0] for r in conn.execute(
            "SELECT order_id FROM sp_orders WHERE purchase_date >= ? AND UPPER(IFNULL(order_status, '')) NOT IN ('CANCELED', 'CANCELLED') "
            "AND order_id NOT IN (SELECT order_id FROM sp_financial_events)", (since,))}


# Finances APIの注文ごとの呼び出しは短い間隔で叩くと429になるので、間隔を空ける。
FINANCE_PACING_SECONDS = 1.5


def sync_finances(order_ids: list) -> list:
    """注文ごとに手数料を取得する。1件の失敗で止めず、失敗した注文IDのリストを返す(次回の同期で再試行)。"""
    failed = []
    for order_id in order_ids:
        time.sleep(FINANCE_PACING_SECONDS)
        try:
            payload = sp_client.list_financial_events_by_order(order_id)
        except sp_client.SpApiError as exc:
            failed.append(order_id)
            logger.warning(f"手数料取得に失敗({order_id}): {exc}")
            continue
        events_group = payload.get("payload", {}).get("FinancialEvents", {})
        events = []
        for shipment_event in events_group.get("ShipmentEventList", []) or []:
            for item in shipment_event.get("ShipmentItemList", []) or []:
                for fee in item.get("ItemFeeList", []) or []:
                    amount = fee.get("FeeAmount", {}).get("CurrencyAmount")
                    if amount is not None:
                        events.append({
                            "eventType": fee.get("FeeType", "Unknown"),
                            "amountUsd": -float(amount),  # Amazonは手数料をマイナスで返す。集計側は費用をプラスで扱うので反転して保存
                            "postedDate": shipment_event.get("PostedDate"),
                        })
        if events:
            of.upsert_sp_financial_events(order_id, events)
    return failed


SERVICE_FEE_LOOKBACK_DAYS = 120


def sync_service_fees(days: int = SERVICE_FEE_LOOKBACK_DAYS) -> int:
    """注文に紐づかないサービス手数料(入荷待ち配置サービス手数料 FBAInboundConvenienceFee など)を取り込む。
    AmazonOrderId に納品番号(FBA…)が入って届く。便ごとの利益から引くために sp_service_fees に保存する(費用はプラス)。
    取得できた納品番号の分は洗い替えるので、何度呼んでも重複しない。戻り値は保存した件数。"""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, token = [], None
    while True:
        params = {"PostedAfter": since, "MaxResultsPerPage": 100}
        if token:
            params = {"NextToken": token}
        time.sleep(FINANCE_PACING_SECONDS)
        payload = sp_client._request("/finances/v0/financialEvents", params).get("payload", {})
        for ev in payload.get("FinancialEvents", {}).get("ServiceFeeEventList", []) or []:
            ref = ev.get("AmazonOrderId") or ev.get("FeeReason") or ""
            for fee in ev.get("FeeList", []) or []:
                amount = fee.get("FeeAmount", {}).get("CurrencyAmount")
                if amount is not None:
                    rows.append((ref, fee.get("FeeType", "Unknown"), ev.get("FeeDescription") or "", -float(amount)))
        token = payload.get("NextToken")
        if not token:
            break
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(of.DB_PATH, timeout=30) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS sp_service_fees (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT, fee_type TEXT, description TEXT,
            amount_usd REAL NOT NULL, synced_at TEXT)""")
        refs = {r[0] for r in rows}
        for ref in refs:
            conn.execute("DELETE FROM sp_service_fees WHERE ref = ?", (ref,))
        conn.executemany("INSERT INTO sp_service_fees(ref, fee_type, description, amount_usd, synced_at) VALUES (?,?,?,?,?)",
                         [(a, b, c, d, now) for a, b, c, d in rows])
    return len(rows)


def sync_inventory() -> None:
    collected = []
    next_token = None
    while True:
        payload = sp_client.get_inventory_summaries(next_token=next_token)
        summaries = payload.get("payload", {}).get("inventorySummaries", [])
        for s in summaries:
            details = s.get("inventoryDetails", {})
            collected.append({
                "asin": s.get("asin"),
                "sku": s.get("sellerSku"),
                "fnsku": s.get("fnSku"),
                "fulfillableQuantity": details.get("fulfillableQuantity", 0),
                "inboundReceivingQuantity": details.get("inboundReceivingQuantity", 0),
            })
        next_token = (payload.get("pagination") or {}).get("nextToken") or payload.get("payload", {}).get("nextToken")
        if not next_token:
            break
    of.replace_sp_fba_inventory(collected)


def run_once(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> None:
    if not sp_settings.configured:
        logger.info("SP-API認証情報が未設定のため、同期をスキップします(.envにLWA_CLIENT_ID等を設定してください)。")
        return

    state = of.get_sp_sync_state()
    if state["ordersSyncedAt"]:
        # Amazon側でLastUpdateDateの反映が遅れることがあり、前回の開始時刻ちょうどから取ると
        # 境目で更新された注文を取りこぼす(2026-11-09 23:58に出荷済みになった注文が保留中のまま残った)。
        # 1時間重ねて取り直す(upsertなので重複は無害)。
        since_iso = (
            datetime.strptime(state["ordersSyncedAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            - timedelta(hours=ORDERS_SYNC_OVERLAP_HOURS)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        since_iso = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    logger.info(f"Orders同期開始(LastUpdatedAfter={since_iso})")
    order_ids = sync_orders(since_iso)
    logger.info(f"Orders同期完了: {len(order_ids)}件")
    of.set_sp_sync_state(orders_synced_at=now_iso)

    if order_ids:
        logger.info("OrderItems同期開始")
        sync_order_items(order_ids)
        logger.info("OrderItems同期完了")

    # 手数料は出荷の数日後に確定する(注文が更新された直後は空)ので、取得済みの注文だけでなく、
    # 手数料がまだ入っていない直近60日の注文も毎回取り直す。
    fee_order_ids = sorted(set(order_ids) | orders_without_fees())
    if fee_order_ids:
        logger.info(f"Finances同期開始({len(fee_order_ids)}件)")
        failed_fee_orders = sync_finances(fee_order_ids)
        if failed_fee_orders:
            logger.warning(f"Finances同期: {len(failed_fee_orders)}件が失敗(次回再試行)")
        else:
            of.set_sp_sync_state(finances_synced_at=now_iso)
        logger.info("Finances同期完了")

    # サービス手数料(入荷待ち配置サービス手数料など)。便ごとの利益から引く。失敗しても他の同期結果は残す。
    try:
        logger.info(f"サービス手数料同期: {sync_service_fees()}件")
    except Exception as exc:
        logger.warning(f"サービス手数料の同期に失敗: {exc}")

    logger.info("FBA在庫スナップショット取得開始")
    sync_inventory()
    of.set_sp_sync_state(inventory_synced_at=now_iso)
    logger.info("FBA在庫スナップショット取得完了")

    logger.info("FBA納品便(Inbound Shipments)同期開始")
    failed_plans = sync_inbound_shipments()
    if not failed_plans:
        of.set_sp_sync_state(inbound_synced_at=now_iso)
    logger.info("FBA納品便(Inbound Shipments)同期完了")

    changes = stock_ledger.record_sp_changes()
    logger.info(f"在庫台帳イベント: {changes or 'なし'}")

    # 相場(バイボックス・手数料)は読み取りだけ。失敗しても他の同期結果は残す。
    try:
        logger.info(f"相場取得: {market_prices.refresh()}")
    except Exception as exc:
        logger.warning(f"相場取得に失敗: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="SP-API(Orders/Finances/FBA Inventory)を1サイクル同期する")
    parser.add_argument("--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS, help="初回同期時の遡り日数")
    args = parser.parse_args()
    run_once(lookback_days=args.lookback_days)


if __name__ == "__main__":
    main()
