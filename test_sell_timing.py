import sell_timing as st


def test_levels():
    L = [[9.98, 3, 35], [13.88, 1, 10]]
    assert st.judge(L, 300, 9.0)['level'] == 3            # 安い他社なし → 今
    assert st.judge([[9.98, 3, 15]], 300, 11.0)['level'] == 2   # 1.5日分 → 売り時
    assert st.judge(L, 300, 11.0)['level'] == 1           # 3.5日分 → もうすぐ
    assert st.judge([[11.0, 3, 81]], 300, 11.97)['level'] == 0  # 8.1日分 → 待ち
    r = st.judge(L, 300, 11.0)
    assert r['above'][0] == 13.88 and r['cheaper'] == 35


def test_unknown_market_is_wait():
    assert st.judge([[9.0, 1, 5]], None, 10.0)['level'] == 0


def test_item_target_price_overrides_breakeven_margin(tmp_path, monkeypatch):
    import json
    import sqlite3
    import sell_timing as st
    db = tmp_path / 't.sqlite3'
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE breakeven_daily (snapshot_on TEXT, asin TEXT, breakeven_usd REAL)')
    conn.execute('CREATE TABLE competitor_layers (fetched_on TEXT, asin TEXT, monthly_sold INTEGER, layers_json TEXT)')
    conn.execute("INSERT INTO breakeven_daily VALUES ('2026-12-23', 'A', 8.80)")
    conn.execute("INSERT INTO competitor_layers VALUES ('2026-12-23', 'A', 300, ?)", (json.dumps([[9.98, 2, 33], [13.88, 1, 4]]),))
    monkeypatch.setattr(st, 'WATCH', {'A': 'ダークフォグ'})
    monkeypatch.setattr(st, 'TARGET_PRICE', {'A': 11.00})
    line = st.summary_lines(conn)[0]
    assert '$11.00より安い他社 33個' in line   # 損益分岐+$1($9.80)ではなく$11で判定
