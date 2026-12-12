"""MCP server exposing Keepa-backed tools for finding Japan -> North America
Amazon arbitrage candidates.

Run directly for local testing:
    python -m keepa_mcp.server

Registered as a stdio MCP server in ../.mcp.json under the name "keepa".

Caching: results are cached locally in keepa_mcp/cache.sqlite3 (see cache.py /
cached_ops.py) to conserve Keepa tokens, since the same ASIN/category/code is
often re-queried while tuning filters. Every tool that can be served from
cache accepts force_refresh=True to bypass it and pull live data - use that
when you have spare token budget and want current prices/ranks rather than
what was cached earlier.
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

from . import analysis, cache
from .cached_ops import (
    cached_find_products,
    cached_get_categories,
    cached_get_product_with_buybox,
    cached_get_product_with_history,
    cached_get_product_with_offers,
    cached_get_products,
    cached_get_sellers,
    cached_lookup_by_code,
    cached_search_categories,
    is_product_cached,
)
from .config import settings
from .keepa_client import (
    CsvType,
    CURRENCY_DIVISOR,
    KeepaError,
    estimate_finder_cost,
    estimate_offers_and_stock_product_request_cost,
    estimate_offers_product_request_cost,
    estimate_product_request_cost,
    estimate_seller_lookup_cost,
    get_token_status,
)

mcp = FastMCP("keepa-arbitrage-finder")


def _require_api_key() -> str:
    if not settings.keepa_api_key:
        raise KeepaError(
            "KEEPA_API_KEY is not set. Add it to the repository's .env file "
            "(see .env.example) and restart the MCP server."
        )
    return settings.keepa_api_key


def _wait_estimate(shortfall: float, refill_rate_per_minute: Optional[int]) -> str:
    if not refill_rate_per_minute or refill_rate_per_minute <= 0:
        return "unknown (check your plan's refill rate on the Keepa dashboard)"
    minutes = max(1, math.ceil(shortfall / refill_rate_per_minute))
    return f"~{minutes} min at {refill_rate_per_minute} token/min"


# Keep any single wait-mode batch small enough to fit comfortably under a
# low-refill-rate plan's bucket cap (capacity = refill_rate_per_minute x 60,
# e.g. 60 tokens on a 1 token/min plan) - see cached_get_products calls in
# find_arbitrage_candidates(wait_for_tokens=True).
_WAIT_MODE_BATCH_SIZE = 20


# CEO: 「トークンはすべて使い切らず、常に10トークンぐらいは残してください」(2026-08-22)。この予備は
# 手動の調査用なので、手を止めるのはバックグラウンド側(wait_for_tokens=True で動く daily_scan.py の
# 検索ループ)。待つときは「必要数+予備」が貯まるまで待ち、予備を引いた残高を使える予算として返す
# (以前はここに予備が無く、検索ループが残高を0近くまで使い切っていた。2026-11-11に確認)。
# 2026-12-06 CEO: 予備を10→40に増やす。「予備を常に保証する必要はない」ので、待つ条件は
# 「残高が予備以上」だけにした(以前は「必要数+予備」)。必要数を足すと、上限60では
# 1回の必要数が20を超える呼び出し(競合取得の3商品=33など)が永遠にたまらず止まるため。
# 使ったあとの残高は、予備から1回の必要数を引いた値まで下がることがある(手動の調査用に残すのは目安)。
TOKEN_RESERVE = 40


def _wait_for_budget(api_key: str, needed: int, current_budget: int, reserve: int = TOKEN_RESERVE) -> int:
    """Block until the real balance reaches `reserve` (a start threshold, not a
    floor: the call that follows may spend `needed` and leave less than
    `reserve`). Polls the real balance (check_token_balance costs nothing) and
    sleeps between checks. Returns the real balance once satisfied. Only call
    this when the caller has opted into wait_for_tokens=True - it can block for
    a long time on a slow-refill plan. `needed` is kept for call-site clarity
    and is not part of the wait condition.
    """
    budget = current_budget
    if budget >= max(reserve, needed):
        return budget
    while True:
        status = get_token_status(api_key)
        budget = status["tokens_left"] or 0
        if budget >= reserve:
            return budget
        refill_rate = status["refill_rate_per_minute"] or 1
        shortfall = reserve - budget
        wait_seconds = min(60, max(5, math.ceil(shortfall * 60 / refill_rate)))
        time.sleep(wait_seconds)


@mcp.tool()
def check_token_balance() -> Dict[str, Any]:
    """Check the current Keepa API token balance. This call itself is free
    (0 tokens) - use it before running find_candidates / find_arbitrage_candidates
    to see whether you have enough budget, especially on low refill-rate plans.
    """
    api_key = _require_api_key()
    return get_token_status(api_key)


@mcp.tool()
def cache_status() -> Dict[str, Any]:
    """Show how many entries are cached locally, by kind (category_search,
    finder, product, code_lookup), and their age range. Free - no Keepa call."""
    return cache.stats()


def _summarize_product(product: Dict[str, Any], domain: str, cache_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    asin = product.get("asin")
    summary = {
        "asin": asin,
        "title": product.get("title"),
        "brand": product.get("brand"),
        "domain": domain.upper(),
        "price": analysis.current_price(product, domain),
        "currency": _currency_for(domain),
        "sales_rank": analysis.sales_rank(product),
        "review_count": analysis.review_count(product),
        "rating": analysis.rating(product),
        "monthly_sold": analysis.monthly_sold(product),
        "sales_rank_drops_30": analysis.sales_rank_drops_30(product),
        "sales_rank_drops_90": analysis.sales_rank_drops_90(product),
        "competitor_seller_count": analysis.total_offer_count(product),
        "demand_signal": analysis.demand_signal(product, domain),
        "brand_store": analysis.brand_store_info(product),
        "price_volatility_90d": analysis.price_volatility_ratio(product, domain),
        "image_url": analysis.product_image_url(product),
        "weight_kg": analysis.package_weight_kg(product),
        "dims_cm": analysis.package_dims_cm(product),
        "referral_fee_percent": analysis.referral_fee_percent(product),
        "fba_pickpack_fee": analysis.fba_pickpack_fee(product, domain),
        "upc": (product.get("upcList") or [None])[0],
        "ean": (product.get("eanList") or [None])[0],
        "url": analysis.product_url(asin, domain),
    }
    if cache_info is not None:
        summary["_cache"] = cache_info
    return summary


def _currency_for(domain: str) -> str:
    from .keepa_client import CURRENCY_CODE
    return CURRENCY_CODE.get(domain.upper(), "?")


@mcp.tool()
def search_category(term: str, domain: str = "US", force_refresh: bool = False) -> Dict[str, Any]:
    """Search Keepa's category tree by name and return matching category ids.

    Use this first to resolve a category name (e.g. "Kitchen Utensils & Gadgets")
    to the numeric category_id needed by find_candidates / find_arbitrage_candidates.
    Category names are in the target marketplace's language (English for domain=US).
    Results are cached for a long time by default (categories rarely change);
    pass force_refresh=True to bypass the cache.

    Args:
        term: Category name or keyword to search for.
        domain: Amazon marketplace code (US, JP, GB, DE, FR, CA, ...). Default "US".
        force_refresh: Bypass the cache and query Keepa live.
    """
    api_key = _require_api_key()
    results, cache_info = cached_search_categories(api_key, term, domain=domain, force_refresh=force_refresh)
    return {"categories": results, "_cache": cache_info}


@mcp.tool()
def expand_keyword(
    keyword: str,
    domain: str = "US",
    max_categories: int = 3,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Expand one seed keyword into related search-keyword candidates using
    Keepa's category tree - subcategory names, Keepa's own "related
    categories" for the matched category, and that category's top brands.
    Intended to grow a keyword pool (see ops_finance.py's keyword_pool
    table / daily_scan.py --expand) from a small set of seeds - e.g. a
    brand or product type pulled from a favorited product - rather than
    relying on a fixed, manually-maintained keyword list.

    Cheap: 1 category search + up to ~3 batched category lookups (each
    batch is up to 10 category ids for 1 token, regardless of how many of
    the 10 are used), all cached (see KEEPA_CACHE_TTL_CATEGORY_HOURS,
    default 30 days, since category trees barely change).

    Args:
        keyword: Seed keyword/category name to expand from.
        domain: Amazon marketplace code. Default "US".
        max_categories: How many of the top category-search matches to
            expand from (each costs one batched category-lookup token).
        force_refresh: Bypass the cache and query Keepa live.
    """
    api_key = _require_api_key()
    matches, search_cache = cached_search_categories(api_key, keyword, domain=domain, force_refresh=force_refresh)
    if not matches:
        return {
            "seed_keyword": keyword,
            "matched_categories": [],
            "subcategory_keywords": [],
            "related_category_keywords": [],
            "brand_keywords": [],
            "_cache": search_cache,
        }

    top_matches = matches[:max_categories]
    seed_ids = [m["category_id"] for m in top_matches]
    seed_cats, _ = cached_get_categories(api_key, seed_ids, domain=domain, force_refresh=force_refresh)

    child_ids: List[int] = []
    related_ids: List[int] = []
    brands = set()
    for cat in seed_cats.values():
        child_ids.extend(cat.get("children") or [])
        related_ids.extend(cat.get("relatedCategories") or [])
        for brand in (cat.get("topBrands") or []):
            if brand:
                brands.add(brand)

    # Dedup while preserving order, then resolve names in batches of 10
    # (each batch = 1 token; already-cached ids in a batch are free).
    combined_ids = list(dict.fromkeys(child_ids + related_ids))
    resolved: Dict[int, Dict[str, Any]] = {}
    for i in range(0, len(combined_ids), 10):
        chunk = combined_ids[i:i + 10]
        chunk_result, _ = cached_get_categories(api_key, chunk, domain=domain, force_refresh=force_refresh)
        resolved.update(chunk_result)

    def _names(ids: List[int]) -> List[str]:
        seen = set()
        names = []
        for cat_id in ids:
            name = resolved.get(cat_id, {}).get("name")
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    return {
        "seed_keyword": keyword,
        "matched_categories": [{"category_id": m["category_id"], "name": m["name"]} for m in top_matches],
        "subcategory_keywords": _names(child_ids),
        "related_category_keywords": _names(related_ids),
        "brand_keywords": sorted(brands),
    }


