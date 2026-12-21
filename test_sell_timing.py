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
