"""Streamlit-Ansicht "Leader-Baum" – Anzeige zu leader_tree.py.

Liest nur fertige Dateien aus data/, kein Kursabruf. Einbau:

    from tab_leader_tree import render_leader_tree_tab
    render_leader_tree_tab(snapshot, meta, render_detail_chart)
"""
from __future__ import annotations

from html import escape

import pandas as pd
import streamlit as st

import leader_tree as lt

STRONG = 70            # Badge gruen ab diesem Rang (wie im Vorbild)
EXTENDED = 7           # ATR-Vielfaches ueber SMA50 (Schwelle wie Theme Tracker)

CSS = """<style>
.lt-theme{border:1px solid #34437a;border-radius:8px;margin:0 0 12px;overflow:hidden}
.lt-th{background:#1e2a5a;padding:7px 12px;font-weight:600}
.lt-ind{border-top:1px solid #2a376b;padding:9px 12px}
.lt-row{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:7px}
.lt-row b{margin-right:auto}
.lt-b{font-size:12px;padding:1px 7px;border-radius:4px;color:#c3cae6;white-space:nowrap}
.lt-on{background:#1c5a4b;color:#8ff5cc}
.lt-tiles{display:flex;flex-wrap:wrap;gap:6px}
.lt-t{background:#24316a;border-left:4px solid #8a93b8;border-radius:4px;
 padding:3px 9px;font-size:14px;font-weight:600;color:#fff;white-space:nowrap}
.lt-t span{font-size:12px;font-weight:400;margin-left:5px}
.lt-sub{color:#aab3d6;font-size:12px}
</style>"""


def _badge(label: str, v: float, digits: int = 0) -> str:
    on = " lt-on" if v >= STRONG else ""
    return f'<span class="lt-b{on}">{label} <b>{v:.{digits}f}</b></span>'


def _tile(r) -> str:
    chg = r["Chg%"]
    c = "#8a93b8" if pd.isna(chg) else "#3fe0a0" if chg >= 0 else "#ff8f8f"
    ext = r["ATRx50"]
    ink = ("#ffb14a" if pd.notna(ext) and ext >= EXTENDED
           else "#3fe0a0" if r["RS"] >= 95 else "#fff")
    tip = (f'{r["Name"]} · RS {r["RS"]:.0f} · Woche {r["Perf1W%"]:+.1f} % · '
           f'Monat {r["Perf1M%"]:+.1f} % · {r["FromHigh%"]:.1f} % zum 52W-Hoch · '
           f'{ext:.1f}x ATR ueber SMA50')
    txt = "–" if pd.isna(chg) else f"{chg:+.1f}%"
    return (f'<div class="lt-t" style="border-color:{c};color:{ink}" '
            f'title="{escape(tip, quote=True)}">{escape(r["Ticker"])}'
            f'<span style="color:{c}">{txt}</span></div>')


def _theme_html(theme: str, row: pd.Series, inds: pd.DataFrame,
                lead: pd.DataFrame) -> str:
    h = [f'<div class="lt-theme"><div class="lt-th">{escape(theme)} '
         f'<span class="lt-sub">Score {row["Score"]:.1f} · Wk {row["Wk"]:.0f} · '
         f'Mth {row["Mth"]:.0f}</span></div>']
    for _, i in inds.iterrows():
        g = lead[lead["Industry"] == i["Industry"]]
        tiles = "".join(_tile(r) for _, r in g.iterrows()) or \
            '<span class="lt-sub">kein Titel erfuellt die Leader-Kriterien</span>'
        h.append(
            f'<div class="lt-ind"><div class="lt-row"><b>{escape(i["Industry"])}</b>'
            f'{_badge("Score", i["Score"], 1)}{_badge("Wk", i["Wk"])}'
            f'{_badge("Mth", i["Mth"])}'
            f'<span class="lt-sub">{len(g)} von {int(i["n"])}</span></div>'
            f'<div class="lt-tiles">{tiles}</div></div>')
    return "".join(h) + "</div>"


