# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 法人・資金に関わる判断をする前に

この事業は株式会社ポチワールド（法人）名義で運営中だが、**オリックス銀行での不動産購入が確定次第、個人（福地菜央）の個人事業主へ移管する方針**（融資審査上、法人を不動産賃貸業専業に保つため）。移管のトリガー・実務チェックリスト、法人の財務状況に関わる判断をする際は、必ず以下を参照すること：

- `/Users/masaki/local/github/_shared/entity-policy.md`
- `/Users/masaki/local/github/_shared/corporate-finance.md`

## 「メール確認して」と言われたら

必ず `.claude/skills/mail-check/SKILL.md`（スキル `mail-check`）の手順で、SD・TNK・Amazonのメールを
在庫台帳（`stock_ledger.py`、AWSのDB）に取り込み、領収書を整理してから報告する。要約だけで終わらせない。
在庫・便の中身・次の発注を聞かれたら、メールを探さずAWSで `stock_ledger.py stock` を見る。
「在庫状況」「入庫は進んでる？」「どれが買える状態？」はスキル `fba-status`（`fba_status.py`）、
レビュー依頼はスキル `review-request`（予行演習→CEO承認→送信。自動では送らない）。
**DBはAWSのもの（`/home/ubuntu/work/amazon-fba/keepa-csv-dashboard/keepa_imports.sqlite3`）が唯一の正本で、ローカルのsqliteは古いコピーなので使わない。**

## SD仕入れ先から出品候補を探すとき

「〇〇（SD業者名）で候補を探して」等と言われたら、`.claude/skills/supplier-search/SKILL.md`（スキル `supplier-search`）の手順で進める。
**SDはTurnstileがあるためログイン済みのChrome必須。KeepaはAPI不使用—製品ビューア（https://keepa.com/#!viewer）にASINを一括投入しCSVエクスポートする（`mcp__claude-in-chrome__*` で自動化済み）。**
合格基準: ROI ≥ 20%（`ops_finance.py` の `MIN_ROI_PCT` と一致）。合格候補はAWS DBの `agent_candidates` に登録する。

## 自動価格設定（ダイナミックプライシング）の設定・更新

出品の全SKUを`1293652560402-COMPETITIVE_BUYBOX`ルールに紐付け、最低・最高価格を決める手順は
`.claude/skills/pricing-rule/SKILL.md`（スキル`pricing-rule`）。ローカルの`pricing_rule.py`で、
検証→反映→確認の順に行う。最低価格＝バイボックスと損益分岐点の真ん中（CEO合意 2026-10-10）。

## What this is

A Japan→North America Amazon arbitrage research tool: find products cheap on Amazon.co.jp that
resell at a meaningful markup on Amazon.com, using the Keepa API for pricing/rank data. The
codebase has two generations living side by side:

- **Legacy pipeline** (`main.py`, `us_amazon.py`, `jp_amazon.py`, `fetch_keepa.py`,
  `parse_*.py`): scrapes US Amazon search results, cross-references JP price by scraping
  Amazon.co.jp. Fragile (HTML scraping, IP-block risk) and effectively superseded — treat as
  reference/legacy, not the primary system to extend.
- **Current system** (`keepa_mcp/` + `daily_scan.py` + `ops_finance.py` +
  `send_daily_digest.py` + `keepa-csv-dashboard/`): Keepa-API-only, no scraping. This is what's
  actively developed and deployed. New work should go here unless explicitly asked otherwise.

## Commands

