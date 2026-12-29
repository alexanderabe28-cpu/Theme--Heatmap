"""Logiktests ohne Netz. Aufruf: pytest -q test_leader_tree.py"""
import numpy as np
import pandas as pd
import pytest

import leader_tree as lt

# (Wk, Mth, Score) aus Steve Jacobs' Post vom Dezember 2026
JACOBS = [(97, 83, 89.7), (90, 82, 85.9), (83, 85, 84.0), (73, 85, 78.8),
          (99, 93, 96.0), (91, 94, 92.5), (71, 52, 60.8), (88, 60, 72.7),
          (99, 79, 88.4), (56, 53, 54.5), (60, 70, 64.8), (72, 91, 80.9)]


@pytest.mark.parametrize("wk,mth,want", JACOBS)
def test_score_matches_screenshot(wk, mth, want):
    # seine Raenge sind im Bild gerundet
    assert lt.score(wk, mth) == pytest.approx(want, abs=0.1)


def _frame():
    rows = []
    for g, (sec, the, ind, w, m) in enumerate([
            ("Tech", "Hard", "A", 9, 20), ("Tech", "Hard", "B", 1, 15),
            ("Tech", "Soft", "C", 7, 3), ("Health", "Bio", "D", -4, -6)]):
        for k in range(4):
            rows.append(dict(
                Ticker=f"T{g}{k}", Name="x", Exchange="NYSE", Sector=sec, Theme=the,
                Industry=ind, MarketCap=(k + 1) * 1e9, RS=90, Stage=2, Price=100,
                SMA50=90, SMA200=80, **{"Perf1W%": w + k * .1, "Perf1M%": m,
                "Chg%": 1.0, "ATRx50": 2.0, "AVOL$": 1e8, "FromHigh%": -3.0}))
    return pd.DataFrame(rows)


def test_gate_and_order():
    t = lt.build_tree(_frame(), lt.GroupRules(min_wk=60))
    assert list(t["industries"]["Industry"]) == ["A", "C"]
    assert list(t["leaders"]["Ticker"])[:4] == ["T03", "T02", "T01", "T00"]


def test_ranks_are_per_level():
    g = lt.build_tree(_frame())["groups"]
    for lv in lt.LEVELS:
        assert g[lv]["Wk"].max() == 99 and g[lv]["Wk"].min() == 0


def test_leader_filters():
    df = _frame()
    df.loc[df.Ticker == "T00", "RS"] = 50
    df.loc[df.Ticker == "T01", "FromHigh%"] = -40
    df.loc[df.Ticker == "T02", "RS"] = np.nan
    assert set(lt.build_tree(df)["leaders"]["Ticker"]) == {"T03"}


def test_parent_gate():
    t = lt.build_tree(_frame(), lt.GroupRules(min_wk=0, min_parent=50))
    assert "Health" not in set(t["industries"]["Sector"])


def test_empty_result():
    t = lt.build_tree(_frame(), lt.GroupRules(min_score=100))
    assert t["industries"].empty and t["leaders"].empty


def test_every_industry_has_a_theme():
    yahoo, themes = lt.load_groups()
    assert not themes["Industry"].duplicated().any()
    assert set(yahoo["Industry"]) <= set(themes["Industry"])
