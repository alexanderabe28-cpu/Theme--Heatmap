"""ATR-Matrix nach Steve Jacobs – eigenstaendige Datei.

Start im Ordner der Heatmap-App (liest data/scan/snapshot.csv):

    streamlit run atr_matrix.py

Spaeterer Einbau in heatmap_app.py:

    from atr_matrix import render_atr_matrix
    render_atr_matrix()

Logik (Tabelle aus Jacobs' Post, an RBLX nachgerechnet):
    Zone      < 0 ignorieren · 0-4 Einstieg · 4-7 halten · ab 7 je Stufe
              (7, 8, 9, 10, 11) 20 % verkaufen
    Stop      Einstieg - 2 ATR, hoechstens 9,1 % (= 1 - 1/1,10)
    Rendite   Mittel der fuenf Verkaufsstufen gegen den Einstieg
    R/R       Rendite / Stop-Abstand. Bestfall: unterstellt alle fuenf Stufen.

Zwei Messarten, die im Post gemischt sind:
    "prozent"  (% ueber SMA50) / ATR%  – wie der TradingView-Indikator und die
               Spalte ATRx50 der App; damit loest Jacobs seine Verkaeufe aus
    "dollar"   (Kurs - SMA50) / ATR    – damit sind die Kursstufen seiner
               Tabelle gerechnet; dieselbe Stufe liegt hoeher
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT = os.path.join(BASE, "data", "scan", "snapshot.csv")
LEVELS = list(range(1, 12))
SELL = [7, 8, 9, 10, 11]
ENTRY_MAX = 4
STOP_ATR = 2.0
STOP_CAP = 1 - 1 / 1.10


# ---------------- Logik ----------------
def extension(price, sma50, atr, basis: str = "prozent"):
    """Abstand zum SMA50 in ATR."""
    x = (price - sma50) / atr
    return x * price / sma50 if basis == "prozent" else x


def level_price(n, sma50, atr, basis: str = "prozent"):
    """Kurs, bei dem Stufe n erreicht ist (SMA50 und ATR konstant gehalten)."""
    if basis == "prozent":
        # n = (P - S) / A * P / S  nach P aufgeloest
        return (sma50 + np.sqrt(sma50 ** 2 + 4 * n * atr * sma50)) / 2
    return sma50 + n * atr


def stop_pct(entry, atr, mult: float = STOP_ATR, cap: float = STOP_CAP):
    return np.minimum(mult * atr / entry, cap)


def zone(x) -> str:
    if pd.isna(x):
        return "–"
    if x < 0:
        return "unter SMA50"
    if x <= ENTRY_MAX:
        return "Einstieg"
    if x < SELL[0]:
        return "Halten"
    return f"Verkauf {min(int(x), SELL[-1])}x"


def stages_hit(x) -> int:
    """Wie viele der fuenf Verkaufsstufen der Kurs erreicht hat."""
    return 0 if pd.isna(x) else sum(x >= s for s in SELL)


def remaining(shares, stages: int, mode: str = "original") -> int:
    """Soll-Bestand nach n Stufen. original: je 20 % der Anfangsstueckzahl
    (nach 5 Stufen 0) · rest: je 20 % des Restbestands."""
    f = 1 - 0.2 * stages if mode == "original" else 0.8 ** stages
    return int(round(shares * f))


def matrix(df: pd.DataFrame, basis: str = "prozent", mult: float = STOP_ATR,
           cap: float = STOP_CAP) -> pd.DataFrame:
    """df mit Ticker, Price, SMA50, ATR% -> Matrix; Einstieg = letzter Kurs."""
    p, s = df["Price"], df["SMA50"]
    a = df["ATR%"] / 100 * p
    ext = extension(p, s, a, basis)
    sp = stop_pct(p, a, mult, cap)
    out = pd.DataFrame({"Ticker": df["Ticker"], "Kurs": p, "ATR $": a,
                        "ATR %": df["ATR%"], "ATR-Ext": ext,
                        "Zone": ext.map(zone), "Stop %": -sp * 100,
                        "Stop": p * (1 - sp), "SMA50": s})
    for n in LEVELS:
        out[f"{n}x"] = level_price(n, s, a, basis)
    out["Rendite %"] = (out[[f"{n}x" for n in SELL]].mean(axis=1) / p - 1) * 100
    out["R/R"] = out["Rendite %"] / (sp * 100)
    return out


def positions(pos: pd.DataFrame, snap: pd.DataFrame, basis: str = "prozent",
              mode: str = "original", mult: float = STOP_ATR,
              cap: float = STOP_CAP) -> pd.DataFrame:
    """pos: Ticker, Einstieg, Stueck (Anfang), Stufen verkauft, Stop (optional)."""
    s = snap.drop_duplicates("Ticker").set_index("Ticker")
    rows = []
    for _, r in pos.iterrows():
        t = str(r.get("Ticker") or "").strip().upper()
        if not t or pd.isna(r.get("Einstieg")) or not r["Einstieg"] > 0:
            continue
        if t not in s.index or pd.isna(s.at[t, "SMA50"]):
            rows.append({"Ticker": t, "Aktion": "nicht im Snapshot"})
            continue
        q = s.loc[t]
        entry, price, sma = float(r["Einstieg"]), q["Price"], q["SMA50"]
        atr = q["ATR%"] / 100 * price
        x = extension(price, sma, atr, basis)
        sold = 0 if pd.isna(r.get("Stufen verkauft")) else int(r["Stufen verkauft"])
        hit = stages_hit(x)
        own = r.get("Stop")
        stop = float(own) if pd.notna(own) and own > 0 else \
            entry * (1 - stop_pct(entry, atr, mult, cap))
        shares = 0 if pd.isna(r.get("Stueck")) else int(r["Stueck"])
        have = remaining(shares, sold, mode)
        due = max(0, have - remaining(shares, max(hit, sold), mode))
        nxt = max(hit, sold)
        if price <= stop:
            action = "Stop erreicht"
        elif shares and have == 0:
            action = "komplett verkauft"
        elif hit > sold:
            action = f"{hit - sold} Stufe(n) faellig" + (f": {due} Stueck" if due else "")
        elif price < q["EMA20"]:
            action = "unter EMA20: reduzieren/schliessen pruefen"
        elif price < q["EMA10"]:
            action = "unter EMA10: reduzieren pruefen"
        else:
            action = "halten"
        risk = entry - stop
        rows.append({
            "Ticker": t, "Aktion": action, "Kurs": price, "Einstieg": entry,
            "G/V %": (price / entry - 1) * 100,
            "R": (price - entry) / risk if risk > 0 else np.nan,
            "ATR-Ext": x, "Zone": zone(x), "Stop": stop,
            "Bestand": have if shares else np.nan,
            "Naechste Stufe": f"{SELL[nxt]}x" if nxt < 5 else "–",
            "bei Kurs": level_price(SELL[nxt], sma, atr, basis) if nxt < 5 else np.nan})
    return pd.DataFrame(rows)


def load_snapshot(path: str = SNAPSHOT) -> pd.DataFrame:
    if not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, keep_default_na=False, na_values=[""])


def leader_tickers(snap: pd.DataFrame) -> tuple:
    """(Ticker, Quelle): Leader-Baum, falls dessen Dateien da sind, sonst
    ein einfacher Filter."""
    try:
        import leader_tree as lt
        yahoo, themes = lt.load_groups()
        if not yahoo.empty:
            tree = lt.build_tree(lt.attach_groups(snap, yahoo, themes))
            return list(tree["leaders"]["Ticker"]), "Leader-Baum"
    except ImportError:
        pass
    m = ((snap["MarketCap"] >= 1e9) & (snap["RS"] >= 80) & (snap["Stage"] == 2)
         & (snap["AVOL$"] >= 2e7) & (snap["FromHigh%"] >= -15))
    return list(snap.loc[m, "Ticker"]), "RS ab 80, Stage 2, max. 15 % unter Hoch"


# ---------------- Anzeige ----------------
GREEN, YELLOW, RED = "#1c5a4b", "#6b5a14", "#7a2f3a"
POS_COLS = ["Ticker", "Einstieg", "Stueck", "Stufen verkauft", "Stop"]


def _css_zone(v) -> str:
    v = str(v)
    c = (GREEN if v == "Einstieg" else YELLOW if v == "Halten"
         else RED if v.startswith("Verkauf") else "#444b63")
    return f"background-color:{c};color:#fff"


def _css_action(v) -> str:
    v = str(v)
    if v.startswith("Stop") or "faellig" in v:
        return f"background-color:{RED};color:#fff;font-weight:700"
    if v.startswith("unter"):
        return f"background-color:{YELLOW};color:#fff"
    return ""


def _css_reached(row: pd.Series) -> list:
    """Bereits ueberschrittene Kursstufen hinterlegen."""
    out = []
    for c in row.index:
        hit = c[:-1].isdigit() and c.endswith("x") and row["Kurs"] >= row[c]
        n = int(c[:-1]) if hit else 0
        out.append("" if not hit else "background-color:%s;color:#fff" % (
            GREEN if n <= ENTRY_MAX else YELLOW if n < SELL[0] else RED))
    return out


def _fmt(cols) -> dict:
    one = {"ATR %", "Stop %", "Rendite %", "G/V %"}
    text = {"Ticker", "Zone", "Aktion", "Naechste Stufe"}
    return {c: "{:.0f}" if c == "Bestand" else "{:.1f}" if c in one else "{:.2f}"
            for c in cols if c not in text}


def render_atr_matrix(snap: pd.DataFrame | None = None) -> None:
    import streamlit as st

    st.markdown("#### ATR-Matrix · Abstand zum SMA50 in ATR")
    snap = load_snapshot() if snap is None else snap
    if snap.empty:
        st.info("data/scan/snapshot.csv fehlt. Die Datei muss im Ordner der "
                "Heatmap-App liegen.")
        return
    with st.expander("Einstellungen"):
        basis = st.radio(
            "Messart", ["prozent", "dollar"], horizontal=True, key="am_basis",
            format_func={"prozent": "Prozent (Indikator, ATRx50 der App)",
                         "dollar": "Dollar (Jacobs' Tabelle)"}.get)
        mode = st.radio(
            "Verkauf je Stufe", ["original", "rest"], horizontal=True, key="am_mode",
            format_func={"original": "20 % der Anfangsposition (bei 11x draussen)",
                         "rest": "20 % vom Rest"}.get)
        mult = st.slider("Stop in ATR", 1.0, 3.0, STOP_ATR, 0.25, key="am_mult")
        cap = st.slider("Stop hoechstens %", 3.0, 15.0, 9.1, 0.1, key="am_cap") / 100

    st.markdown("**Offene Positionen**")
    up = st.file_uploader("Gespeicherte Positionen laden (CSV)", "csv", key="am_up")
    if up is not None and st.session_state.get("am_up_id") != up.file_id:
        st.session_state["am_up_id"] = up.file_id
        st.session_state["am_pos"] = pd.read_csv(
            up, keep_default_na=False, na_values=[""]).reindex(columns=POS_COLS)
        st.session_state.pop("am_edit", None)
    if "am_pos" not in st.session_state:
        st.session_state["am_pos"] = pd.DataFrame(
            {c: pd.Series(dtype="object" if c == "Ticker" else "float")
             for c in POS_COLS})
    num = st.column_config.NumberColumn
    pos = st.data_editor(
        st.session_state["am_pos"], num_rows="dynamic", hide_index=True,
        key="am_edit", use_container_width=True, column_config={
            "Ticker": st.column_config.TextColumn(),
            "Einstieg": num(min_value=0.0, format="%.2f"),
            "Stueck": num("Stueck (Anfang)", min_value=0, step=1),
            "Stufen verkauft": num(min_value=0, max_value=5, step=1),
            "Stop": num("Eigener Stop (optional)", min_value=0.0, format="%.2f")})
    res = positions(pos, snap, basis, mode, mult, cap)
    if len(res):
        sty = res.style.map(_css_action, subset=["Aktion"]) \
            .format(_fmt(res.columns), na_rep="–")
        if "Zone" in res:
            sty = sty.map(_css_zone, subset=["Zone"])
        st.dataframe(sty, use_container_width=True, hide_index=True)
        st.download_button("Positionen als CSV sichern",
                           pos.to_csv(index=False).encode(), "positionen.csv", "text/csv")
    st.caption("Positionen bleiben nur in dieser Sitzung. Die CSV nicht ins "
               "GitHub-Repo legen, es ist oeffentlich.")

    st.markdown("**Matrix**")
    lead, src = leader_tickers(snap)
    a, b = st.columns([2, 1])
    own = a.text_input("Eigene Ticker (leer = Leader)", key="am_own")
    zones = b.multiselect("Zone", ["Einstieg", "Halten", "Verkauf", "unter SMA50"],
                          key="am_zone")
    want = [t.upper() for t in own.replace(",", " ").split()] or lead
    sel = snap[snap["Ticker"].isin(want) & (snap["SMA50"] > 0) & (snap["ATR%"] > 0)]
    m = matrix(sel, basis, mult, cap).sort_values("ATR-Ext")
    if zones:
        m = m[m["Zone"].str.startswith(tuple(zones))]
    if m.empty:
        st.info("Keine Titel fuer diese Auswahl.")
        return
    st.dataframe(m.style.apply(_css_reached, axis=1).map(_css_zone, subset=["Zone"])
                 .format(_fmt(m.columns), na_rep="–"),
                 use_container_width=True, hide_index=True,
                 height=min(42 + 35 * len(m), 800),
                 column_config={"Ticker": st.column_config.Column(pinned=True)})
    st.caption(f"{len(m)} Titel · Quelle: {'eigene Eingabe' if own.strip() else src} · "
               "am wenigsten ausgedehnt zuerst · Einstieg = letzter Schlusskurs. "
               "R/R ist ein Bestfall (alle fuenf Stufen erreicht). SMA50 und ATR "
               "aendern sich taeglich, die Stufen wandern mit.")


if __name__ == "__main__":
    import streamlit as st
    st.set_page_config(page_title="ATR-Matrix", layout="wide")
    render_atr_matrix()