def _controls() -> tuple:
    with st.expander("Filter"):
        a, b = st.columns(2)
        with a:
            st.markdown("**Gruppen**")
            wk = st.slider("Industrie: Wochenrang min", 0, 99, 70, key="lt_wk")
            mth = st.slider("Industrie: Monatsrang min", 0, 99, 0, key="lt_mth")
            sc = st.slider("Industrie: Score min", 0, 99, 0, key="lt_sc")
            par = st.slider("Sektor und Theme: Score min", 0, 99, 0, key="lt_par",
                            help="Dreifach-Filter: auch Sektor und Theme muessen "
                                 "stark sein. 0 = aus.")
            empty = st.checkbox("Industrien ohne Leader zeigen", False, key="lt_empty")
        with b:
            st.markdown("**Aktien**")
            rs = st.slider("RS min", 1, 99, 80, key="lt_rs")
            hi = st.slider("Max. % unter 52W-Hoch", 1, 60, 15, key="lt_hi")
            dv = st.number_input("Ø-Umsatz 20T min (Mio $)", 0, 1000, 20, 5,
                                 key="lt_dv")
            ex = st.slider("Max. ATR-Vielfaches ueber SMA50 (15 = aus)", 1, 15, 15,
                           key="lt_ex")
            s2 = st.checkbox("Stage 2", True, key="lt_s2")
            ma = st.checkbox("Kurs > SMA50 > SMA200", True, key="lt_ma")
            up = st.checkbox("nur Tagesplus", False, key="lt_up")
    return (lt.GroupRules(min_wk=wk, min_mth=mth, min_score=sc, min_parent=par),
            lt.LeaderRules(min_rs=rs, stage2=s2, ma_stack=ma, max_from_high=hi,
                           min_dvol=dv * 1e6, max_atrx50=None if ex == 15 else ex,
                           up_day=up), empty)


def render_leader_tree_tab(snap: pd.DataFrame, meta: dict, detail_chart=None) -> None:
    st.markdown("#### Leader-Baum · Sektor > Theme > Industrie > Aktien")
    if snap.empty or "Perf1W%" not in snap.columns:
        st.info("Noch kein Snapshot (data/scan/snapshot.csv) – er entsteht im "
                "Nachtlauf.")
        return
    yahoo, themes = lt.load_groups()
    if yahoo.empty:
        st.info("Brancheneinteilung fehlt (data/universe/yahoo_industry.csv). "
                "Der Nachtlauf legt sie an, oder lokal: "
                "python -m scanner.yahoo_industry")
        return
    gr, lr, show_empty = _controls()
    tree = lt.build_tree(lt.attach_groups(snap, yahoo, themes), gr, lr)
    inds, lead = tree["industries"], tree["leaders"]
    if not show_empty:
        inds = inds[inds["leaders"] > 0]
    st.caption(f"Stand {meta.get('last_date', '?')} · {inds['Sector'].nunique()} "
               f"Sektoren > {len(inds[['Sector', 'Theme']].drop_duplicates())} Themes > "
               f"{len(inds)} Industrien > {len(lead)} Aktien")
    if inds.empty:
        st.info("Mit diesen Filtern bleibt keine Gruppe uebrig.")
        return

    st.markdown(CSS, unsafe_allow_html=True)
    g_sec, g_the = tree["groups"]["Sector"], tree["groups"]["Theme"]
    for sec, si in inds.groupby("Sector", sort=False):
        s = g_sec.loc[sec]
        with st.expander(f"**{sec}** — Score {s['Score']:.1f} · Wk {s['Wk']:.0f} · "
                         f"Mth {s['Mth']:.0f}", expanded=True):
            st.markdown("".join(
                _theme_html(th, g_the.loc[(sec, th)], ti, lead)
                for th, ti in si.groupby("Theme", sort=False)),
                unsafe_allow_html=True)

    if len(lead) and detail_chart is not None:
        names = dict(zip(lead["Ticker"], lead["Name"]))
        pick = st.selectbox("Chart", ["–"] + list(lead["Ticker"]), key="lt_pick",
                            format_func=lambda t: t if t == "–" else f"{t} · {names[t]}")
        if pick != "–":
            detail_chart(pick, names[pick], key="lt")
    if len(lead):
        with st.expander("Watchlist fuer TradingView"):
            st.code(lt.tradingview_list(lead), language=None, wrap_lines=True)
            st.caption("Als .txt speichern und in TradingView ueber "
                       "'Liste importieren' laden.")
    with st.expander("Alle Gruppen-Raenge"):
        lv = st.radio("Ebene", ["Sektor", "Theme", "Industrie"], index=2,
                      horizontal=True, key="lt_level")
        t = tree["groups"][{"Sektor": "Sector", "Theme": "Theme",
                            "Industrie": "Industry"}[lv]]
        st.dataframe(t.sort_values("Score", ascending=False).reset_index()
                     .rename(columns={"Sector": "Sektor", "Industry": "Industrie",
                                      "n": "Titel", "med_w": "Woche %",
                                      "med_m": "Monat %"}).round(1),
                     use_container_width=True, hide_index=True)
    st.caption(
        "Wk/Mth = Rang 0-99 gegen alle Gruppen derselben Ebene (Median der "
        "Mitglieder ab 1 Mrd $). Score = Wurzel aus Wk x Mth. Badge gruen ab 70. "
        "Ticker gruen = RS ab 95, orange = mindestens 7x ATR ueber SMA50. "
        "Yahoo-Branchen, deshalb andere Raenge als in Sector-Map und Scanner "
        "(Nasdaq-Branchen).")
