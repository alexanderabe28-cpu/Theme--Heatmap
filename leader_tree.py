"""Leader-Baum: fuehrende Aktien in fuehrenden Gruppen (Logik, ohne Streamlit).

Nachbau der Struktur von Steve Jacobs' "Leading Stocks in Leading Groups":
Sektor > Theme > Industrie > Aktien, auf jeder Ebene mit Wk, Mth und Score.

    Wk / Mth   Rang 0-99 der Gruppe gegen alle Gruppen DERSELBEN Ebene, aus dem
               Median der 1-Wochen- bzw. 1-Monats-Performance der Mitglieder
    Score      sqrt(Wk * Mth), geometrisches Mittel. Aus seinem Screenshot
               zurueckgerechnet; bestraft Gruppen, die nur in einem Fenster
               stark sind.

Eigene Annahmen, weil Jacobs sie nicht veroeffentlicht: Median statt Mittelwert,
Universum ab 1 Mrd $, die Leader-Kriterien (LeaderRules) und die Themes fuer
Gruppen, die im Screenshot nicht vorkamen (industry_themes.csv).
"""
from __future__ import annotations

import os
from dataclasses import dataclass

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
THEME_FILE = os.path.join(BASE, "industry_themes.csv")
YAHOO_FILE = os.path.join(BASE, "data", "universe", "yahoo_industry.csv")
LEVELS = ["Sector", "Theme", "Industry"]


@dataclass(frozen=True)
class GroupRules:
    min_cap: float = 1e9      # Universum fuer die Raenge
    min_n: int = 3            # Mindestzahl Titel je Gruppe
    min_wk: float = 70        # Industrie: Wochenrang (im Screenshot alle > 70)
    min_mth: float = 0        # Industrie: Monatsrang
    min_score: float = 0      # Industrie: Score
    min_parent: float = 0     # Sektor UND Theme: Score


@dataclass(frozen=True)
class LeaderRules:
    min_rs: float = 80        # IBD-RS aus dem Nachtlauf
    stage2: bool = True       # Kurs ueber steigendem SMA200
    ma_stack: bool = True     # Kurs > SMA50 > SMA200
    max_from_high: float = 15 # hoechstens x % unter dem 52-Wochen-Hoch
    min_dvol: float = 20e6    # Ø-Dollar-Umsatz 20 Tage
    max_atrx50: float | None = None   # ATR-Vielfaches ueber SMA50
    up_day: bool = False      # nur Titel mit Tagesplus


def rank99(s: pd.Series) -> pd.Series:
    """Rang 0-99, bester Wert 99 (gleiche Regel wie scanner/scan.py)."""
    n = int(s.notna().sum())
    if n < 2:
        return pd.Series(99.0, index=s.index).where(s.notna())
    return ((s.rank(method="average") - 1) / (n - 1) * 99).round()


def score(wk, mth):
    """Geometrisches Mittel. Rang 0 zaehlt als 1, sonst waere der Score 0,
    egal wie stark das andere Fenster ist."""
    return np.sqrt(np.maximum(wk, 1) * np.maximum(mth, 1)).round(1)


def attach_groups(snap: pd.DataFrame, yahoo: pd.DataFrame,
                  themes: pd.DataFrame) -> pd.DataFrame:
    """Snapshot um Yahoo-Sektor/-Industrie und Theme ergaenzen. Titel ohne
    Zuordnung fallen raus; Industrien ohne Theme bilden ein eigenes."""
    y = yahoo.drop_duplicates("Ticker").set_index("Ticker")
    df = snap.drop(columns=["Sector", "Industry"], errors="ignore").copy()
    df["Sector"] = df["Ticker"].map(y["Sector"])
    df["Industry"] = df["Ticker"].map(y["Industry"])
    df = df[df["Industry"].notna()]
    th = themes.drop_duplicates("Industry").set_index("Industry")["Theme"]
    df["Theme"] = df["Industry"].map(th).fillna(df["Industry"])
    return df


def group_table(rows: pd.DataFrame, level: str, min_n: int) -> pd.DataFrame:
    """Raenge einer Ebene. Index = Pfad bis zur Ebene."""
    keys = LEVELS[:LEVELS.index(level) + 1]
    g = rows.groupby(keys)
    t = pd.DataFrame({"n": g.size(), "med_w": g["Perf1W%"].median(),
                      "med_m": g["Perf1M%"].median()})
    t = t[t["n"] >= min_n].copy()
    t["Wk"], t["Mth"] = rank99(t["med_w"]), rank99(t["med_m"])
    t["Score"] = score(t["Wk"], t["Mth"])
    return t