Root Python environment:
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in KEEPA_API_KEY etc.
```

Tests (root-level `unittest`/`pytest` suite — `test_fba_agent.py`, `test_notify.py`):
```bash
make test                       # creates .venv, installs requirements-dev.txt, runs pytest
.venv/bin/python -m pytest -q   # if the venv/deps already exist
.venv/bin/python -m pytest test_notify.py -q          # single file
.venv/bin/python -m pytest test_fba_agent.py::TestMapKeepaProduct -q   # single class
```
There is no lint config in this repo (no ruff/flake8/eslint config committed) — don't invent one.

Current agent pipeline (the thing actually worth running):
```bash
.venv/bin/python daily_scan.py                     # one scan cycle: pool keyword -> Keepa search -> real-margin filter -> save (no immediate notify)
.venv/bin/python daily_scan.py --seed-from-favorites   # pull keyword candidates from favorites (free, no Keepa tokens)
.venv/bin/python daily_scan.py --expand "HARIO"        # expand one keyword via Keepa category tree (costs tokens)
.venv/bin/python daily_scan.py --list-keywords         # inspect the keyword pool
./scripts/run_all_day.sh                            # loop daily_scan.py continuously, paced to the token refill rate
.venv/bin/python send_daily_digest.py --dry-run     # preview the LINE digest without sending
```
Note the `mcp` package requires `.venv/bin/python`, not bare `python3` — the system interpreter
doesn't have it installed, so anything importing `keepa_mcp` (`daily_scan.py`,
`send_daily_digest.py`) must run through the venv.

Dashboard (React + Vite, dev only — talks to `sqlite_api_server.py` on :8001 via the Vite proxy):
```bash
cd keepa-csv-dashboard && npm install && npm run dev
python3 sqlite_api_server.py     # separate terminal; stdlib http.server, no deps beyond stdlib
```
Production build (`npm run build`) is served directly by `sqlite_api_server.py` itself if
`keepa-csv-dashboard/dist/` exists — see "Deployment" below. `sqlite_api_server.py` deliberately
avoids `python-dotenv` (parses `.env` itself) since it's meant to run under plain system
`python3` where dev-only deps may be absent.

MCP server standalone (mostly for debugging — normally Claude Code loads it automatically via
`.mcp.json`):
```bash
.venv/bin/python -m keepa_mcp.server
```

## Architecture

### `keepa_mcp/` — the Keepa API layer, exposed as both an MCP server and a plain library
- `keepa_client.py`: raw Keepa HTTP calls + token-cost estimators. Notable landmines already
  paid for so you don't have to re-discover them: Product Finder needs `perPage>=50` or Keepa
  400s; `offers=0` 400s (omit the param entirely instead); `buybox=1` is **5 tokens/product
  instead of 1** (only used narrowly in `find_seller_for_candidate`, never in the main pipeline).
- `cached_ops.py`: per-key SQLite-cached wrappers (`keepa_mcp/cache.sqlite3`, gitignored) around
  every `keepa_client` call, with distinct TTLs per data kind (`config.py`: product/finder
  6h, category 30d, seller 24h). Every wrapper returns `(data, cache_info)` so callers can tell
  fresh from cached.
- `analysis.py`: pure functions turning a raw Keepa product dict into the metrics the pipeline
  cares about (price, volatility, rank, weight, fees, seller id from `buyBoxSellerIdHistory`).
- `server.py`: the MCP tools (`check_token_balance`, `search_category`, `expand_keyword`,
  `find_candidates`, `find_arbitrage_candidates`, `find_seller_for_candidate`,
  `expand_from_seller`, etc.). `find_arbitrage_candidates` (US Finder search -> per-ASIN detail
  -> JP cross-check by ASIN -> price-gap filter) and `expand_from_seller` (a seller's storefront
  ASINs -> same evaluation, skipping the Finder step) share their per-ASIN evaluation logic via
  `_fetch_sell_products`/`_evaluate_sell_products` — extend both by editing those, not by
  duplicating the loop again.
- Cross-domain product matching is **by ASIN**, not UPC/EAN, per explicit product decision — ASINs
  aren't guaranteed to be shared across marketplaces, so a real fraction of candidates get
  correctly dropped as "not found in JP catalog." This is known and intentional, not a bug to fix.
- `wait_for_tokens=True` (used by `daily_scan.py`/cron, not interactive use) polls the real
  balance and blocks rather than failing on 429 — necessary because the token bucket refill rate
  can be as low as 1/min with a 60-token cap, so a single search can outrun the whole bucket.

### `ops_finance.py` — the real-money layer on top of raw Keepa data
Owns `keepa-csv-dashboard/keepa_imports.sqlite3` (shared with the dashboard backend — see below)
and turns `keepa_mcp` output into decisions:
- `evaluate_mcp_candidates()`: applies FBA/referral fees + international shipping to get real
  unit profit, not just the gross Keepa price gap; also computes real profit for coarse-filter
  rejects when both prices were already fetched (not for reasons where they weren't — that's a
  cost/completeness tradeoff, not an oversight).
- Keyword pool (`keyword_pool` table): `pick_next_keyword()`/`record_keyword_used()` drive
  `daily_scan.py`'s keyword selection (least-recently-used). Seeded from favorites' brand/category
  fields, filtered against Amazon's own top-level department names and Japanese-script text
  (`_is_searchable_keyword`) — both are useless as Keepa title-search terms and were verified live
  to return zero Finder results / never match.
- `agent_candidates`/`agent_runs`: what the dashboard's Agent page reads. A run's `status` column
  (`running`/`completed`/`failed`) is written *before* the Keepa calls start, then updated — this
  is how the dashboard shows a live "search in progress" state.
- Digest (`digest_state` table + `build_daily_digest_message`): `daily_scan.py` never sends a
  notification itself; `send_daily_digest.py` (cron, twice daily) sends everything accumulated
  since the last digest in one LINE message. This split was an explicit decision — don't
  reintroduce per-run notifications.
- Seller mining (`seller_pool` table, `daily_scan.py`): "a seller selling one good Japan-sourced
  product often sells several" — when a candidate qualifies, its other marketplace sellers
  (`keepa_mcp.server.find_other_sellers_for_candidate`, offers-based, ~7 tokens) are registered
  into `seller_pool`, and a pooled seller's own storefront (`expand_from_seller`, 1 token/seller)
  gets run through the same qualify pipeline (`source_type='seller'` in `agent_candidates`).
  **Seller discovery and mining both run only in the nightly window** (`--seller-mining`, JST
  1–4am by default via `scripts/run_all_day.sh`; 4–8am the same loop runs the once-a-day
  `price_strategy.py fetch` competitor check first, so the two never compete for Keepa tokens), never inline during a daytime keyword-search
  cycle — `run_daily_scan()` only searches/evaluates/persists, full stop. Each night,
  `run_seller_mining_cycle()` first calls `discover_sellers_for_pending_candidates()` (finds
  daytime candidates not yet seller-registered, `seller_pool.seed_asin` marks "already handled"),
  then mines one pooled seller LRU-style (`pick_next_seller()`), then chains: registers (but
  doesn't immediately mine) that seller's own top candidate's sellers. Registration has no per-seller
  token cost beyond the one offers call, so it registers every live seller found, not just a few —
  only the mining step (which does cost tokens) is throttled to one seller per night cycle.

### `keepa-csv-dashboard/` — React dashboard, stdlib Python backend
Frontend (`src/*.jsx`) talks only to `sqlite_api_server.py`'s `/api/*` routes (`src/db.js`), never
to Keepa directly. Four pages: CSV import analysis (`App.jsx`), manual Keepa Finder search
(`KeepaFinderPage.jsx`), the automated agent's findings (`AgentPage.jsx` — human reviews and
manually promotes to favorites, no auto-favoriting by design), and the keyword pool
(`KeywordPoolPage.jsx`). `sqlite_api_server.py` is the single source of truth for the DB schema
on the dashboard side and duplicates `ops_finance.py`'s table definitions/migrations
independently (same tables, same `keepa_imports.sqlite3` file, two Python entry points that don't
import each other) — when changing a shared table's schema, update both places.

### Deployment
Runs on an AWS Lightsail instance (small, ~412MB RAM — mind memory when adding always-on
processes) via systemd: `fba-dashboard.service` (`sqlite_api_server.py`, also serves
`keepa-csv-dashboard/dist/` directly when present, so no separate Node/nginx process is needed
for the SPA itself — nginx in front is just for Basic Auth) and `fba-scan-loop.service`
(`scripts/run_all_day.sh`, loops `daily_scan.py` paced to the Keepa refill rate). `send_daily_digest.py`
and `sp_api_sync.py` (Orders/OrderItems/Finances/FBA Inventory sync for the `#finance` dashboard
page, every 3h) run from cron, not systemd. The scan loop's "stop" is soft by design: a flag file
(`.scan_loop_stop_requested`, checked between cycles) prevents the *next* cycle rather than
killing an in-flight one, so tokens already spent aren't wasted — the dashboard's stop/resume
buttons and `control_scan_loop()` in `sqlite_api_server.py` implement this, not `systemctl stop`.