@mcp.tool()
def find_candidates(
    keyword: str,
    category_id: Optional[int] = None,
    price_min: Optional[int] = 3000,
    price_max: Optional[int] = None,
    require_amazon_out_of_stock: bool = True,
    monthly_sold_peak_min: Optional[int] = 10,
    sales_rank_min: Optional[int] = None,
    sales_rank_max: Optional[int] = None,
    review_count_max: Optional[int] = None,
    max_results: int = 50,
    domain: str = "US",
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Coarse, cheap product search via Keepa's Product Finder.

    Defaults mirror the dashboard's manual "在庫切れ候補を検索" recipe (see
    keepa-csv-dashboard/sqlite_api_server.py's build_keepa_finder_selection):
    keyword + Amazon-itself-has-no-offer (only 3rd-party sellers do) + a
    buy-box price floor + a minimum peak monthly-sold signal. No price data
    yet in the result (call get_product_detail or find_arbitrage_candidates
    for that). Results are cached (default 6h; see
    KEEPA_CACHE_TTL_FINDER_HOURS) since these do not change minute to
    minute; pass force_refresh=True to force a live re-query.

    Args:
        keyword: Search term(s) matched against the product title (space-separated,
            all terms required - e.g. "kitchen gadget", "Japan Import").
        category_id: Optional Keepa category id (from search_category) to further
            narrow the keyword search.
        price_min: Minimum current buy-box price (incl. shipping), in the
            domain's smallest currency unit - cents for USD, whole yen for
            JPY (so 3000 means $30 on domain="US" but Y3000 on domain="JP").
            None to disable this filter.
        price_max: Maximum current buy-box price, same unit as price_min.
            None (default) to disable this filter - added for low-price
            keyword pools (e.g. award-winning stationery under $30) that
            the default price_min floor filters out entirely.
        require_amazon_out_of_stock: If True (default), only match listings
            where Amazon itself has no offer - i.e. 3rd-party-seller-only,
            typically less direct Amazon competition.
        monthly_sold_peak_min: Minimum peak monthly-sold signal, a basic demand
            floor. None to disable.
        sales_rank_min: Optional minimum current sales rank (lower rank = better
            seller). Not part of the default recipe; add if you also want to
            filter by rank.
        sales_rank_max: Optional maximum current sales rank.
        review_count_max: Optional maximum current review count.
        max_results: Max ASINs to return (capped at 200 per Keepa Finder page).
        domain: Amazon marketplace code. Default "US".
        force_refresh: Bypass the cache and query Keepa live.
    """
    api_key = _require_api_key()
    try:
        result, cache_info = cached_find_products(
            api_key, domain=domain, keyword=keyword, category_id=category_id,
            sales_rank_min=sales_rank_min, sales_rank_max=sales_rank_max,
            review_count_max=review_count_max, review_count_min=None,
            per_page=max_results, price_min=price_min, price_max=price_max,
            require_amazon_out_of_stock=require_amazon_out_of_stock,
            monthly_sold_peak_min=monthly_sold_peak_min, product_type=["0"],
            force_refresh=force_refresh,
        )
    except KeepaError as exc:
        status = get_token_status(api_key)
        tokens_left = status["tokens_left"] or 0
        estimated_cost = estimate_finder_cost(max_results)
        return {
            "error": f"Product Finder call failed: {exc}",
            "tokens_left": tokens_left,
            "estimated_cost": estimated_cost,
            "estimated_wait": _wait_estimate(estimated_cost - tokens_left, status["refill_rate_per_minute"]),
        }
    result["_cache"] = cache_info
    return result


@mcp.tool()
def get_product_detail(asin: str, domain: str = "US", force_refresh: bool = False) -> Dict[str, Any]:
    """Fetch full Keepa product detail: current price, 90-day price
    volatility, sales rank, review count, rating, and UPC/EAN identifiers.
    Cached by default (default 6h; see KEEPA_CACHE_TTL_PRODUCT_HOURS) - pass
    force_refresh=True when you want the latest price rather than a cached one.

    Args:
        asin: The ASIN to look up.
        domain: Amazon marketplace code the ASIN belongs to. Default "US".
        force_refresh: Bypass the cache and fetch live from Keepa.
    """
    api_key = _require_api_key()
    products, cache_meta = cached_get_products(api_key, domain=domain, asins=[asin], stats_days=90, force_refresh=force_refresh)
    if not products:
        return {"error": f"No product found for ASIN {asin} in domain {domain}"}
    return _summarize_product(products[0], domain, cache_meta.get(asin))


@mcp.tool()
def find_jp_price(code: str, force_refresh: bool = False) -> Dict[str, Any]:
    """Cross-domain lookup: given a UPC or EAN barcode, find the matching
    product listed on Amazon Japan and its current price. Cached by default
    (default 6h; see KEEPA_CACHE_TTL_PRODUCT_HOURS) - pass force_refresh=True
    to re-check the live price.

    Args:
        code: UPC or EAN of the product (from get_product_detail's upc/ean fields).
        force_refresh: Bypass the cache and look up live on Keepa.
    """
    api_key = _require_api_key()
    products, cache_info = cached_lookup_by_code(api_key, code, domain="JP", force_refresh=force_refresh)
    if not products:
        return {"found": False, "code": code, "_cache": cache_info}
    summary = _summarize_product(products[0], "JP", cache_info)
    summary["found"] = True
    return summary


def _fetch_sell_products(
    api_key: str,
    asins: List[str],
    sell_domain: str,
    wait_for_tokens: bool,
    force_refresh: bool,
    budget: int,
):
    """Fetch full product details for `asins` (chunked + budget-checked in
    wait mode - see find_arbitrage_candidates' docstring). Shared by
    find_arbitrage_candidates() and expand_from_seller() since both end up
    evaluating a flat ASIN list the same way, just sourced differently
    (Product Finder vs. a seller's storefront). Returns
    (sell_products, sell_cache_meta, budget); raises KeepaError on failure.
    """
    api_key_local = api_key  # readability only
    sell_products: List[Dict[str, Any]] = []
    sell_cache_meta: Dict[str, Dict[str, Any]] = {}
    if wait_for_tokens:
        for i in range(0, len(asins), _WAIT_MODE_BATCH_SIZE):
            chunk = asins[i:i + _WAIT_MODE_BATCH_SIZE]
            to_fetch_estimate = sum(1 for a in chunk if force_refresh or not is_product_cached(a, sell_domain))
            if to_fetch_estimate:
                budget = _wait_for_budget(api_key_local, to_fetch_estimate, 0)
            chunk_products, chunk_meta = cached_get_products(
                api_key_local, domain=sell_domain, asins=chunk, stats_days=90, force_refresh=force_refresh
            )
            budget -= sum(1 for info in chunk_meta.values() if not info["hit"])
            sell_products.extend(chunk_products)
            sell_cache_meta.update(chunk_meta)
    else:
        sell_products, sell_cache_meta = cached_get_products(
            api_key_local, domain=sell_domain, asins=asins, stats_days=90, force_refresh=force_refresh
        )
        budget -= sum(1 for info in sell_cache_meta.values() if not info["hit"])
    return sell_products, sell_cache_meta, budget


def _should_exclude_by_us_title(title: str) -> bool:
    """US側タイトルで除外判定（JP取得前に実施し、トークンを節約）。
    食品・医薬品・電子機器・本・DVD・CD・出品制限ブランドを除外。"""
    excluded_keywords = {
        # 食品
        'snack', 'candy', 'chocolate', 'green tea', 'matcha',
        # 医薬品・化粧品
        'supplement', 'shampoo', 'skincare', 'cosmetic',
        # 包丁・危険物
        'knife', 'glass coating',
        # 電子機器・カメラ
        'laptop', 'desktop', 'pc', 'smartphone', 'iphone',
        'gaming console', 'xbox', 'playstation',
        'camera', 'lens', 'dslr', 'mirrorless',
        # 大型家電
        'air conditioner', 'refrigerator', 'washing machine',
        # 本・CD・DVD
        'dvd', 'blu-ray', 'cd', 'soundtrack', 'album', 'ost', 'shm', 'remaster',
        # 出品制限ブランド
        'hario', 'takara tomy', 'muji', 'holbein',
    }
    lower_title = title.lower()
    return any(kw in lower_title for kw in excluded_keywords)


def _evaluate_sell_products(
    api_key: str,
    sell_products: List[Dict[str, Any]],
    sell_cache_meta: Dict[str, Dict[str, Any]],
    sell_domain: str,
    price_diff_min: float,
    price_volatility_max: Optional[float],
    rate: float,
    wait_for_tokens: bool,
    force_refresh: bool,
    budget: int,
):
    """Per-ASIN evaluation: price/volatility gate -> JP cross-domain lookup ->
    price-gap filter. Shared by find_arbitrage_candidates() and
    expand_from_seller(). Returns (results, skipped, stopped_early, budget)."""
    results: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    stopped_early = False
    for product in sell_products:
        asin = product.get("asin")
        sell_summary = _summarize_product(product, sell_domain, sell_cache_meta.get(asin))

        if sell_summary["price"] is None:
            skipped.append({**sell_summary, "reason": "no current price"})
            continue
        volatility = sell_summary["price_volatility_90d"]
        if price_volatility_max is not None and volatility is not None and volatility > price_volatility_max:
            skipped.append({**sell_summary, "reason": f"price volatility {volatility:.2%} exceeds limit"})
            continue

        # JP取得前の早期除外（トークン削減）
        title = sell_summary.get("title", "")
        if title and _should_exclude_by_us_title(title):
            skipped.append({**sell_summary, "reason": "excluded by title (food/media/electronics/brand)"})
            continue

        # ASIN-based cross-domain match: assumes the same ASIN is used on
        # both marketplaces. Note this does NOT hold in general - ASINs are
        # assigned per-marketplace, so many genuinely-dual-market products
        # (especially non-brand-registered ones) use a different ASIN in
        # each catalog and will not be found this way. When Keepa has no
        # such ASIN in the JP catalog it still returns a near-empty stub
        # (no price/stats), which the price check below skips.
        needs_live_call = force_refresh or not is_product_cached(asin, "JP")
        if needs_live_call and wait_for_tokens:
            # Force a real-balance check every time (current_budget=0) rather
            # than trusting the locally tracked estimate - see note above.
            budget = _wait_for_budget(api_key, estimate_product_request_cost(1), 0)
        elif needs_live_call and budget < estimate_product_request_cost(1):
            skipped.append({**sell_summary, "reason": "stopped early: Keepa token budget ran out"})
            stopped_early = True
            continue

        try:
            jp_matches, jp_cache_meta = cached_get_products(api_key, domain="JP", asins=[asin], stats_days=90, force_refresh=force_refresh)
        except KeepaError as exc:
            skipped.append({**sell_summary, "reason": f"JP lookup failed (token budget likely exhausted): {exc}"})
            stopped_early = True
            continue
        jp_cache_info = jp_cache_meta.get(asin, {"hit": False})
        if not jp_cache_info["hit"]:
            budget -= estimate_product_request_cost(1)

        if not jp_matches:
            skipped.append({**sell_summary, "reason": "ASIN not found in Amazon Japan catalog"})
            continue

        jp_summary = _summarize_product(jp_matches[0], "JP", jp_cache_info)
        if jp_summary["price"] is None:
            skipped.append({**sell_summary, "reason": "no current price for this ASIN on Amazon Japan (may not exist in the JP catalog)"})
            continue

        diff_rate = analysis.price_diff_rate(
            sell_summary["price"], sell_domain, jp_summary["price"], "JP", rate
        )
        if diff_rate is None or diff_rate < price_diff_min:
            skipped.append({
                **sell_summary,
                "jp_price": jp_summary["price"],
                "jp_asin": jp_summary.get("asin"),
                "jp_url": jp_summary.get("url"),
                "reason": f"price diff rate {diff_rate:.2%} below {price_diff_min:.0%}" if diff_rate is not None else "could not compute price diff rate",
            })
            continue

        results.append({
            "sell": sell_summary,
            "cost": jp_summary,
            "price_diff_rate": diff_rate,
            "price_volatility_90d": volatility,
            "usd_to_jpy_used": rate if sell_domain.upper() == "US" else None,
        })

    results.sort(key=lambda r: r["price_diff_rate"], reverse=True)
    return results, skipped, stopped_early, budget


@mcp.tool()
def find_arbitrage_candidates(
    keyword: str,
    category_id: Optional[int] = None,
    price_min: Optional[int] = 3000,
    price_max: Optional[int] = None,
    require_amazon_out_of_stock: bool = True,
    monthly_sold_peak_min: Optional[int] = 10,
    sales_rank_min: Optional[int] = None,
    sales_rank_max: Optional[int] = None,
    review_count_max: Optional[int] = None,
    price_diff_min: float = 0.4,
    price_volatility_max: Optional[float] = None,
    max_candidates: int = 30,
    sell_domain: str = "US",
    usd_to_jpy: Optional[float] = None,
    force_refresh: bool = False,
    wait_for_tokens: bool = False,
    exclude_asins: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """End-to-end search: find products by keyword (plus rank/review-count
    band, and an optional category) on the sell-side marketplace (default
    US), cross-reference their JPY cost on Amazon Japan by ASIN (assumes
    the same ASIN is listed on both marketplaces - not always true, see the
    per-candidate skip reasons), and return only those clearing the
    requested price-gap and price-stability thresholds.

    Pipeline: Product Finder (cheap) -> per-ASIN detail fetch (price/rank/
    reviews/volatility) -> JP cross-domain lookup by the same ASIN -> filter.
    Each live Keepa call costs tokens; results are cached locally (see cache.py)
    so re-running the same/overlapping search is free where the cache is warm.
    Pass force_refresh=True to ignore the cache and pull current prices/ranks
    everywhere (worth doing when your token budget is flush, since prices and
    rankings do genuinely move over time).

    Args:
        keyword: Search term(s) matched against the product title (space-separated,
            all terms required - e.g. "kitchen gadget", "Japan Import").
        category_id: Optional Keepa category id (from search_category) to further
            narrow the keyword search.
        price_min: Minimum current buy-box price (incl. shipping) on the sell
            side, in the domain's smallest currency unit (cents for USD, whole
            yen for JPY). Mirrors the dashboard's manual Finder recipe. None
            to disable.
        price_max: Maximum current buy-box price on the sell side, same unit
            as price_min. None (default) disables this filter. Use this
            (with a low/None price_min) for low-price keyword pools - e.g.
            award-winning stationery under $30 - that the default price_min
            floor used to filter out entirely.
        require_amazon_out_of_stock: If True (default), only match sell-side
            listings where Amazon itself has no offer (3rd-party-seller-only).
        monthly_sold_peak_min: Minimum peak monthly-sold signal on the sell
            side. None to disable.
        sales_rank_min: Optional minimum current sales rank on the sell side.
        sales_rank_max: Optional maximum current sales rank on the sell side.
        review_count_max: Optional maximum current review count on the sell side.
        price_diff_min: Minimum required (sell - cost) / cost, e.g. 0.4 = 40%.
        price_volatility_max: Maximum allowed (max90-min90)/avg90 on the sell side,
            e.g. 0.2 = 20%. None (default) disables this filter entirely - CEO's
            call, since it was excluding every candidate outright for volatile
            categories (e.g. character merchandise) before they even got a real
            profit calc. price_volatility_90d is still computed and returned on
            every candidate either way, just no longer used to exclude.
        max_candidates: Max sell-side ASINs to evaluate (bounds API token usage).
        sell_domain: Marketplace to sell on. Default "US".
        usd_to_jpy: Override the USD->JPY rate used for the price-gap calc
            (defaults to USD_TO_JPY from .env, currently used only when
            sell_domain="US"; the cost side is assumed to be Amazon Japan).
        force_refresh: Bypass the cache everywhere in this pipeline.
        wait_for_tokens: On a low-refill-rate plan, instead of stopping early
            when the live-call budget runs out, sleep and poll the real
            balance (see check_token_balance) until enough tokens have
            regenerated, then keep going until every candidate is evaluated.
            This can block the call for a long time (minutes, possibly tens
            of minutes on a 1 token/min plan) - fine for an unattended script
            like daily_scan.py, but usually leave this False in an
            interactive chat session.
        exclude_asins: ASINs to skip (e.g. ones already evaluated recently).
            Product Finder returns the same top results for the same keyword
            every time, so without this a daily keyword re-evaluates the same
            ~30 products forever. When given, the Finder page is widened to
            100 (costs about the same as 50) and the first max_candidates
            ASINs NOT in this list are evaluated.
    """
    api_key = _require_api_key()
    rate = usd_to_jpy if usd_to_jpy is not None else settings.usd_to_jpy
    excluded = set(exclude_asins or [])
    finder_per_page = max(max_candidates, 100) if excluded else max_candidates

    # Free balance check, used only for the per-candidate budget gate below
    # and an informational note - a cache-warm run can still fully succeed
    # even at 0 tokens, so this no longer hard-blocks the pipeline.
    status = get_token_status(api_key)
    tokens_left = status["tokens_left"] or 0
    worst_case_cost = estimate_finder_cost(max_candidates) + 2 * estimate_product_request_cost(max_candidates)
    budget_note = None
    if tokens_left < worst_case_cost:
        if wait_for_tokens:
            budget_note = (
                f"Only {tokens_left} tokens available (worst case needs ~{worst_case_cost} if nothing is "
                "cached); wait_for_tokens=True, so this run will pause and wait for the token bucket to "
                "refill as needed rather than stopping early."
            )
        else:
            budget_note = (
                f"Only {tokens_left} tokens available (worst case needs ~{worst_case_cost} if nothing is "
                "cached); will use cached data where possible and stop early if live calls run out. "
                f"Estimated wait for full budget: {_wait_estimate(worst_case_cost - tokens_left, status['refill_rate_per_minute'])}. "
                "Pass wait_for_tokens=True to wait it out instead of stopping early."
            )
    budget = tokens_left  # tracks *live-call* budget only; cache hits are free and don't touch this

    if wait_for_tokens:
        # Pass current_budget=0 (not the locally tracked `budget`) to force a
        # fresh real-balance check every time - the local estimate can drift
        # from the real Keepa balance (actual token costs aren't always
        # exactly what estimate_finder_cost/estimate_product_request_cost
        # predict), and in wait mode correctness matters more than avoiding
        # one extra free check_token_balance call.
        budget = _wait_for_budget(api_key, estimate_finder_cost(finder_per_page), 0)

    try:
        finder, finder_cache_info = cached_find_products(
            api_key, domain=sell_domain, keyword=keyword, category_id=category_id,
            sales_rank_min=sales_rank_min, sales_rank_max=sales_rank_max,
            review_count_max=review_count_max, review_count_min=None,
            per_page=finder_per_page, price_min=price_min, price_max=price_max,
            require_amazon_out_of_stock=require_amazon_out_of_stock,
            monthly_sold_peak_min=monthly_sold_peak_min, product_type=["0"],
            force_refresh=force_refresh,
        )
    except KeepaError as exc:
        return {"candidates": [], "evaluated": 0, "error": f"Product Finder call failed: {exc}", "note": budget_note}
    if not finder_cache_info["hit"]:
        budget -= estimate_finder_cost(finder_per_page)

    found = finder["asins"]
    asins = [a for a in found if a not in excluded][:max_candidates]
    excluded_count = sum(1 for a in found if a in excluded)
    if not asins:
        note = ("Product Finder returned no ASINs for these filters." if not found else
                f"All {len(found)} Product Finder ASINs were already evaluated recently (exclude_asins).")
        return {"candidates": [], "evaluated": 0, "excluded": excluded_count, "note": note}

    try:
        sell_products, sell_cache_meta, budget = _fetch_sell_products(
            api_key, asins, sell_domain, wait_for_tokens, force_refresh, budget
        )
    except KeepaError as exc:
        return {
            "candidates": [], "evaluated": 0,
            "error": f"Product detail fetch failed (likely token budget ran out after the Finder call): {exc}",
            "note": budget_note,
        }

    results, skipped, stopped_early, budget = _evaluate_sell_products(
        api_key, sell_products, sell_cache_meta, sell_domain, price_diff_min, price_volatility_max,
        rate, wait_for_tokens, force_refresh, budget,
    )
    return {
        "candidates": results,
        "evaluated": len(sell_products),
        "matched": len(results),
        "skipped": skipped,
        "stopped_early_for_tokens": stopped_early,
        "excluded": excluded_count,
        "note": budget_note,
    }


@mcp.tool()
def find_seller_for_candidate(asin: str, domain: str = "US", force_refresh: bool = False) -> Dict[str, Any]:
    """Find who currently holds the buy box for an ASIN, so you can pull the
    rest of their catalog with expand_from_seller() ("seller mining": a
    seller who already lists one profitable Japan-import item often lists
    several - CEO's idea).

    Costs 5 tokens (not the usual 1) - this is the one place in the pipeline
    that deliberately fetches with buybox=1 to read buyBoxSellerIdHistory
    (see keepa_client.get_products()'s docstring for why that's normally
    avoided). Only call this on candidates you've already decided are worth
    digging into further (e.g. ones find_arbitrage_candidates qualified) -
    not on every search result.
    """
    api_key = _require_api_key()
    product, cache_info = cached_get_product_with_buybox(api_key, asin, domain=domain, force_refresh=force_refresh)
    if product is None:
        return {"asin": asin, "found": False, "error": f"No product found for ASIN {asin} in domain {domain}."}
    seller_id = analysis.current_buy_box_seller_id(product)
    if not seller_id:
        return {
            "asin": asin, "found": False,
            "note": "No qualifying buy box seller on file (out of stock, or won by a brand-new/unknown seller).",
            "_cache": cache_info,
        }
    return {"asin": asin, "found": True, "seller_id": seller_id, "domain": domain.upper(), "_cache": cache_info}


@mcp.tool()
def find_other_sellers_for_candidate(
    asin: str, domain: str = "US", max_sellers: int = 5, force_refresh: bool = False
) -> Dict[str, Any]:
    """Amazon's "Other sellers on Amazon" list for an ASIN: every current
    marketplace offer's seller, not just the single buy-box winner (that's
    find_seller_for_candidate). One qualified candidate can surface several
    sellers worth mining at once via expand_from_seller() - CEO's idea, to
    grow the pool of sellers under investigation faster than one-at-a-time.

    Cost isn't pinned down as precisely as buybox's confirmed 5x (public
    Keepa docs only say offers add tokens beyond the base 1/product, no
    exact number) - budgeted conservatively via
    estimate_offers_product_request_cost(). Same rule as
    find_seller_for_candidate: only call this on candidates already worth
    digging into, not on every search result.
    """
    api_key = _require_api_key()
    product, cache_info = cached_get_product_with_offers(api_key, asin, domain=domain, force_refresh=force_refresh)
    if product is None:
        return {"asin": asin, "found": False, "error": f"No product found for ASIN {asin} in domain {domain}."}
    seller_ids = analysis.distinct_seller_ids(product)[:max_sellers]
    if not seller_ids:
        return {
            "asin": asin, "found": False, "seller_ids": [],
            "note": "No third-party sellers on file for this ASIN.",
            "_cache": cache_info,
        }
    return {
        "asin": asin, "found": True, "seller_ids": seller_ids,
        "domain": domain.upper(), "_cache": cache_info,
    }


def enrich_qualified_candidates_with_offer_details(
    entries: List[Dict[str, Any]],
    domain: str = "US",
    wait_for_tokens: bool = True,
    force_refresh: bool = False,
) -> Dict[str, int]:
    """合格候補(entries)の各要素にentry['competitor_stock_total']を追加する
    (ライブな出品の在庫数合計 - analysis.total_live_stock())。

    v2(前回はセラー数もこの関数で取得していたが、実データ検証の結果
    stats.totalOfferCountから無料で正確に取得できると判明したため、
    セラー数の役目はkeepa_mcp/server.pyの_summarize_product()経由の
    無料パスに移した - keepa_mcp/analysis.pyのtotal_offer_count()参照。
    CEO: 「セラー数が38となっていますが、keepaで直接見た値と明らかに
    違います」への対応)。この関数に残るのは、真にoffers=N&stock=1相当の
    コストが必要な在庫情報のみ。

    CEO: 「在庫の数...も取得して表示してください」。通常の商品取得1
    トークン/件に対し約10〜11トークン/件かかる
    (estimate_offers_and_stock_product_request_cost()、正確な計算式が
    非公開のため保守的な見積もり) - 呼び出し側は必ずtier=='pass'の候補
    (evaluation['qualified'])だけを渡すこと。この関数自体はtierで
    フィルタしない。

    内部ヘルパーとしてFastMCPには登録しない(@mcp.tool()を付けない) -
    daily_scan.py/netsea_sourcing.pyから直接呼ぶパイプライン内部の処理で、
    LLMが対話的に呼ぶツールではないため。

    entriesを直接書き換える(mutates in place)。1件のKeepaError(不正なASIN
    等)で全体を止めず、その候補のcompetitor_stock_totalはNoneのまま次へ進む
    (netsea_sourcing.pyのJAN照合ループと同じ方針)。

    Returns: {'enriched': 成功件数, 'failed': 失敗件数}
    """
    api_key = _require_api_key()
    needed = estimate_offers_and_stock_product_request_cost(1)
    enriched = failed = 0
    for entry in entries:
        asin = entry.get("asin")
        if not asin:
            continue
        if wait_for_tokens:
            _wait_for_budget(api_key, needed, 0)
        try:
            product, _cache_info = cached_get_product_with_offers(
                api_key, asin, domain=domain, include_stock=True, force_refresh=force_refresh,
            )
        except KeepaError:
            entry["competitor_stock_total"] = None
            failed += 1
            continue
        if product is None:
            entry["competitor_stock_total"] = None
            failed += 1
            continue
        entry["competitor_stock_total"] = analysis.total_live_stock(product)
        enriched += 1
    return {"enriched": enriched, "failed": failed}


def recompute_seller_count(asin: str, domain: str = "US", force_refresh: bool = True) -> Optional[int]:
    """1件のASINについて、通常の商品取得(1トークン、offers=N不要)から
    セラー数(stats.totalOfferCount)だけを再計算する。CandidateDetailPage.jsx
    の「再取得」ボタン専用 - 既存DBに残っている(offers配列の水増しバグによる)
    誤った値を、CEOが個別に押した時点で正しい値に上書きするために使う
    (scripts/backfill_seller_count.pyの一括版とは別に、個別の手動再取得用)。
    force_refresh=True既定: ボタンを押したのに古いキャッシュ値を返さないため。
    """
    api_key = _require_api_key()
    products, _cache_meta = cached_get_products(api_key, domain=domain, asins=[asin], force_refresh=force_refresh)
    if not products:
        return None
    return analysis.total_offer_count(products[0])


@mcp.tool()
def get_product_history(asin: str, domain: str = "US", force_refresh: bool = False) -> Dict[str, Any]:
    """Price and sales-rank time series for one ASIN, for
    CandidateDetailPage's on-demand history chart (CEO explicitly wants this
    button-triggered, never fetched automatically - see
    keepa-csv-dashboard/scripts/product_history_cli.py, which is the only
    caller). Uses get_products(..., history=True) via
    cached_get_product_with_history() - cached separately from the plain
    product cache since it carries the full CSV arrays.

    Keepa exposes price history (new/Amazon/buy-box-with-shipping) but not a
    literal "units sold" time series - sales rank (lower = selling better)
    is the standard proxy used instead, returned here as `rank_history`.

    Cost: per the existing token-cost notes in keepa_client.py, `history`
    is not believed to add cost beyond the base 1 token/product (unlike
    buybox=1's confirmed 5x) - not independently re-confirmed for `history`
    specifically, but this tool is only ever called on a single already-
    qualified/interesting ASIN by explicit user action, not in bulk.
    """
    api_key = _require_api_key()
    product, cache_info = cached_get_product_with_history(api_key, asin, domain=domain, force_refresh=force_refresh)
    if product is None:
        return {"asin": asin, "found": False, "error": f"No product found for ASIN {asin} in domain {domain}."}

    price_divisor = CURRENCY_DIVISOR.get(domain.upper(), 100)
    return {
        "asin": asin,
        "found": True,
        "domain": domain.upper(),
        "price_history": {
            "new": analysis.csv_time_series(product, CsvType.NEW, price_divisor),
            "amazon": analysis.csv_time_series(product, CsvType.AMAZON, price_divisor),
            "buy_box_shipping": analysis.csv_time_series(product, CsvType.BUY_BOX_SHIPPING, price_divisor),
        },
        "rank_history": analysis.csv_time_series(product, CsvType.SALES, 1.0),
        "_cache": cache_info,
    }


@mcp.tool()
def expand_from_seller(
    seller_id: str,
    domain: str = "US",
    max_candidates: int = 30,
    price_diff_min: float = 0.4,
    price_volatility_max: Optional[float] = None,
    sell_domain: str = "US",
    usd_to_jpy: Optional[float] = None,
    force_refresh: bool = False,
    wait_for_tokens: bool = False,
    exclude_asins: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Seller-mining: given a seller id (see find_seller_for_candidate), pull
    their storefront ASIN list (1 token, up to 100,000 ASINs on file - Keepa
    doesn't charge extra for the storefront data) and run every one of them
    through the same US-price -> JP cross-check -> price-gap pipeline as
    find_arbitrage_candidates() - just skipping the keyword Finder step,
    since the ASINs already come from a seller known to be worth digging
    into (e.g. one who already sells a qualified Japan-import candidate).

    Cost: ~1 (seller lookup, free on cache hit) + up to 2*max_candidates
    (US + JP product detail, same as find_arbitrage_candidates).

    Args: see find_arbitrage_candidates() for price_diff_min/
    price_volatility_max/sell_domain/usd_to_jpy/force_refresh/
    wait_for_tokens - identical semantics. There's no keyword/category/rank/
    review filtering here since there's no Finder call; every ASIN the
    seller lists gets evaluated, up to max_candidates (Keepa's asinList is
    "sorted by freshest first", so the first max_candidates are their most
    recently-verified listings).

    exclude_asins: ASINs evaluated recently (daily_scan passes the last 30
    days). They're dropped from the storefront list *before* taking
    max_candidates, so re-mining a seller walks deeper into their catalog
    instead of re-evaluating the same freshest-first top N every time.
    """
    api_key = _require_api_key()
    rate = usd_to_jpy if usd_to_jpy is not None else settings.usd_to_jpy

    status = get_token_status(api_key)
    tokens_left = status["tokens_left"] or 0
    worst_case_cost = estimate_seller_lookup_cost(1) + 2 * estimate_product_request_cost(max_candidates)
    budget_note = None
    if tokens_left < worst_case_cost:
        if wait_for_tokens:
            budget_note = (
                f"Only {tokens_left} tokens available (worst case needs ~{worst_case_cost} if nothing is "
                "cached); wait_for_tokens=True, so this run will pause and wait for the token bucket to "
                "refill as needed rather than stopping early."
            )
        else:
            budget_note = (
                f"Only {tokens_left} tokens available (worst case needs ~{worst_case_cost} if nothing is "
                "cached); will use cached data where possible and stop early if live calls run out. "
                f"Estimated wait for full budget: {_wait_estimate(worst_case_cost - tokens_left, status['refill_rate_per_minute'])}. "
                "Pass wait_for_tokens=True to wait it out instead of stopping early."
            )
    budget = tokens_left

    if wait_for_tokens:
        budget = _wait_for_budget(api_key, estimate_seller_lookup_cost(1), 0)

    try:
        sellers, seller_cache_info = cached_get_sellers(
            api_key, [seller_id], domain=domain, storefront=True, force_refresh=force_refresh
        )
    except KeepaError as exc:
        return {"candidates": [], "evaluated": 0, "error": f"Seller lookup failed: {exc}", "note": budget_note}
    if not seller_cache_info["hit"]:
        budget -= estimate_seller_lookup_cost(1)

    seller_info = sellers.get(seller_id)
    if not seller_info:
        return {"candidates": [], "evaluated": 0, "error": f"No seller found for id {seller_id!r} in domain {domain}.", "note": budget_note}

    storefront = seller_info.get("asinList") or []
    excluded = set(exclude_asins or [])
    fresh = [a for a in storefront if a not in excluded]
    excluded_count = len(storefront) - len(fresh)
    asins = fresh[:max_candidates]
    if not asins:
        return {
            "candidates": [], "evaluated": 0,
            "seller_id": seller_id, "seller_name": seller_info.get("sellerName"),
            "excluded": excluded_count,
            "note": ("All storefront ASINs were already evaluated recently." if storefront
                     else "Seller has no storefront ASINs on file."),
        }

    try:
        sell_products, sell_cache_meta, budget = _fetch_sell_products(
            api_key, asins, sell_domain, wait_for_tokens, force_refresh, budget
        )
    except KeepaError as exc:
        return {
            "candidates": [], "evaluated": 0,
            "error": f"Product detail fetch failed (likely token budget ran out after the seller lookup): {exc}",
            "note": budget_note,
        }

    results, skipped, stopped_early, budget = _evaluate_sell_products(
        api_key, sell_products, sell_cache_meta, sell_domain, price_diff_min, price_volatility_max,
        rate, wait_for_tokens, force_refresh, budget,
    )
    return {
        "seller_id": seller_id,
        "seller_name": seller_info.get("sellerName"),
        "candidates": results,
        "evaluated": len(sell_products),
        "matched": len(results),
        "skipped": skipped,
        "stopped_early_for_tokens": stopped_early,
        "note": budget_note,
        "excluded": excluded_count,
    }


# _evaluate_sell_products()'s price_diff_rate lower bound: sell_jpy >= 0 and
# cost_jpy > 0 means (sell_jpy - cost_jpy) / cost_jpy can never go below -1.
# Passing well under that guarantees investigate_asin() never drops its one
# ASIN into `skipped` for a "diff rate too low" reason - a manual lookup
# should always get a real profit calc, even (especially) a negative one.
_ALWAYS_PASS_PRICE_DIFF_MIN = -10.0


@mcp.tool()
def investigate_asin(asin: str, sell_domain: str = "US", usd_to_jpy: Optional[float] = None,
                      force_refresh: bool = False, wait_for_tokens: bool = False) -> Dict[str, Any]:
    """Manually investigate one specific ASIN the user is curious about -
    CEO: "ASIN指定で調査する入力UIを追加できますか？". Same US-price -> JP
    cross-check pipeline as find_arbitrage_candidates()/expand_from_seller(),
    just skipping both the Finder keyword search and the seller-storefront
    step entirely - there's exactly one ASIN to evaluate, given directly.

    Unlike find_arbitrage_candidates()/expand_from_seller(), the price-gap
    filter is effectively disabled (see _ALWAYS_PASS_PRICE_DIFF_MIN) so this
    always returns a real profit calculation for the ASIN, whatever it is -
    "this isn't profitable" is itself a useful answer to a manual lookup,
    not something to filter away. price_volatility_max stays disabled too
    (matches every other tool here - CEO's standing decision).

    Cost: up to 2 tokens (1 US + 1 JP product fetch, less on a cache hit).

    Args: see find_arbitrage_candidates() for sell_domain/usd_to_jpy/
    force_refresh/wait_for_tokens - identical semantics.
    """
    api_key = _require_api_key()
    rate = usd_to_jpy if usd_to_jpy is not None else settings.usd_to_jpy
    budget = get_token_status(api_key)["tokens_left"] or 0

    if wait_for_tokens:
        budget = _wait_for_budget(api_key, estimate_product_request_cost(1), 0)

    try:
        sell_products, sell_cache_meta, budget = _fetch_sell_products(
            api_key, [asin], sell_domain, wait_for_tokens, force_refresh, budget
        )
    except KeepaError as exc:
        return {"asin": asin, "found": False, "error": f"Product detail fetch failed: {exc}"}

    if not sell_products:
        return {"asin": asin, "found": False, "error": f"No product found for ASIN {asin} in domain {sell_domain}."}

    results, skipped, stopped_early, budget = _evaluate_sell_products(
        api_key, sell_products, sell_cache_meta, sell_domain,
        _ALWAYS_PASS_PRICE_DIFF_MIN, None, rate, wait_for_tokens, force_refresh, budget,
    )
    return {
        "candidates": results,
        "evaluated": len(sell_products),
        "matched": len(results),
        "skipped": skipped,
        "stopped_early_for_tokens": stopped_early,
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