def leader_mask(df: pd.DataFrame, r: LeaderRules) -> pd.Series:
    m = (df["RS"] >= r.min_rs) & (df["AVOL$"] >= r.min_dvol) \
        & (df["FromHigh%"] >= -r.max_from_high)
    if r.stage2:
        m &= df["Stage"] == 2
    if r.ma_stack:
        m &= (df["Price"] > df["SMA50"]) & (df["SMA50"] > df["SMA200"])
    if r.max_atrx50 is not None:
        m &= df["ATRx50"] <= r.max_atrx50
    if r.up_day:
        m &= df["Chg%"] > 0
    return m


def build_tree(df: pd.DataFrame, gr: GroupRules = GroupRules(),
               lr: LeaderRules = LeaderRules()) -> dict:
    """df aus attach_groups(). Liefert
        groups    {Ebene: Tabelle mit n, med_w, med_m, Wk, Mth, Score}
        industries  bestandene Industrien (mit Sektor-/Theme-Score, leaders)
        leaders   Leader in diesen Industrien, in Baumreihenfolge
    Reihenfolge je Ebene nach Score, Aktien nach Boersenwert."""
    rows = df[(df["MarketCap"] >= gr.min_cap) & df["Perf1W%"].notna()
              & df["Perf1M%"].notna()]
    groups = {lv: group_table(rows, lv, 1 if lv == "Sector" else gr.min_n)
              for lv in LEVELS}
    ind = groups["Industry"].reset_index()
    sec = groups["Sector"]["Score"]
    ind["SecScore"] = ind["Sector"].map(sec)
    # Theme unter min_n: Score der Industrie gibt es dann auch nicht
    the = groups["Theme"]["Score"]
    ind["ThemeScore"] = [the.get((s, t), np.nan)
                         for s, t in zip(ind["Sector"], ind["Theme"])]
    ok = ((ind["Wk"] >= gr.min_wk) & (ind["Mth"] >= gr.min_mth)
          & (ind["Score"] >= gr.min_score) & (ind["SecScore"] >= gr.min_parent)
          & (ind["ThemeScore"] >= gr.min_parent))
    ind = ind[ok]
    lead = rows[leader_mask(rows, lr)]
    cnt = lead.groupby(LEVELS).size()
    ind["leaders"] = [int(cnt.get(k, 0)) for k in
                      zip(ind["Sector"], ind["Theme"], ind["Industry"])]
    order = ["SecScore", "Sector", "ThemeScore", "Theme", "Score", "Industry"]
    asc = [False, True, False, True, False, True]
    ind = ind.sort_values(order, ascending=asc).reset_index(drop=True)
    pos = {k: i for i, k in enumerate(
        zip(ind["Sector"], ind["Theme"], ind["Industry"]))}
    lead = lead.assign(_p=[pos.get(k, -1) for k in
                           zip(lead["Sector"], lead["Theme"], lead["Industry"])])
    lead = (lead[lead["_p"] >= 0]
            .sort_values(["_p", "MarketCap"], ascending=[True, False])
            .drop(columns="_p").reset_index(drop=True))
    return {"groups": groups, "industries": ind, "leaders": lead}


TV_EXCHANGE = {"NYSE": "NYSE", "NASDAQ": "NASDAQ", "AMEX": "AMEX"}


def tradingview_list(leaders: pd.DataFrame) -> str:
    """Watchlist-Text fuer den TradingView-Import, ein Abschnitt je Industrie."""
    parts = []
    for ind, g in leaders.groupby("Industry", sort=False):
        parts.append(f"###{ind.replace(',', '')}")
        for t, ex in zip(g["Ticker"], g["Exchange"]):
            pre = TV_EXCHANGE.get(str(ex).upper())
            sym = t.replace("-", ".")
            parts.append(f"{pre}:{sym}" if pre else sym)
    return ",".join(parts)


def load_groups() -> tuple:
    """(Yahoo-Zuordnung, Theme-Zuordnung); fehlt die erste, ist sie leer."""
    themes = pd.read_csv(THEME_FILE, keep_default_na=False, encoding="utf-8-sig")
    if not os.path.exists(YAHOO_FILE):
        return pd.DataFrame(columns=["Ticker", "Sector", "Industry"]), themes
    return pd.read_csv(YAHOO_FILE, keep_default_na=False), themes
