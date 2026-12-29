# =============================================================
#  Theme-Heatmap  –  Finviz-Stil Treemaps (CBOE-Farblayout)
#  Tab 1: Aktien/ETF-Universum  (Kachel = sqrt(Cap/AUM))
#  Tab 2: Futures/Makro         (Kacheln gleich gross)
#  Farbe = % Change des aktiven Zeitfensters: 1D | 1W | 2W | 4W
#
#  Start:    streamlit run heatmap_app.py
#  Universen: tickers.csv (Aktien/ETF) und futures.csv (Makro)
# =============================================================

import os
import time

import pandas as pd
import numpy as np
import yfinance as yf
import plotly.express as px
import streamlit as st
from streamlit_autorefresh import st_autorefresh

BASE = os.path.dirname(__file__)
TICKER_FILE = os.path.join(BASE, "tickers.csv")
FUTURES_FILE = os.path.join(BASE, "futures.csv")

TIMEFRAMES = {          # Label -> (Handelstage zurueck, Farbskalen-Grenze +/- %)
    "1D": (1, 3.0),
    "1W": (5, 6.0),
    "2W": (10, 9.0),
    "4W": (20, 12.0),
}
# Futures/Makro bewegen sich enger -> eigene, engere Skala (VIX ist der Ausreisser)
TIMEFRAMES_FUT = {
    "1D": (1, 2.0),
    "1W": (5, 4.0),
    "2W": (10, 6.0),
    "4W": (20, 8.0),
}

HISTORY_PERIOD = "2y"   # 2 Jahre, damit SMA200 und dessen Steigung (Stage-Analyse) rechenbar sind
QUOTE_TTL = 300        # Yahoo liefert ~15 min verzoegert – haeufiger neu zu laden bringt nichts
PROFILE_TTL = 24 * 3600

# CBOE-Palette: Coral-Rot -> Navy (neutral) -> Mint-Gruen
NAVY_BG = "#16204a"
NAVY_CARD = "#1e2a5a"
MINT = "#3fe0a0"
COLOR_SCALE = [
    (0.00, "#e05a5a"),
    (0.25, "#8f4560"),
    (0.50, NAVY_CARD),
    (0.75, "#2fae85"),
    (1.00, MINT),
]

st.set_page_config(page_title="Theme-Heatmap", layout="wide")

# Aktien/ETF-Map: feste Breite erzwingen (Layout sonst abhaengig von der
# Fensterbreite); bei schmalen Fenstern horizontal scrollen statt stauchen
st.markdown("""<style>
.st-key-map_stocks {overflow-x: auto;}
.st-key-map_stocks div.js-plotly-plot {min-width: 1250px; width: 1250px;}
</style>""", unsafe_allow_html=True)


# ---------------- Universen laden / speichern ----------------
def load_csv(path: str) -> pd.DataFrame:
    # Fehlende Datei darf die App nicht crashen (z.B. waehrend eines
    # Repo-Umbaus) -> leeres Universum zurueckgeben, Tabs zeigen Warnung.
    if not os.path.exists(path):
        st.warning(f"{os.path.basename(path)} fehlt im App-Ordner – "
                   "bitte ins Repo hochladen.")
        return pd.DataFrame(columns=["Ticker", "Theme", "Name"])
    df = pd.read_csv(path)
    df["Ticker"] = df["Ticker"].astype(str).str.upper().str.strip()
    if "Theme" not in df.columns:
        df["Theme"] = "Watchlist"
    df["Theme"] = df["Theme"].fillna("Sonstige").astype(str).str.strip()
    if "Name" not in df.columns:
        df["Name"] = df["Ticker"]
    df["Name"] = df["Name"].fillna(df["Ticker"])
    df = df[df["Ticker"] != ""].drop_duplicates(subset="Ticker")
    return df.reset_index(drop=True)


def save_csv(df: pd.DataFrame, path: str) -> None:
    df = df.dropna(subset=["Ticker"])
    df = df[df["Ticker"].astype(str).str.strip() != ""]
    df.to_csv(path, index=False)


# ---------------- Daten holen ----------------
# Streamlit Community Cloud. HEATMAP_CLOUD=1 erzwingt den Cloud-Modus
# (kein IBKR-Umschalter) – auch nuetzlich zum Testen.
IN_CLOUD = (os.path.exists("/mount/src")
            or os.environ.get("HEATMAP_CLOUD") == "1")


def ibkr_check(host: str, port: int, timeout: float = 1.5) -> tuple:
    """Schneller Vorab-Check, warum IBKR (nicht) erreichbar ist.

    Spart den langen ib_async-Timeout und nennt die Ursache beim Namen –
    die haeufigsten sind: App laeuft in der Cloud, TWS laeuft nicht, oder
    die Socket-API ist in TWS nicht freigeschaltet.
    """
    import socket

    if IN_CLOUD:
        return False, ("Die App laeuft in der Streamlit-Cloud. TWS/Gateway "
                       "laeuft auf deinem Rechner und ist von dort nicht "
                       "erreichbar – IBKR funktioniert nur lokal.")
    try:
        import ib_async       # noqa: F401
    except ImportError:
        return False, ("Paket ib_async fehlt – installieren mit: "
                       ".venv\\Scripts\\pip install ib_async")
    try:
        with socket.create_connection((host, int(port)), timeout):
            return True, f"Port {port} auf {host} ist offen."
    except OSError as e:
        return False, (
            f"Keine Verbindung zu {host}:{port} "
            f"({getattr(e, 'strerror', None) or e}). "
            "Pruefen: TWS bzw. IB Gateway gestartet und eingeloggt? Unter "
            "Einstellungen -> API -> Settings 'Enable ActiveX and Socket "
            "Clients' aktiv? Port richtig (7496 live, 7497 Paper, 4001/4002 "
            "Gateway)?")


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def fetch_closes_ibkr(tickers: tuple, host: str, port: int, client_id: int) -> pd.DataFrame:
    """Daily Closes ueber TWS/IB Gateway (nur US-Aktien/ETFs).

    Ein reqHistoricalData-Aufruf je Ticker. IBKR deckelt das auf rund 60
    Abrufe je 10 Minuten – darum gecacht, sonst laeuft jeder Rerun in die
    Pacing-Sperre.
    """
    from ib_async import IB, Stock, util
    ib = IB()
    ib.connect(host, port, clientId=client_id, timeout=6)
    frames = {}
    try:
        for t in tickers:
            if "." in t or "-" in t or "=" in t or t.startswith("^"):
                continue
            bars = ib.reqHistoricalData(
                Stock(t, "SMART", "USD"), endDateTime="", durationStr="6 M",
                barSizeSetting="1 day", whatToShow="TRADES", useRTH=True,
            )
            if bars:
                s = util.df(bars).set_index("date")["close"]
                s.index = pd.to_datetime(s.index)
                frames[t] = s
    finally:
        ib.disconnect()
    if not frames:
        raise RuntimeError("IBKR lieferte keine Daten.")
    return pd.DataFrame(frames).dropna(how="all")


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def fetch_bulk(tickers: tuple, period: str = HISTORY_PERIOD) -> dict:
    """Ein OHLCV-Download je (Ticker-Satz, Zeitraum).

    Kurse und Signale teilen sich den Abruf – sonst laedt Tab 1 dieselben
    Ticker zweimal (einmal fuer die Kurse, einmal fuer RVOL/ATR).
    """
    return bulk_download(list(tickers), period)


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def fetch_closes(tickers: tuple, period: str = HISTORY_PERIOD) -> pd.DataFrame:
    closes = fetch_bulk(tuple(tickers), period).get("Close")
    if closes is None or closes.empty:
        return pd.DataFrame()
    if isinstance(closes, pd.Series):
        closes = closes.to_frame(name=tickers[0])
    return closes.dropna(how="all")


@st.cache_data(ttl=PROFILE_TTL, show_spinner=False)
def fetch_sizes(tickers: tuple) -> pd.Series:
    """Market Cap / AUM je Ticker (ein HTTP-Abruf pro Titel).

    Sequenziell dauert das bei 50+ Titeln rund 30 Sekunden. Ein kleiner
    Thread-Pool (4) kuerzt das auf wenige Sekunden und bleibt weit unter dem
    Thread-Limit der Streamlit-Cloud – anders als yfinance mit einem Thread
    je Ticker.
    """
    from concurrent.futures import ThreadPoolExecutor

    def one(t: str) -> float:
        try:
            tk = yf.Ticker(t)
            size = tk.fast_info.get("marketCap")
            if not size:
                size = tk.info.get("totalAssets") or tk.info.get("marketCap")
            return float(size) if size else np.nan
        except Exception:
            return np.nan

    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(one, tickers))
    return pd.Series(dict(zip(tickers, values)), name="Size")




def bulk_download(tickers: list, period: str, chunk: int = 60,
                  auto_adjust: bool = True) -> dict:
    """Grosse Universen in Bloecken laden, ohne yfinance-Threading.

    yfinance startet mit threads=True einen Thread je Ticker – bei 500+
    Titeln laeuft die Streamlit-Cloud-Instanz ins Thread-Limit
    (RuntimeError: can't start new thread). Sequenzielle Bloecke von 60
    Tickern sind etwas langsamer, aber stabil.

    auto_adjust=False liefert unbereinigte Kurse – noetig, wenn Werte gegen
    das 52-Wochen-Hoch gerechnet werden: bereinigte Altkurse liegen nach
    Dividenden tiefer, der Kurs kann sonst scheinbar ueber dem Hoch stehen.
    """
    parts = {}
    for i in range(0, len(tickers), chunk):
        sub = tickers[i:i + chunk]
        # Yahoo drosselt Stossabrufe (auf Server-IPs besonders schnell).
        # Ohne Wiederholung liefert ein einziger Fehlschlag eine leere Tabelle
        # und die App zeigt grundlos "keine Daten".
        raw = None
        for attempt in range(3):
            try:
                raw = yf.download(sub, period=period, auto_adjust=auto_adjust,
                                  progress=False, group_by="column",
                                  threads=False)
                break
            except Exception:
                time.sleep(2 * (attempt + 1))
        if raw is None or raw.empty:
            continue
        for field in ["Open", "High", "Low", "Close", "Volume"]:
            if field not in raw:
                continue
            df = raw[field]
            if isinstance(df, pd.Series):
                df = df.to_frame(name=sub[0])
            parts.setdefault(field, []).append(df)
    return {f: pd.concat(v, axis=1) for f, v in parts.items()}


def compute_changes(closes: pd.DataFrame) -> pd.DataFrame:
    """% Change je Zeitfenster – pro Ticker auf eigenen validen Datenpunkten.
    (Zeilenbasiert + ffill wuerde bei asynchronen Sessions, z.B. FX vs. Equity,
    faelschlich 0.00 % liefern, wenn die juengste Zeile fuer einen Ticker leer ist.)"""
    out = {label: {} for label in TIMEFRAMES}
    last_all = {}
    for col in closes.columns:
        s = closes[col].dropna()
        if s.empty:
            for label in TIMEFRAMES:
                out[label][col] = np.nan
            last_all[col] = np.nan
            continue
        last = s.iloc[-1]
        last_all[col] = last
        for label, (n_days, _) in TIMEFRAMES.items():
            out[label][col] = (last / s.iloc[-(n_days + 1)] - 1.0) * 100.0 \
                if len(s) > n_days else np.nan
    df = pd.DataFrame(out)
    df["Last"] = pd.Series(last_all)
    return df


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def fetch_ohlc(ticker: str, period: str = "1y") -> pd.DataFrame:
    """OHLCV fuer den Detail-Chart eines einzelnen Symbols."""
    df = yf.download(ticker, period=period, auto_adjust=True,
                     progress=False, group_by="column", threads=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df.dropna(how="all")


# Yahoo-Symbole, die in TradingView anders heissen (Futures, Indizes, FX)
TV_SYMBOL = {
    "ES=F": "CME_MINI:ES1!", "NQ=F": "CME_MINI:NQ1!", "RTY=F": "CME_MINI:RTY1!",
    "YM=F": "CBOT_MINI:YM1!", "GC=F": "COMEX:GC1!", "SI=F": "COMEX:SI1!",
    "HG=F": "COMEX:HG1!", "CL=F": "NYMEX:CL1!", "BZ=F": "NYMEX:BB1!",
    "HO=F": "NYMEX:HO1!", "RB=F": "NYMEX:RB1!", "ZN=F": "CBOT:ZN1!",
    "ZB=F": "CBOT:ZB1!", "NG=F": "NYMEX:NG1!", "DX-Y.NYB": "TVC:DXY",
    "JPY=X": "FX:USDJPY", "EURUSD=X": "FX:EURUSD", "^VIX": "CBOE:VIX",
    "^VIX3M": "CBOE:VIX3M", "^GSPC": "SP:SPX", "^NDX": "NASDAQ:NDX",
    "^TNX": "TVC:TNX", "BTC-USD": "BITSTAMP:BTCUSD", "ETH-USD": "BITSTAMP:ETHUSD",
}


def tv_url(ticker: str) -> str | None:
    """TradingView-Chart-Link zu einem Yahoo-Symbol (None, wenn unbekannt)."""
    sym = TV_SYMBOL.get(ticker)
    if sym is None:
        if any(ch in ticker for ch in "=^"):
            return None
        sym = ticker.replace("-", ".")          # BRK-B -> BRK.B
    return f"https://www.tradingview.com/chart/?symbol={sym}"


def picked_row(event) -> int | None:
    """Zeilennummer aus einer st.dataframe-Auswahl (Zeile oder Zelle)."""
    try:
        sel = event["selection"]
    except (TypeError, KeyError):
        return None
    rows = sel.get("rows") or []
    if rows:
        return int(rows[0])
    cells = sel.get("cells") or []
    if cells:
        c = cells[0]
        return int(c[0] if isinstance(c, (list, tuple)) else c["row"])
    return None


def ticker_table(data, tbl: pd.DataFrame, key: str, name_col: str | None = None,
                 tick_col: str = "Ticker", **kw) -> None:
    """st.dataframe, bei dem ein Klick auf Zeile oder Ticker den Detail-Chart oeffnet."""
    ev = st.dataframe(data, key=key, on_select="rerun",
                      selection_mode=["single-row", "single-cell"], **kw)
    i = picked_row(ev)
    if i is None or i >= len(tbl):
        return
    r = tbl.iloc[i]
    tick = str(r[tick_col])
    render_detail_chart(tick, str(r[name_col]) if name_col else tick, key=key)


def render_detail_chart(ticker: str, label: str, key: str = "") -> None:
    """Candlestick + EMA21/50 + Volumen unter der Heatmap."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    with st.spinner(f"Lade Chart {ticker}..."):
        d = fetch_ohlc(ticker)
    if d.empty or "Close" not in d:
        st.warning(f"Keine Chartdaten fuer {ticker}.")
        return

    ema21 = d["Close"].ewm(span=21, adjust=False).mean()
    ema50 = d["Close"].ewm(span=50, adjust=False).mean()
    has_vol = "Volume" in d and d["Volume"].fillna(0).sum() > 0

    fig = make_subplots(rows=2 if has_vol else 1, cols=1, shared_xaxes=True,
                        row_heights=[0.75, 0.25] if has_vol else [1.0],
                        vertical_spacing=0.03)
    fig.add_trace(go.Candlestick(
        x=d.index, open=d["Open"], high=d["High"], low=d["Low"], close=d["Close"],
        name=ticker, increasing=dict(line=dict(color=MINT), fillcolor=MINT),
        decreasing=dict(line=dict(color="#e05a5a"), fillcolor="#e05a5a"),
    ), row=1, col=1)
    fig.add_trace(go.Scatter(x=d.index, y=ema21, name="EMA 21",
                             line=dict(color="#ffd166", width=1.3)), row=1, col=1)
    fig.add_trace(go.Scatter(x=d.index, y=ema50, name="EMA 50",
                             line=dict(color="#7aa2ff", width=1.3)), row=1, col=1)
    if has_vol:
        colors = [MINT if c >= o else "#e05a5a"
                  for o, c in zip(d["Open"], d["Close"])]
        fig.add_trace(go.Bar(x=d.index, y=d["Volume"], name="Volumen",
                             marker_color=colors, opacity=0.6), row=2, col=1)

    fig.update_layout(
        title=dict(text=f"{label} · {ticker} · 1 Jahr",
                   font=dict(size=15, color="#fff"), y=0.985, yanchor="top"),
        height=490, margin=dict(t=75, l=0, r=0, b=0),
        paper_bgcolor=NAVY_BG, plot_bgcolor=NAVY_BG, font=dict(color="#fff"),
        xaxis_rangeslider_visible=False, bargap=0.1,
        legend=dict(orientation="h", y=1.01, x=0, xanchor="left", yanchor="bottom"),
    )
    fig.update_xaxes(gridcolor="#243063", rangebreaks=[dict(bounds=["sat", "mon"])])
    fig.update_yaxes(gridcolor="#243063")
    st.plotly_chart(fig, use_container_width=True, key=f"detail_{key}_{ticker}")

    last = float(d["Close"].iloc[-1])
    st.caption(
        f"Letzter Kurs {last:,.2f} · EMA21 {ema21.iloc[-1]:,.2f} "
        f"({'darueber' if last >= ema21.iloc[-1] else 'darunter'}) · "
        f"EMA50 {ema50.iloc[-1]:,.2f} "
        f"({'darueber' if last >= ema50.iloc[-1] else 'darunter'})"
    )
    url = tv_url(ticker)
    if url:
        st.link_button(f"{ticker} in TradingView öffnen ↗", url,
                       key=f"tv_{key}_{ticker}")


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def fetch_signals(tickers: tuple) -> pd.DataFrame:
    """RVOL (Run-Rate) und ATR%-Extension je Ticker.

    RVOL: heutiges Volumen / 50-Tage-Schnitt. Laeuft die US-Session noch,
    wird das Tagesvolumen auf die bereits verstrichene Handelszeit hoch-
    gerechnet (Run-Rate-Logik) statt naiv gegen den Tagesschnitt zu stellen.
    ATR-Ext: (Close - EMA21) / ATR14 – Werte um +-4 markieren Ueberdehnung.
    """
    d = fetch_bulk(tuple(tickers), HISTORY_PERIOD)
    if not d:
        return pd.DataFrame()
    C, H, L, V = d["Close"], d["High"], d["Low"], d["Volume"]
    O = d.get("Open")
    if isinstance(C, pd.Series):
        C = C.to_frame(tickers[0]); H = H.to_frame(tickers[0])
        L = L.to_frame(tickers[0]); V = V.to_frame(tickers[0])
        if isinstance(O, pd.Series):
            O = O.to_frame(tickers[0])

    # Session-Fortschritt (US-Boerse 9:30-16:00 ET) fuer Run-Rate
    now_et = pd.Timestamp.now(tz="America/New_York")
    frac = 1.0
    live_bar = False            # letzter Bar = heutige (laufende/fertige) Session?
    if C.index[-1].date() == now_et.date():
        mins = (now_et.hour * 60 + now_et.minute) - (9 * 60 + 30)
        if mins > 0:
            live_bar = True
            frac = min(max(mins / 390.0, 0.08), 1.0)

    out = {}
    for t in C.columns:
        c = C[t].dropna()
        if len(c) < 60:
            continue
        v = V[t].reindex(c.index)
        if live_bar:
            v50 = v.iloc[-51:-1].mean()
            rvol_live = (v.iloc[-1] / frac) / v50 if v50 and v50 > 0 else np.nan
            v50p = v.iloc[-52:-2].mean()
            rvol_prev = v.iloc[-2] / v50p if v50p and v50p > 0 else np.nan
        else:
            # Pre-Market/nach Feierabend: letzter Bar = kompletter Vortag
            rvol_live = np.nan
            v50 = v.iloc[-51:-1].mean()
            rvol_prev = v.iloc[-1] / v50 if v50 and v50 > 0 else np.nan
        h, l = H[t].reindex(c.index), L[t].reindex(c.index)
        tr = pd.concat([h - l, (h - c.shift()).abs(),
                        (l - c.shift()).abs()], axis=1).max(axis=1)
        atr14 = tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
        ema21 = c.ewm(span=21, adjust=False).mean().iloc[-1]
        ext = (c.iloc[-1] - ema21) / atr14 if atr14 and atr14 > 0 else np.nan
        # Change from the Open: letzter Kurs gegen Eroeffnung derselben Session
        # (vor 9:30 ET und am Wochenende: die letzte abgeschlossene Session)
        o_last = O[t].reindex(c.index).iloc[-1] if O is not None and t in O else np.nan
        from_open = ((c.iloc[-1] / o_last - 1) * 100
                     if pd.notna(o_last) and o_last > 0 else np.nan)
        out[t] = {"RVOL_live": rvol_live, "RVOL_prev": rvol_prev,
                  "ATRext": ext, "FromOpen": from_open}
    return pd.DataFrame(out).T


# ---------------- Stage-Analyse (Weinstein + Kell "Cycle of Price Action") ----
# Vier Hauptstufen ueber SMA200 und dessen 20-Tage-Steigung, Unterphasen ueber
# die 10/20-EMA-Struktur und die ATR-Ueberdehnung zum 10-EMA.
# Namen der Unterphasen wie in Steve Jacobs' "Stage Analysis For Swing Traders"
STAGE_SHORT = {
    "1A": "Upward Pivot", "1B": "Mean Reversion",
    "2A": "Bullish Trend", "2B": "Breakout Confirm", "2C": "Extended Bullish",
    "3A": "Bullish Fade", "3B": "Fade Confirmation",
    "4A": "Bearish Trend", "4B": "Breakdown Confirm", "4C": "Extended Bearish",
}
STAGE_LABELS = {
    "1A": "Basing · Upward Pivot (unter SMA50)",
    "1B": "Basing · Mean Reversion (ueber SMA50)",
    "2A": "Advancing · Bullish Trend",
    "2B": "Advancing · Breakout Confirm (neues 20-Tage-Hoch)",
    "2C": "Advancing · Extended Bullish (>= 3 ATR ueber EMA10)",
    "3A": "Distribution · Bullish Fade (haelt SMA50)",
    "3B": "Distribution · Fade Confirmation (unter SMA50)",
    "4A": "Declining · Bearish Trend",
    "4B": "Declining · Breakdown Confirm (neues 20-Tage-Tief)",
    "4C": "Declining · Extended Bearish (>= 3 ATR unter EMA10)",
    "–": "zu wenig Historie",
}
STAGE_ORDER = ["1A", "1B", "2A", "2B", "2C", "3A", "3B", "4A", "4B", "4C"]
STAGE_COLOR = {"1": "#8a93b8", "2": MINT, "3": "#ffd166", "4": "#ff5fa2"}
SUBSTAGE_COLOR = {"1A": "#f4a261", "1B": "#ffd166", "2A": "#3fe0a0",
                  "2B": "#2fae85", "2C": "#b388ff", "3A": "#7aa2ff",
                  "3B": "#4d7cff", "4A": "#ff8a80", "4B": "#e05a5a",
                  "4C": "#ff5fa2"}
BULLISH_STAGES = {"1A", "1B", "2A", "2B", "2C"}      # Stage 1 + 2 = bullish


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def stage_analysis(tickers: tuple, ext_level: float = 3.0) -> pd.DataFrame:
    """Stage je Ticker, Stand letzter Handelstag.

    Hauptstufe (Weinstein, 200-Tage-Linie als Tagesvariante der 30-Wochen-Linie):
        2 Advancing    Kurs ueber steigendem SMA200
        3 Distribution Kurs ueber SMA200, Steigung flach oder negativ
        4 Declining    Kurs unter fallendem SMA200
        1 Basing       Kurs unter SMA200, Steigung nicht mehr fallend

    Unterphase (Namen nach Steve Jacobs), mit ext10 = (Kurs - EMA10) / ATR14:
        2C Extended Bullish   ext10 >= ext_level
        2B Breakout Confirm   Close ueber dem 20-Tage-Hoch (exkl. heute)
        2A Bullish Trend      sonst
        3A Bullish Fade       Kurs haelt den SMA50, 3B Fade Confirmation darunter
        4C Extended Bearish   ext10 <= -ext_level
        4B Breakdown Confirm  Close unter dem 20-Tage-Tief (exkl. heute)
        4A Bearish Trend      sonst
        1B Mean Reversion     Kurs ueber SMA50, 1A Upward Pivot darunter

    Mechanische Naeherung: die Hauptstufe folgt Weinstein und ist messbar,
    die Unterphasen sind im Original Chartmuster. Hier entscheidet die
    Kurslage zu SMA50, 20-Tage-Extremen und EMA10 – gut zum Sortieren und
    Filtern, kein Ersatz fuer den Blick auf den Chart.
    """
    d = fetch_bulk(tuple(tickers), HISTORY_PERIOD)
    C = d.get("Close")
    if C is None or C.empty:
        return pd.DataFrame()
    H, L = d.get("High", C), d.get("Low", C)

    out = {}
    for t in C.columns:
        c = C[t].dropna()
        if len(c) < 210:                       # SMA200 + 20 Tage Steigung
            out[t] = {"Stage": "–", "ext10": np.nan, "slope200": np.nan}
            continue
        h, l = H[t].reindex(c.index), L[t].reindex(c.index)
        tr = pd.concat([h - l, (h - c.shift()).abs(),
                        (l - c.shift()).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
        ema10 = c.ewm(span=10, adjust=False).mean()
        sma50 = c.rolling(50).mean()
        sma200 = c.rolling(200).mean()
        last = c.iloc[-1]
        slope = sma200.iloc[-1] / sma200.iloc[-21] - 1
        ext10 = (last - ema10.iloc[-1]) / atr if atr and atr > 0 else np.nan
        above200 = last > sma200.iloc[-1]
        above50 = last > sma50.iloc[-1]
        rising, falling = slope > 0.002, slope < -0.002
        hi20 = h.iloc[-21:-1].max()               # 20-Tage-Extreme exkl. heute
        lo20 = l.iloc[-21:-1].min()

        if above200 and rising:
            if pd.notna(ext10) and ext10 >= ext_level:
                code = "2C"
            elif last > hi20:
                code = "2B"
            else:
                code = "2A"
        elif above200:
            code = "3A" if above50 else "3B"
        elif falling:
            if pd.notna(ext10) and ext10 <= -ext_level:
                code = "4C"
            elif last < lo20:
                code = "4B"
            else:
                code = "4A"
        else:
            code = "1B" if above50 else "1A"
        out[t] = {"Stage": code, "ext10": ext10, "slope200": slope * 100}

    df = pd.DataFrame(out).T
    df["Phase"] = df["Stage"].map(STAGE_LABELS)
    df.index.name = "Ticker"
    return df


def col_stage(v):
    """Faerbt die Stage-Spalte nach Hauptstufe."""
    c = STAGE_COLOR.get(str(v)[:1])
    return (f"background-color: {c}; color: #10182f; font-weight: 700"
            if c else "color: #8a93b8")


def render_stage_dashboard(df: pd.DataFrame, key: str, title: str = "") -> None:
    """Stage-Uebersicht wie auf den Folien "Stage Analysis": Verteilung je
    Unterphase, Bullish/Bearish-Anteil und je Unterphase die Titel mit 1D %.

    Erwartet Spalten Ticker, Stage und 1D (optional Name).
    """
    import plotly.graph_objects as go

    d = df[df["Stage"].isin(STAGE_ORDER)].copy()
    if d.empty:
        return
    if title:
        st.markdown(f"#### {title}")
    counts = d["Stage"].value_counts().reindex(STAGE_ORDER, fill_value=0)
    n = int(counts.sum())
    bull = int(d["Stage"].isin(BULLISH_STAGES).sum())
    main = {s: int(d["Stage"].str[0].eq(s).sum()) for s in "1234"}

    c_bar, c_split = st.columns([3, 2])
    with c_bar:
        fig = go.Figure(go.Bar(
            x=STAGE_ORDER, y=counts.values,
            marker_color=[SUBSTAGE_COLOR[s] for s in STAGE_ORDER],
            text=counts.values, textposition="outside",
            textfont=dict(color="#fff"),
            hovertemplate="%{x} · %{y} Titel<extra></extra>"))
        fig.update_layout(height=230, margin=dict(t=10, l=0, r=0, b=0),
                          paper_bgcolor=NAVY_BG, plot_bgcolor=NAVY_BG,
                          font=dict(color="#fff"), bargap=0.25,
                          yaxis=dict(gridcolor="#243063", showticklabels=False),
                          xaxis=dict(tickfont=dict(size=12)))
        st.plotly_chart(fig, use_container_width=True, key=f"stage_bar_{key}")
    with c_split:
        pct = lambda k: main[k] / n * 100 if n else 0
        seg = "".join(
            f"<div style='background:{STAGE_COLOR[s]};width:{pct(s):.1f}%;"
            f"height:100%' title='Stage {s}: {main[s]}'></div>"
            for s in "4312")
        st.markdown(
            f"<div style='margin-top:26px;background:#10182f;border:1px solid "
            f"#243063;border-radius:8px;padding:12px 14px'>"
            f"<div style='display:flex;justify-content:space-between;"
            f"font-size:12px;color:#9fb0e8'><span>Stage 4 · 3</span>"
            f"<span>Stage 1 · 2</span></div>"
            f"<div style='display:flex;height:14px;border-radius:6px;"
            f"overflow:hidden;margin:6px 0'>{seg}</div>"
            f"<div style='display:flex;justify-content:space-between;"
            f"font-weight:800'><span style='color:#ff5fa2'>Bearish "
            f"{(n - bull) / n * 100 if n else 0:.1f} %</span>"
            f"<span style='color:{MINT}'>Bullish {bull / n * 100 if n else 0:.1f} %"
            f"</span></div>"
            f"<div style='font-size:12px;color:#9fb0e8;margin-top:6px'>"
            f"{n} Titel · Stage 1: {main['1']} · 2: {main['2']} · "
            f"3: {main['3']} · 4: {main['4']}</div></div>",
            unsafe_allow_html=True)

    # Spalten je Unterphase, Titel nach 1D % absteigend
    boxes = []
    for s in STAGE_ORDER:
        part = d[d["Stage"] == s].sort_values("1D", ascending=False)
        # itertuples kann keine Spalte "1D" (kein gueltiger Bezeichner)
        items = "".join(
            f"<div style='display:flex;justify-content:space-between;"
            f"font-size:11px;padding:2px 0;border-bottom:1px solid #1c2650'>"
            f"<b style='color:#fff'>{t}</b>"
            f"<span style='color:{MINT if v >= 0 else '#e05a5a'}'>{v:+.1f}%</span>"
            f"</div>"
            if pd.notna(v) else
            f"<div style='font-size:11px;padding:2px 0'><b>{t}</b></div>"
            for t, v in zip(part["Ticker"], part["1D"]))
        boxes.append(
            f"<div style='flex:1;min-width:92px'>"
            f"<div style='background:{SUBSTAGE_COLOR[s]};color:#10182f;"
            f"border-radius:6px;padding:4px 6px;text-align:center'>"
            f"<div style='font-size:16px;font-weight:900'>{int(counts[s])}</div>"
            f"<div style='font-size:10px;font-weight:700'>{STAGE_SHORT[s]} · {s}"
            f"</div></div><div style='padding:4px 2px'>{items}</div></div>")
    st.markdown(f"<div style='display:flex;gap:6px;flex-wrap:wrap'>"
                f"{''.join(boxes)}</div>", unsafe_allow_html=True)




def fmt_num(spec: str):
    """Zahlenformat fuer st.dataframe, Fehlwerte als '–'.

    Hinweis: In gestylten Tabellen malt Streamlit leere Zahlenzellen selbst
    als "None" und ignoriert dabei den Anzeigewert – weder dieser Formatter
    noch `na_rep` aendern daran etwas. Betrifft nur Titel ohne ausreichende
    Historie und ist rein optisch.
    """
    return lambda v: "–" if pd.isna(v) else spec.format(v)


def col_pct(v):
    """Zell-Faerbung fuer %-Werte (Tabellen)."""
    if pd.isna(v):
        return ""
    if v > 0.05:
        return f"background-color: rgba(63,224,160,{min(abs(v)/8,0.85):.2f}); color: #fff"
    if v < -0.05:
        return f"background-color: rgba(224,90,90,{min(abs(v)/8,0.85):.2f}); color: #fff"
    return f"background-color: {NAVY_CARD}; color: #fff"


# ---------------- Treemap-Renderer ----------------
def render_treemap(df: pd.DataFrame, tf: str, limit: float, key: str,
                   label_col: str = "Ticker",
                   signals: pd.DataFrame | None = None,
                   keep_order: bool = False) -> str | None:
    """Zeichnet die Treemap und gibt den angeklickten Ticker zurueck (oder None).
    signals: optionale RVOL/ATRext-Tabelle -> Tooltip-Zeilen + Mint-Rahmen
    bei RVOL >= 1.5.
    keep_order: True = Gruppen in Datenreihenfolge platzieren (oben links
    zuerst) statt nach Flaechengroesse zu sortieren."""
    df = df.copy()
    if signals is not None:
        df = df.merge(signals, left_on="Ticker", right_index=True, how="left")
    else:
        df["RVOL_live"] = np.nan
        df["RVOL_prev"] = np.nan
        df["ATRext"] = np.nan
    # Rahmen-Trigger: live wenn Session laeuft, sonst Vortag
    df["RVOL_hot"] = df["RVOL_live"].fillna(df["RVOL_prev"])
    df["RVOLtxt"] = df.apply(
        lambda r: (f"live {r.RVOL_live:.2f} · VT {r.RVOL_prev:.2f}"
                   if pd.notna(r.RVOL_live)
                   else (f"VT {r.RVOL_prev:.2f}" if pd.notna(r.RVOL_prev)
                         else "–")), axis=1)
    df["EXTtxt"] = df["ATRext"].apply(
        lambda v: f"{v:+.1f}" if pd.notna(v) else "–")
    # Langname fuer Kachel-Zeile 3 (gekuerzt, damit kleine Kacheln lesbar bleiben)
    if "Name" in df.columns:
        df["ShortName"] = df["Name"].astype(str).apply(
            lambda s: s if len(s) <= 30 else s[:29] + "…")
    else:
        df["ShortName"] = ""
        df["Name"] = df["Ticker"]
    # Stage / RS nur anhaengen, wenn vorhanden (Futures/OvsD haben keine)
    has_stage = "Stage" in df.columns
    has_rs = "RS_comp" in df.columns
    cdata = (["Last", "1D", "1W", "2W", "4W", "Ticker", "ShortName",
              "Name", "RVOLtxt", "EXTtxt"]
             + (["Stage"] if has_stage else [])
             + (["RS_comp", "RS_rank"] if has_rs else []))
    i_rs = 10 + (1 if has_stage else 0)
    fig = px.treemap(
        df,
        path=[px.Constant("Alle"), "Theme", label_col],
        values="Size",
        color=tf,
        color_continuous_scale=COLOR_SCALE,
        range_color=(-limit, limit),
        custom_data=cdata,
    )
    idx = list(TIMEFRAMES.keys()).index(tf) + 1
    fig.update_traces(
        texttemplate=("<b>%{label}</b><br>%{customdata[" + str(idx) + "]:.2f} %"
                      "<br><span style='font-size:10px'>%{customdata[6]}</span>"),
        textposition="middle center",
        hovertemplate=(
            "<b>%{customdata[5]}</b> · %{customdata[7]}<br>"
            "Kurs: %{customdata[0]:,.2f}<br>"
            "1D: %{customdata[1]:.2f} %<br>"
            "1W: %{customdata[2]:.2f} %<br>"
            "2W: %{customdata[3]:.2f} %<br>"
            "4W: %{customdata[4]:.2f} %<br>"
            "RVOL: %{customdata[8]} · ATR-Ext: %{customdata[9]}"
            + ("<br>Stage: %{customdata[10]}" if has_stage else "")
            + (f"<br>RS Comp: %{{customdata[{i_rs}]:+.2f}} · "
               f"RS Rang %{{customdata[{i_rs + 1}]:.0f}}" if has_rs else "")
            + "<extra></extra>"
        ),
        marker=dict(line=dict(width=1.5, color=NAVY_BG)),
    )
    if keep_order:
        fig.update_traces(sort=False)
    # Mint-Rahmen fuer Kacheln mit RVOL >= 1.5 (Blattebene). Plotly haengt
    # Gruppen-Knoten hinter die Blaetter -> Arrays entsprechend auffuellen.
    if signals is not None and df["RVOL_hot"].notna().any():
        leaf = fig.data[0]
        lookup = df.set_index(label_col)
        colors, widths = [], []
        for lab in (leaf.labels if leaf.labels is not None else []):
            rv = lookup["RVOL_hot"].get(lab, np.nan) \
                if lab in lookup.index else np.nan
            hot = pd.notna(rv) and rv >= 1.5
            colors.append(MINT if hot else NAVY_BG)
            widths.append(3.0 if hot else 1.5)
        if colors:
            fig.update_traces(marker=dict(
                line=dict(width=widths, color=colors)))
    fig.update_layout(
        margin=dict(t=10, l=0, r=0, b=0),
        height=760, width=1250,        # feste Masse: Layout auf jedem
        autosize=False,                # Bildschirm identisch (Packing haengt
                                       # sonst von der Fensterbreite ab)
        paper_bgcolor=NAVY_BG,
        font=dict(family="Arial Black, Arial, sans-serif", color="#ffffff"),
        coloraxis_colorbar=dict(title="%", tickfont=dict(color="#ffffff")),
    )
    st.caption("Tipp: Kachel anklicken -> Detail-Chart erscheint darunter.")
    event = st.plotly_chart(fig, width="content", key=key, theme=None,
                            on_select="rerun", selection_mode="points")

    # Angeklickte Kachel -> Ticker aufloesen (nur Blattebene, keine Gruppen)
    try:
        pts = event["selection"]["points"]
    except (TypeError, KeyError):
        pts = []
    if not pts:
        return None
    label = pts[0].get("label")
    hit = df[df[label_col] == label]
    return None if hit.empty else str(hit["Ticker"].iloc[0])


def prepare(universe: pd.DataFrame, closes: pd.DataFrame,
            sizes: pd.Series | None, tf: str) -> pd.DataFrame:
    changes = compute_changes(closes)
    df = universe.merge(changes, left_on="Ticker", right_index=True, how="left")
    if sizes is not None and sizes.notna().any():
        df = df.merge(sizes, left_on="Ticker", right_index=True, how="left")
        df["Size"] = df["Size"].fillna(df["Size"].median()).clip(lower=1)
        df["Size"] = np.sqrt(df["Size"])       # Rangfolge bleibt, Kleine lesbar
        # Deckel bei 2.5x Median: Mega-AUM (SPY/QQQ/GLD) erdrueckt sonst
        # die Theme-Gruppen -> Broad Market bleibt auf Gruppen-Niveau
        df["Size"] = df["Size"].clip(upper=df["Size"].median() * 2.5)
    else:
        # Futures: gleich grosse Kacheln. Gleiches gilt als Notnagel, wenn
        # Yahoo keine einzige Market Cap liefert – sonst waeren alle Flaechen
        # NaN und die Treemap bliebe komplett leer.
        df["Size"] = 1.0
    missing = df[df[tf].isna()]["Ticker"].tolist()
    if missing:
        st.caption(f"Ohne Daten (ignoriert): {', '.join(missing)}")
    return df.dropna(subset=[tf])


# ---------------- UI ----------------
st.title("Theme-Heatmap")

with st.sidebar:
    st.subheader("Datenquelle (Aktien/ETF)")
    if IN_CLOUD:
        # In der Cloud kann TWS nie erreichbar sein -> Auswahl gar nicht erst
        # anbieten, sonst steht dauerhaft eine Warnung in der App.
        use_ibkr = False
        st.caption("Yahoo Finance (~15 min). Der IBKR-Umschalter erscheint "
                   "nur in der lokal gestarteten App – TWS/Gateway laeuft auf "
                   "deinem Rechner.")
    else:
        source = st.radio("Quelle",
                          ["Yahoo Finance (~15 min)", "IBKR (TWS/Gateway, live)"],
                          label_visibility="collapsed")
        use_ibkr = source.startswith("IBKR")
    if use_ibkr:
        ib_host = st.text_input("Host", "127.0.0.1")
        ib_port = st.number_input("Port (7496 live / 7497 paper)", value=7496, step=1)
        ib_cid = st.number_input("Client-ID", value=17, step=1)
        ok_ib, msg_ib = ibkr_check(ib_host, int(ib_port))
        (st.success if ok_ib else st.warning)(msg_ib)
        st.caption("IBKR: max. ~60 Abrufe je 10 Minuten. Grosse Universen "
                   "laufen in die Pacing-Sperre – Ergebnis wird 5 Minuten "
                   "zwischengespeichert.")
    st.caption("Futures/Makro laufen immer ueber Yahoo.")
    st.subheader("Auto-Refresh")
    interval = st.selectbox("Intervall", ["Aus", "60 s", "5 min", "15 min"], index=0,
                            label_visibility="collapsed")
    if st.button("Jetzt aktualisieren"):
        st.cache_data.clear()

ms = {"Aus": 0, "60 s": 60_000, "5 min": 300_000, "15 min": 900_000}[interval]
if ms:
    st_autorefresh(interval=ms, key="auto_refresh")

# ----- Daten aus dem taeglichen GitHub-Actions-Lauf (scanner/run_daily.py) -----
DATA_DIR = os.path.join(BASE, "data")
SCAN_DIR = os.path.join(DATA_DIR, "scan")
SCANNER_CONFIG = os.path.join(BASE, "scanner_config.json")
BREADTH_UNIVERSES = {
    "sp500": "S&P 500 (RSP-Logik)", "ndx": "Nasdaq 100 (QQQE-Logik)",
    "dow": "Dow Jones 30", "core": "S&P 500 + Nasdaq 100 + Dow",
    "nasdaq": "Nasdaq Composite", "r2000": "Russell 2000",
    "cap1b": "Market Cap ab 1 Mrd $", "all": "Gesamt", "scan": "Scanner-Liste",
}
BENCH_FOR = {"sp500": "SPY", "ndx": "QQQ", "dow": "SPY", "core": "SPY",
             "nasdaq": "QQQ", "r2000": "IWM", "cap1b": "SPY", "all": "SPY",
             "scan": "SPY"}
# Breadth-Score "Trend-Struktur" 0-100 (eigene Konstruktion nach dem Aufbau
# der Folie "Market Metrics - Summary"): Mittel der Teilnahme-Quoten, die den
# Trendzustand beschreiben. >= 60 Risk-on, 40-60 neutral, < 40 Risk-off.
SCORE_COLS = ["p_ab_e10", "p_ab_e20", "p_ab50", "p_ab200", "p_e10_ge_e20",
              "p_s50_ge_s200", "p_up_1m", "p_range20_hi"]
SCORE_UNIVERSES = ["ndx", "sp500", "core", "cap1b"]      # wie auf der Folie
MARKET_METRICS = [            # (Spalte, Label, Typ: p = Prozent, c = Zaehler-Paar)
    ("adv", "Day Chg", "c:adv:dec"),
    ("p_up_open", "Open Chg", "p"),
    ("p_up_1w", "Week", "p"), ("p_up_1m", "Month", "p"), ("p_up_3m", "Qtr", "p"),
    ("p_up_6m", "Half Year", "p"), ("p_up_1y", "Year", "p"),
    ("p_ab_e10", "Price to EMA10", "p"), ("p_ab_e20", "Price to EMA20", "p"),
    ("p_ab20", "Price to SMA20", "p"), ("p_ab50", "Price to SMA50", "p"),
    ("p_ab200", "Price to SMA200", "p"),
    ("p_e10_ge_e20", "EMA10 >= EMA20", "p"), ("p_s20_ge_s50", "SMA20 >= SMA50", "p"),
    ("p_s50_ge_s200", "SMA50 >= SMA200", "p"),
    ("p_full_stack", "SMA20 >= SMA50 >= SMA200", "p"),
    ("up4", "4% Up vs 4% Down", "c:up4:dn4"),
    ("nh20", "New 20-Day High/Low", "c:nh20:nl20"),
    ("nh", "New 52-Wk High/Low", "c:nh:nl"),
    ("p_range20_hi", "Price-to-20 Day Range", "p"),
]


def trend_score(row: pd.Series) -> float:
    vals = [row[c] for c in SCORE_COLS if c in row.index and pd.notna(row[c])]
    return float(np.mean(vals)) if vals else np.nan


def score_label(s: float) -> tuple:
    """(Label, Farbe, Multiplikator fuers Risiko je Trade)."""
    if pd.isna(s):
        return "–", "#8a93b8", np.nan
    if s >= 60:
        return "RISK-ON", MINT, 1.0
    if s >= 40:
        return "NEUTRAL", "#ffd166", 0.5
    return "RISK-OFF", "#ff5fa2", 0.25


def score_card(title: str, s: float) -> str:
    lbl, col, _ = score_label(s)
    txt = "–" if pd.isna(s) else f"{s:.0f}"
    w = 0 if pd.isna(s) else s
    return (f"<div style='background:#10182f;border:1px solid #243063;"
            f"border-radius:8px;padding:10px 12px;flex:1;min-width:150px'>"
            f"<div style='color:#9fb0e8;font-size:11px'>{title}</div>"
            f"<div style='color:{col};font-size:26px;font-weight:900'>{txt}</div>"
            f"<div style='background:#243063;height:5px;border-radius:3px'>"
            f"<div style='background:{col};width:{w:.0f}%;height:100%;"
            f"border-radius:3px'></div></div>"
            f"<div style='color:{col};font-size:11px;font-weight:800;"
            f"margin-top:4px'>{lbl}</div></div>")


def market_metrics_table(row: pd.Series) -> pd.DataFrame:
    """Tabelle wie auf der Folie: je Kennzahl Above / Below / Anteil."""
    n = int(row["n"]) if pd.notna(row.get("n")) else 0
    out = []
    for col, label, typ in MARKET_METRICS:
        if typ == "p":
            if col not in row.index or pd.isna(row[col]):
                continue
            up = int(round(row[col] / 100 * n))
            out.append((label, up, n - up, row[col]))
        else:
            _, a, b = typ.split(":")
            if a not in row.index or pd.isna(row[a]):
                continue
            up, dn = int(row[a]), int(row[b])
            share = up / (up + dn) * 100 if up + dn else np.nan
            out.append((label, up, dn, share))
    return pd.DataFrame(out, columns=["Kennzahl", "Above", "Below", "Anteil %"])
BREADTH_RANGES = {"3M": 63, "6M": 126, "1J": 252, "2J": 504, "Alles": None}
BREADTH_PANELS = ["Benchmark", "% ueber Moving Averages", "Stages",
                  "Neue Hochs - Tiefs", "A/D-Linie", "McClellan-Oszillator",
                  "Up 4% / Down 4%", "Stockbee-Ratio 5T / 10T",
                  "+-25 % im Quartal", "Scanner-Treffer"]
TREND_OPTS = {None: "aus", "stage2": "Stage 2 (ueber steigender SMA200)",
              "sma50_above_sma200": "SMA50 > SMA200",
              "above_sma200": "Close > SMA200"}


def read_data_csv(path: str) -> pd.DataFrame:
    """Daten-CSV lesen; Ticker wie 'NA' bleiben Ticker statt NaN."""
    if not os.path.exists(path):
        return pd.DataFrame()
    df = pd.read_csv(path, keep_default_na=False, na_values=[""])
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
    return df


@st.cache_data(ttl=600, show_spinner=False)
def load_breadth(freq: str) -> pd.DataFrame:
    return read_data_csv(os.path.join(DATA_DIR, f"breadth_{freq}.csv"))


@st.cache_data(ttl=600, show_spinner=False)
def load_benchmarks() -> pd.DataFrame:
    return read_data_csv(os.path.join(DATA_DIR, "benchmarks.csv"))


@st.cache_data(ttl=600, show_spinner=False)
def load_data_meta() -> dict:
    import json as _json
    path = os.path.join(DATA_DIR, "meta.json")
    if not os.path.exists(path):
        return {}
    try:
        # utf-8-sig: auch Dateien mit BOM (z.B. unter Windows gespeichert)
        with open(path, encoding="utf-8-sig") as f:
            return _json.load(f)
    except ValueError:
        return {}



@st.cache_data(ttl=600, show_spinner=False)
def load_scan_snapshot() -> pd.DataFrame:
    return read_data_csv(os.path.join(SCAN_DIR, "snapshot.csv"))


@st.cache_data(ttl=600, show_spinner=False)
def load_scan_history() -> pd.DataFrame:
    return read_data_csv(os.path.join(SCAN_DIR, "scan_history.csv"))


@st.cache_data(ttl=600, show_spinner=False)
def load_industry_rs() -> pd.DataFrame:
    """Industrie-RS aus dem Nachtlauf (data/industry_rs.csv)."""
    return read_data_csv(os.path.join(DATA_DIR, "industry_rs.csv"))




@st.cache_data(ttl=600, show_spinner=False)
def load_sector_rs() -> pd.DataFrame:
    """Sektor-RS aus dem Nachtlauf (data/sector_rs.csv)."""
    return read_data_csv(os.path.join(DATA_DIR, "sector_rs.csv"))


# ---------------- Branchen-Staerke: RS-Baustein des 14-Uhr-Briefings ----------------
SECT_DE = {"Technology": "Technologie", "Health Care": "Gesundheit",
           "Finance": "Finanzen", "Energy": "Energie",
           "Consumer Discretionary": "Zyklischer Konsum",
           "Consumer Staples": "Basiskonsum", "Industrials": "Industrie",
           "Basic Materials": "Grundstoffe",
           "Telecommunications": "Telekommunikation", "Utilities": "Versorger",
           "Real Estate": "Immobilien", "Miscellaneous": "Sonstige"}
QUAD_DE = {"stark": MINT, "verbessert": "#ffd166", "schwaecht ab": "#7aa2ff",
           "schwach": "#ff5fa2"}
IND_TOP, IND_STRONG = 50, 75           # obere Haelfte / stark, wie im Briefing
RS_WIN = [("d", "Tag"), ("w", "Woche"), ("m", "Monat"), ("q", "Quartal"),
          ("h", "Halbjahr"), ("y", "Jahr")]


def col_rank99(v):
    """Rangfarbe wie im Briefing: ab 75 gruen, unter 25 rot."""
    if pd.isna(v):
        return ""
    if v >= IND_STRONG:
        return "color: #3fe0a0; font-weight: 700"
    if v < 25:
        return "color: #e05a5a; font-weight: 700"
    return ""


def col_lead(v):
    """RS der Gruppe: obere Haelfte gruen (fuehrend), sonst gedimmt."""
    if pd.isna(v):
        return ""
    return "color: #3fe0a0; font-weight: 700" if v >= IND_TOP else "color: #8a93b8"


def render_sector_rs(df: pd.DataFrame) -> None:
    """Sektoren Woche gegen Monat – Streudiagramm und Tabelle. Raenge 0-99
    aus den Medianen der Mitglieder (1-Mrd-Universum), nicht aus ETF-Kursen."""
    import plotly.graph_objects as go

    d = df.copy()
    d["Label"] = d["Sector"].map(SECT_DE).fillna(d["Sector"])
    fig = go.Figure()
    for x0, x1, y0, y1, col in ((50, 99, 50, 99, MINT), (50, 99, 0, 50, "#ffd166"),
                                (0, 50, 50, 99, "#7aa2ff"), (0, 50, 0, 50, "#ff5fa2")):
        fig.add_shape(type="rect", x0=x0, x1=x1, y0=y0, y1=y1, layer="below",
                      fillcolor=col, opacity=0.08, line_width=0)
    for q, ax, ay in (("stark", 98, 98), ("verbessert", 98, 1),
                      ("schwaecht ab", 1, 98), ("schwach", 1, 1)):
        fig.add_annotation(x=ax, y=ay, text=q, showarrow=False,
                           xanchor="right" if ax > 50 else "left",
                           yanchor="top" if ay > 50 else "bottom",
                           font=dict(color=QUAD_DE[q], size=12))
    fig.add_trace(go.Scatter(
        x=d["w"], y=d["m"], mode="markers+text", text=d["Label"],
        textposition="top center", textfont=dict(color="#fff", size=11),
        marker=dict(size=13, color=[QUAD_DE.get(q, "#8a93b8") for q in d["Quadrant"]],
                    line=dict(color=NAVY_BG, width=1.5)),
        customdata=np.stack([d["n"], d["med_w"], d["med_m"], d["SecRS"]], axis=-1),
        hovertemplate=("<b>%{text}</b> · %{customdata[0]} Titel<br>"
                       "Woche Rang %{x:.0f} (Median %{customdata[1]:+.1f} %)<br>"
                       "Monat Rang %{y:.0f} (Median %{customdata[2]:+.1f} %)<br>"
                       "Mix RS %{customdata[3]:.0f}<extra></extra>"),
        showlegend=False))
    fig.add_hline(y=50, line=dict(color="#4a5a8a", width=1))
    fig.add_vline(x=50, line=dict(color="#4a5a8a", width=1))
    fig.update_layout(
        title=dict(text="Sektoren · Woche gegen Monat (Rang 0-99 je Fenster)",
                   font=dict(size=15, color="#fff")),
        height=440, margin=dict(t=45, l=0, r=0, b=0),
        paper_bgcolor=NAVY_BG, plot_bgcolor=NAVY_BG, font=dict(color="#fff"),
        xaxis=dict(title="Woche RS", range=[-4, 104], gridcolor="#243063",
                   zeroline=False),
        yaxis=dict(title="Monat RS", range=[-4, 104], gridcolor="#243063",
                   zeroline=False))
    st.plotly_chart(fig, use_container_width=True, key="sector_rs_chart")

    tbl = pd.DataFrame({
        "Sektor": d["Label"], "Titel": d["n"].astype(int),
        "Woche RS": d["w"], "Monat RS": d["m"], "Quadrant": d["Quadrant"],
        "Quartal RS": d["q"], "Mix RS": d["SecRS"],
        "Monat %": d["med_m"], "Quartal %": d["med_q"],
    }).sort_values("Mix RS", ascending=False)

    def col_quad(v):
        c = QUAD_DE.get(v)
        return f"color: {c}; font-weight: 700" if c else ""

    st.dataframe(
        tbl.style
        .map(col_rank99, subset=["Woche RS", "Monat RS", "Quartal RS"])
        .map(col_lead, subset=["Mix RS"])
        .map(col_quad, subset=["Quadrant"])
        .map(col_pct, subset=["Monat %", "Quartal %"])
        .format({**{c: fmt_num("{:.0f}") for c in
                    ["Woche RS", "Monat RS", "Quartal RS", "Mix RS"]},
                 "Monat %": fmt_num("{:+.1f}"), "Quartal %": fmt_num("{:+.1f}")}),
        use_container_width=True, hide_index=True, height=42 + 35 * len(tbl))


def render_industry_block(ind_rs: pd.DataFrame, snap: pd.DataFrame,
                          key: str, with_top: bool = True) -> None:
    """Branchen-Tabelle mit den Filtern des Briefings und – optional – den
    zehn groessten Titeln einer Branche nach Boersenwert (aus dem Snapshot)."""
    if ind_rs.empty or "w" not in ind_rs.columns:
        st.info("Branchen-RS im neuen Format erscheint nach dem naechsten "
                "Nachtlauf (data/industry_rs.csv).")
        return
    d = ind_rs.copy()
    n_all = len(d)
    n_top = int((d["IndRS"] >= IND_TOP).sum())
    n_strong = int((d["IndRS"] >= IND_STRONG).sum())
    opts = {f"Alle ({n_all})": "all",
            f"Obere Haelfte, fuehrend ({n_top})": "top",
            f"Stark, RS ab {IND_STRONG} ({n_strong})": "strong",
            f"Untere Haelfte ({n_all - n_top})": "low"}
    pick = st.radio("Filter", list(opts), horizontal=True,
                    key=f"ind_filter_{key}", label_visibility="collapsed")
    f = opts[pick]
    if f == "top":
        d = d[d["IndRS"] >= IND_TOP]
    elif f == "strong":
        d = d[d["IndRS"] >= IND_STRONG]
    elif f == "low":
        d = d[d["IndRS"] < IND_TOP]
    d = d.sort_values(["IndRS", "comp"], ascending=False)

    view = pd.DataFrame({
        "Branche": d["Industry"], "RS": d["IndRS"], "Titel": d["n"].astype(int),
        **{lbl: d[k] for k, lbl in RS_WIN},
        "Monat %": d["med_m"], "Quartal %": d["med_q"],
        "Sektor": d["Sector"].map(SECT_DE).fillna(d["Sector"]),
        "Groesste Titel (Ø-Umsatz)": d["syms"].fillna("").str.replace("|", ", "),
    })
    rank_cols = [lbl for _, lbl in RS_WIN]
    st.dataframe(
        view.style
        .map(col_lead, subset=["RS"])
        .map(col_rank99, subset=rank_cols)
        .map(col_pct, subset=["Monat %", "Quartal %"])
        .format({**{c: fmt_num("{:.0f}") for c in ["RS"] + rank_cols},
                 "Monat %": fmt_num("{:+.1f}"), "Quartal %": fmt_num("{:+.1f}")}),
        use_container_width=True, hide_index=True,
        height=min(42 + 35 * len(view), 700), key=f"ind_table_{key}")

    if not with_top or snap is None or snap.empty:
        return
    choice = st.selectbox("Branche -> die zehn groessten Titel nach Boersenwert",
                          ["–"] + list(d["Industry"]), key=f"ind_pick_{key}")
    if choice == "–":
        return
    # wie im Briefing: nur das 1-Mrd-Universum, aus dem auch der RS stammt
    t = (snap[(snap["Industry"] == choice) & (snap["MarketCap"] >= 1e9)]
         .sort_values("MarketCap", ascending=False).head(10))
    if t.empty:
        st.caption("Keine Titel dieser Branche im Snapshot.")
        return
    col = lambda c: t[c] if c in t.columns else pd.Series(np.nan, index=t.index)
    top = pd.DataFrame({
        "Ticker": t["Ticker"], "Unternehmen": t["Name"],
        "Boersenwert Mrd $": t["MarketCap"] / 1e9,
        "Ø-Umsatz 20T Mio $": col("AVOL$") / 1e6,
        "Tag %": col("Chg%"), "Woche %": col("Perf1W%"),
        "Monat %": col("Perf1M%"), "Quartal %": col("Perf3M%"),
        "Stage": col("SubStage").fillna(col("Stage")),
        "zum 52W-Hoch %": col("FromHigh%"), "Ind-RS": col("IndRS"),
    })
    pct_cols = ["Tag %", "Woche %", "Monat %", "Quartal %"]
    ticker_table(
        top.style
        .map(col_pct, subset=pct_cols)
        .map(col_stage, subset=["Stage"])
        .map(col_lead, subset=["Ind-RS"])
        .format({"Boersenwert Mrd $": fmt_num("{:,.1f}"),
                 "Ø-Umsatz 20T Mio $": fmt_num("{:,.0f}"),
                 "zum 52W-Hoch %": fmt_num("{:+.1f}"), "Ind-RS": fmt_num("{:.0f}"),
                 **{c: fmt_num("{:+.1f}") for c in pct_cols}}),
        top, key=f"ind_top_{key}", name_col="Unternehmen",
        use_container_width=True, hide_index=True, height=42 + 35 * len(top))
    st.caption(f"{choice}: die {len(top)} groessten Titel nach Boersenwert "
               f"(von {int(ind_rs.loc[ind_rs['Industry'] == choice, 'n'].iloc[0])} "
               "im 1-Mrd-Universum). Stage = Unterphase aus dem Nachtlauf.")


# ---------------- RS Composite je Titel (14-Uhr-Briefing / "RS Central") ----------------
RS_BENCH = ["QQQ", "SMH", "XLK", "IGV"]      # Vergleichswerte wie im Briefing
RS_LOOKS = [1, 5, 21, 63, 126]               # Handelstage
RS_START_POS = 12                            # Start-Setup: >= 12 von 20 positiv


@st.cache_data(ttl=QUOTE_TTL, show_spinner=False)
def rs_composite(tickers: tuple) -> pd.DataFrame:
    """RS Composite wie im 14-Uhr-Briefing: Mittel aus bis zu 20 Vergleichen
    (4 Vergleichswerte x 5 Zeitraeume) der Kursaenderung des Titels minus
    der des Vergleichswerts, geteilt durch die ATR14 des Titels in Prozent.
    Ueber 0 = im Schnitt staerker als die Vergleichswerte. RS_pos = Zahl der
    positiven Vergleiche, RS_rank = Rang 0-99 des Composite im Universum."""
    d = fetch_bulk(tuple(tickers), HISTORY_PERIOD)
    C = d.get("Close")
    if C is None or C.empty:
        return pd.DataFrame()
    H, L = d.get("High", C), d.get("Low", C)
    B = fetch_closes(tuple(RS_BENCH), HISTORY_PERIOD)
    bench = {b: B[b].dropna() for b in RS_BENCH if b in B.columns}
    out = {}
    for t in C.columns:
        c = C[t].dropna()
        if len(c) < 30 or not bench:
            continue
        h, l = H[t].reindex(c.index), L[t].reindex(c.index)
        tr = pd.concat([h - l, (h - c.shift()).abs(),
                        (l - c.shift()).abs()], axis=1).max(axis=1)
        atr_pct = tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1] / c.iloc[-1] * 100
        if not atr_pct > 0:
            continue
        vals = []
        for bc in bench.values():
            for n in RS_LOOKS:
                if len(c) > n and len(bc) > n:
                    rt = (c.iloc[-1] / c.iloc[-(n + 1)] - 1) * 100
                    rb = (bc.iloc[-1] / bc.iloc[-(n + 1)] - 1) * 100
                    vals.append((rt - rb) / atr_pct)
        if vals:
            out[t] = {"RS_comp": float(np.mean(vals)),
                      "RS_pos": int(sum(v > 0 for v in vals)), "RS_n": len(vals)}
    df = pd.DataFrame(out).T
    if df.empty:
        return df
    df = df.astype({"RS_comp": float, "RS_pos": int, "RS_n": int})
    df["RS_rank"] = ((df["RS_comp"].rank(method="average") - 1)
                     / max(len(df) - 1, 1) * 99).round()
    df.index.name = "Ticker"
    return df


def col_rs_comp(v):
    if pd.isna(v):
        return ""
    return ("color: #3fe0a0; font-weight: 700" if v > 0
            else "color: #e05a5a; font-weight: 700" if v < 0 else "")


VIEWS = ["Sector-Map", "Stock Map", "Futures / Makro", "OvsD", "Generaele",
         "Breadth", "Correction Risk", "Scanner", "Leader-Baum", "ATR-Matrix",
         "Theme Tracker", "Kalender", "Universum"]
# Bewusst kein st.tabs: Streamlit fuehrt bei jedem Rerun ALLE Tab-Bloecke aus,
# auch die unsichtbaren. Da in fast jedem Block ein Yahoo-Download steckt,
# dauert ein Durchlauf so ueber eine Minute. Mit der Auswahl laeuft nur der
# sichtbare Block.
view = st.segmented_control("Ansicht", VIEWS, default=VIEWS[0], key="view_pick",
                            label_visibility="collapsed")
# Abwaehlen (Klick auf die aktive Schaltflaeche) wuerde None liefern
view = view or st.session_state.get("view_last", VIEWS[0])
st.session_state["view_last"] = view

# ----- Tab 1: Sector-Map (Aktien/ETF-Universum) -----
if view == "Sector-Map":
    universe = load_csv(TICKER_FILE)
    if universe.empty:
        st.warning("Universum leer – Tab 'Universum'.")
    else:
        tf = st.radio("Zeitfenster", list(TIMEFRAMES.keys()), horizontal=True,
                      label_visibility="collapsed", key="tf_stocks")
        tickers = tuple(universe["Ticker"])
        with st.spinner("Lade Kurse..."):
            closes = None
            if use_ibkr and not ok_ib:
                # Portcheck ist schon durchgefallen – gar nicht erst verbinden
                st.warning(f"IBKR uebersprungen: {msg_ib} Daten kommen von "
                           "Yahoo (~15 min).")
            elif use_ibkr:
                try:
                    closes = fetch_closes_ibkr(tickers, ib_host, int(ib_port), int(ib_cid))
                    skipped = [t for t in tickers if t not in closes.columns]
                    st.sidebar.success(f"IBKR: {closes.shape[1]} Ticker")
                    if skipped:
                        st.sidebar.caption(f"Yahoo-Fallback: {', '.join(skipped)}")
                        closes = closes.join(fetch_closes(tuple(skipped)), how="outer")
                except Exception as e:
                    st.error(f"IBKR-Abruf fehlgeschlagen ({type(e).__name__}: "
                             f"{e}). Haeufig: Client-ID {int(ib_cid)} schon in "
                             "Benutzung, Pacing-Sperre (zu viele Abrufe) oder "
                             "fehlende Marktdaten-Berechtigung. Daten kommen "
                             "von Yahoo (~15 min).")
            if closes is None:
                closes = fetch_closes(tickers)
            sizes = fetch_sizes(tickers)
            if not sizes.notna().any():
                # Yahoo verweigert die Profil-Abrufe (passiert auf Server-IPs).
                # Ersatzmass aus dem ohnehin geladenen Kurs-/Volumendownload:
                # Dollar-Volumen der letzten 20 Tage – sonst bliebe die Karte leer.
                vol = fetch_bulk(tickers, HISTORY_PERIOD).get("Volume")
                if vol is not None and not vol.empty:
                    sizes = (closes.iloc[-20:] * vol.reindex(
                        index=closes.index, columns=closes.columns
                    ).iloc[-20:]).mean().rename("Size")
                st.caption("Market Cap von Yahoo nicht verfuegbar – "
                           "Kachelgroesse ersatzweise nach Dollar-Volumen "
                           "(20 Tage).")
        with st.spinner("Berechne RVOL / ATR-Extension..."):
            sig = fetch_signals(tickers)
        with st.spinner("Bestimme Stages..."):
            stages = stage_analysis(tickers)
        with st.spinner("Berechne RS Composite..."):
            rs_df = rs_composite(tickers)        # gleicher Download-Cache
        df = prepare(universe, closes, sizes, tf)
        if not stages.empty:
            df = df.merge(stages[["Stage"]], left_on="Ticker",
                          right_index=True, how="left")
            df["Stage"] = df["Stage"].fillna("–")
        if not rs_df.empty:
            df = df.merge(rs_df[["RS_comp", "RS_rank"]], left_on="Ticker",
                          right_index=True, how="left")
        if df.empty:
            st.error("Keine Kursdaten geladen. Meist drosselt Yahoo gerade "
                     "die Abrufe – in einer Minute nochmal 'Jetzt "
                     "aktualisieren' druecken. Bleibt es dabei, die Ticker "
                     "im Tab 'Universum' pruefen.")
        else:
            limit = TIMEFRAMES[tf][1]
            picked = render_treemap(df, tf, limit, key="map_stocks",
                                    signals=sig, keep_order=True)
            if not sig.empty:
                sig_hot = sig.copy()
                sig_hot["hot"] = sig_hot["RVOL_live"].fillna(
                    sig_hot["RVOL_prev"])
                live_mode = sig_hot["RVOL_live"].notna().any()
                hot = sig_hot[sig_hot["hot"] >= 1.5].sort_values(
                    "hot", ascending=False)
                mode_txt = ("live, Run-Rate" if live_mode
                            else "Abschluss Vortag – Boerse geschlossen")
                if not hot.empty:
                    st.caption(
                        f"Mint-Rahmen = RVOL >= 1.5 ({mode_txt}): "
                        + " · ".join(f"{t} {r.hot:.1f}x"
                                     for t, r in hot.head(8).iterrows()))
                else:
                    st.caption(f"RVOL-Modus: {mode_txt} · kein Wert >= 1.5.")
            if "Stage" in df.columns and (df["Stage"] != "–").any():
                render_stage_dashboard(df[["Ticker", "Stage", "1D"]], "sector",
                                       "Stage-Analyse · Sector-Map")
                st.caption(
                    "Hauptstufe nach Weinstein (Kurs zu SMA200 und dessen "
                    "20-Tage-Steigung), Unterphasen nach Steve Jacobs: 2B/4B = "
                    "neues 20-Tage-Hoch/-Tief, 2C/4C = >= 3 ATR vom EMA10, "
                    "1B/3A = ueber SMA50. Bullish = Stage 1 + 2.")
            # --- Branchen-Staerke (RS-Baustein des 14-Uhr-Briefings) ---
            sec_rs_df, ind_rs_df = load_sector_rs(), load_industry_rs()
            st.markdown("#### Branchen-Staerke")
            if sec_rs_df.empty or "w" not in sec_rs_df.columns:
                st.info("Erscheint nach dem naechsten Nachtlauf: der Lauf "
                        "schreibt dann data/sector_rs.csv und industry_rs.csv "
                        "im Format des 14-Uhr-Briefings.")
            else:
                st.caption(
                    '"Eine Regel": nur Aktien aus Branchen der oberen Haelfte '
                    "nach relativer Staerke. Grundlage ist das Universum ab "
                    "1 Mrd $ mit der Nasdaq-Brancheneinteilung, je Fenster der "
                    "Median der Mitglieder; Rang 0-99 je Fenster, RS = Rang des "
                    "Mix (Woche 1, Monat 2, Quartal 3, Halbjahr 2, Jahr 1). "
                    "Gruen = obere Haelfte, fuehrend. Uebernommen aus dem "
                    "14-Uhr-Briefing.")
                render_sector_rs(sec_rs_df)
                st.markdown("**Branchen**")
                render_industry_block(ind_rs_df, load_scan_snapshot(),
                                      key="sector")
            st.caption(
                f"{tf} = letzter Kurs vs. Close vor {TIMEFRAMES[tf][0]} Handelstag(en) · "
                f"Skala ±{limit:.0f} % · Stand: {closes.index[-1]:%Y-%m-%d} · "
                f"Quelle: {'IBKR' if use_ibkr else 'Yahoo (~15 min)'}"
            )
            if picked:
                hit_p = df[df["Ticker"] == picked]
                nm = hit_p["Name"]
                render_detail_chart(picked, nm.iloc[0] if len(nm) else picked)
                if not stages.empty and picked in stages.index:
                    code_p = stages.loc[picked, "Stage"]
                    st.caption(f"Stage {code_p} · {STAGE_LABELS.get(code_p, '')}")

            # --- Tabelle: alle Werte unter der Map ---
            st.markdown("#### Alle Werte")
            tbl_all = df[["Ticker", "Name", "Theme", "Last",
                          "1D", "1W", "2W", "4W"]].copy()
            tbl_all = tbl_all.rename(columns={"Last": "Kurs"})
            tbl_all = tbl_all.merge(sig, left_on="Ticker", right_index=True,
                                    how="left")
            tbl_all = tbl_all.rename(columns={
                "ATRext": "ATR-Ext", "RVOL_live": "RVOL live",
                "RVOL_prev": "RVOL VT"})
            if not stages.empty:
                tbl_all = tbl_all.merge(stages[["Stage", "Phase"]],
                                        left_on="Ticker", right_index=True,
                                        how="left")
                tbl_all.insert(3, "Stage", tbl_all.pop("Stage"))
            if not rs_df.empty:
                tbl_all = tbl_all.merge(rs_df, left_on="Ticker",
                                        right_index=True, how="left")
                pos = 4 if "Stage" in tbl_all.columns else 3
                tbl_all.insert(pos, "RS Comp", tbl_all.pop("RS_comp"))
                tbl_all.insert(pos + 1, "RS Rang", tbl_all.pop("RS_rank"))
                tbl_all.insert(pos + 2, "RS +/20", tbl_all.pop("RS_pos"))
                tbl_all = tbl_all.drop(columns=["RS_n"])
            if "FromOpen" in tbl_all.columns:
                tbl_all.insert(tbl_all.columns.get_loc("1D") + 1, "ab Open",
                               tbl_all.pop("FromOpen"))
            tbl_all = (tbl_all.sort_values("1D", ascending=False)
                       .reset_index(drop=True))
            pct_c = [c for c in ["1D", "ab Open", "1W", "2W", "4W"]
                     if c in tbl_all.columns]

            def col_rvol(v):
                if pd.isna(v):
                    return ""
                if v >= 1.5:
                    return "background-color: rgba(63,224,160,0.75); color: #fff"
                if v >= 1.0:
                    return f"background-color: {NAVY_CARD}; color: #fff"
                return "color: #9fb0e8"

            styled_all = (tbl_all.style
                          .map(col_pct, subset=pct_c)
                          .map(col_rvol, subset=["RVOL live", "RVOL VT"])
                          .format({k: fmt_num(v) for k, v in
                                   {"Kurs": "{:,.2f}", "RVOL live": "{:.2f}",
                                    "RVOL VT": "{:.2f}", "ATR-Ext": "{:+.1f}",
                                    **{c: "{:+.2f} %" for c in pct_c}}.items()}))
            if "Stage" in tbl_all.columns:
                styled_all = styled_all.map(col_stage, subset=["Stage"])
            if "RS Comp" in tbl_all.columns:
                styled_all = (styled_all
                              .map(col_rs_comp, subset=["RS Comp"])
                              .map(col_rank99, subset=["RS Rang"])
                              .map(lambda v: "color: #3fe0a0; font-weight: 700"
                                   if pd.notna(v) and v >= RS_START_POS else "",
                                   subset=["RS +/20"])
                              .format({"RS Comp": fmt_num("{:+.2f}"),
                                       "RS Rang": fmt_num("{:.0f}"),
                                       "RS +/20": fmt_num("{:.0f}")}))
            ticker_table(styled_all, tbl_all, key="tbl_all", name_col="Name",
                         use_container_width=True, hide_index=True,
                         height=42 + 35 * len(tbl_all))
            st.caption(
                "Sortiert nach 1D · Spaltenkopf anklicken zum Umsortieren · Zeile "
                "oder Ticker anklicken -> Detail-Chart darunter · ab Open = "
                "letzter Kurs gegen den Eroeffnungskurs der Session (vor "
                "15:30 Uhr DE: die letzte abgeschlossene Session) · "
                "RVOL >= 1.5 hervorgehoben · RS Comp (14-Uhr-Briefing) = Mittel "
                f"der Mehrleistung gegen {', '.join(RS_BENCH)} ueber "
                f"{', '.join(map(str, RS_LOOKS))} Handelstage in ATR-Einheiten "
                "des Titels, ueber 0 = staerker als die Vergleichswerte · "
                "RS Rang = Rang 0-99 des Composite in dieser Map · RS +/20 = "
                f"positive Vergleiche, ab {RS_START_POS} = Start-Setup. Die "
                "Vergleichswerte sind Tech-lastig; fuer Energie oder Versorger "
                "misst das die Staerke gegen Tech, nicht gegen den Gesamtmarkt.")

# ----- Tab 2: Futures/Makro -----
if view == "Futures / Makro":
    fut = load_csv(FUTURES_FILE)
    if fut.empty:
        st.warning("futures.csv ist leer.")
    else:
        tff = st.radio("Zeitfenster", list(TIMEFRAMES_FUT.keys()), horizontal=True,
                       label_visibility="collapsed", key="tf_fut")
        with st.spinner("Lade Futures..."):
            closes_f = fetch_closes(tuple(fut["Ticker"]))
        dff = prepare(fut, closes_f, None, tff)
        if dff.empty:
            st.error("Keine Futures-Daten.")
        else:
            limit_f = TIMEFRAMES_FUT[tff][1]
            picked_f = render_treemap(dff, tff, limit_f, key="map_fut",
                                      label_col="Name")
            st.caption(
                f"{tff} = letzter Kurs vs. Close vor {TIMEFRAMES_FUT[tff][0]} Handelstag(en) · "
                f"Skala ±{limit_f:.0f} % · Kacheln gleich gross · Stand: "
                f"{closes_f.index[-1]:%Y-%m-%d} · Quelle: Yahoo. "
                f"Hinweis: VIX/VIX3M sind hier roh dargestellt – gruen = Vola steigt."
            )
            if picked_f:
                nm = dff[dff["Ticker"] == picked_f]["Name"]
                render_detail_chart(picked_f,
                                    nm.iloc[0] if len(nm) else picked_f)

# ----- Tab 4: OvsD (Offensiv vs. Defensiv) -----
# Offensiv/Defensiv = Kern des Indikators (3 gegen 3). Zyklisch, Value und
# Growth stehen nur in Heatmap und Tabelle. Jeder Ticker genau einmal.
_OVSD = [
    ("XLK", "Offensiv", "XLK · Tech"), ("XLC", "Offensiv", "XLC · Comm"),
    ("XLY", "Offensiv", "XLY · Discretionary"),
    ("XLU", "Defensiv", "XLU · Utilities"), ("XLV", "Defensiv", "XLV · Health"),
    ("XLP", "Defensiv", "XLP · Staples"),
    ("XLB", "Zyklisch", "XLB · Materials"), ("XLE", "Zyklisch", "XLE · Energy"),
    ("XLF", "Zyklisch", "XLF · Financials"), ("XLI", "Zyklisch", "XLI · Industrials"),
    ("XLRE", "Zyklisch", "XLRE · Real Estate"),
    ("IVE", "Value", "IVE · S&P 500 Value"), ("IJJ", "Value", "IJJ · MidCap 400 Value"),
    ("IJS", "Value", "IJS · SmallCap 600 Value"),
    ("IVW", "Growth", "IVW · S&P 500 Growth"), ("IJK", "Growth", "IJK · MidCap 400 Growth"),
    ("IJT", "Growth", "IJT · SmallCap 600 Growth"),
]
OVSD_UNIVERSE = pd.DataFrame(_OVSD, columns=["Ticker", "Theme", "Name"])
assert OVSD_UNIVERSE["Ticker"].is_unique

if view == "OvsD":
    tfo = st.radio("Zeitfenster", list(TIMEFRAMES.keys()), horizontal=True,
                   label_visibility="collapsed", key="tf_ovsd")
    with st.spinner("Lade Sektoren..."):
        closes_o = fetch_closes(tuple(OVSD_UNIVERSE["Ticker"]), period="1y")
    dfo = prepare(OVSD_UNIVERSE, closes_o, None, tfo)
    if not dfo.empty:
        # Gleiche Gesamtflaeche pro Gruppe (sonst dominiert Zyklisch mit 5 Kacheln)
        dfo["Size"] = dfo.groupby("Theme")["Ticker"].transform(lambda s: 3.0 / len(s))
    if dfo.empty:
        st.error("Keine Sektordaten.")
    else:
        limit_o = TIMEFRAMES_FUT[tfo][1]      # Sektoren: engere Makro-Skala
        with st.spinner("Berechne RVOL / ATR-Extension..."):
            sig_o = fetch_signals(tuple(OVSD_UNIVERSE["Ticker"]))
        picked_o = render_treemap(dfo, tfo, limit_o, key="map_ovsd",
                                  label_col="Name", signals=sig_o)
        if not sig_o.empty:
            so = sig_o.copy()
            so["hot"] = so["RVOL_live"].fillna(so["RVOL_prev"])
            live_mode_o = so["RVOL_live"].notna().any()
            hot_o = so[so["hot"] >= 1.5].sort_values("hot", ascending=False)
            mode_o = ("live, Run-Rate" if live_mode_o
                      else "Abschluss Vortag – Boerse geschlossen")
            if not hot_o.empty:
                st.caption(f"Mint-Rahmen = RVOL >= 1.5 ({mode_o}): "
                           + " · ".join(f"{t} {r.hot:.1f}x"
                                        for t, r in hot_o.iterrows()))
            else:
                st.caption(f"RVOL-Modus: {mode_o} · kein Wert >= 1.5.")
        if picked_o:
            nm = dfo[dfo["Ticker"] == picked_o]["Name"]
            render_detail_chart(picked_o, nm.iloc[0] if len(nm) else picked_o)

        # --- Tabelle: alle Werte ---
        tbl_o = dfo[["Ticker", "Name", "Theme", "Last",
                     "1D", "1W", "2W", "4W"]].copy()
        tbl_o = tbl_o.rename(columns={"Last": "Kurs"})
        tbl_o = tbl_o.merge(sig_o, left_on="Ticker", right_index=True,
                            how="left")
        tbl_o = tbl_o.rename(columns={"ATRext": "ATR-Ext",
                                      "RVOL_live": "RVOL live",
                                      "RVOL_prev": "RVOL VT"})
        if "FromOpen" in tbl_o.columns:
            tbl_o.insert(tbl_o.columns.get_loc("1D") + 1, "ab Open",
                         tbl_o.pop("FromOpen"))
        tbl_o = tbl_o.sort_values("1D", ascending=False).reset_index(drop=True)
        pct_o = [c for c in ["1D", "ab Open", "1W", "2W", "4W"]
                 if c in tbl_o.columns]

        def col_rvol_o(v):
            if pd.isna(v):
                return ""
            if v >= 1.5:
                return "background-color: rgba(63,224,160,0.75); color: #fff"
            if v >= 1.0:
                return f"background-color: {NAVY_CARD}; color: #fff"
            return "color: #9fb0e8"

        ticker_table(
            tbl_o.style
            .map(col_pct, subset=pct_o)
            .map(col_rvol_o, subset=["RVOL live", "RVOL VT"])
            .format({"Kurs": "{:,.2f}", "RVOL live": "{:.2f}",
                     "RVOL VT": "{:.2f}", "ATR-Ext": "{:+.1f}",
                     **{c: "{:+.2f} %" for c in pct_o}}),
            tbl_o, key="tbl_ovsd", name_col="Name",
            use_container_width=True, hide_index=True,
            height=42 + 35 * len(tbl_o),
        )

        # --- OvsD-Indikator: Offense-Komposit / Defense-Komposit ---
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots

        col_mode, col_info = st.columns([1, 3])
        with col_mode:
            ovsd_mode = st.radio("Modus", ["Rolling", "Cumulative"],
                                 horizontal=True, key="ovsd_mode")

        c = closes_o.ffill().dropna()
        # Indikator bleibt bewusst auf den 3v3-Kernkompositen (dein Framework);
        # die Zyklisch/Neutral-Gruppe geht nur in die Heatmap, nicht ins Ratio.
        if ovsd_mode == "Rolling":
            off = (c["XLK"] + c["XLC"] + c["XLY"]) / 3.0
            def_ = (c["XLU"] + c["XLV"] + c["XLP"]) / 3.0
        else:   # Cumulative: Komposits auf 100 rebasiert ab Fensterstart
            reb = c / c.iloc[0] * 100.0
            off = (reb["XLK"] + reb["XLC"] + reb["XLY"]) / 3.0
            def_ = (reb["XLU"] + reb["XLV"] + reb["XLP"]) / 3.0
        ratio = (off / def_) * 100.0
        ema21 = ratio.ewm(span=21, adjust=False).mean()
        roc5 = ratio.pct_change(5) * 100.0            # Rotations-RoC (5 Tage)
        regime63 = ratio - ratio.shift(63)            # 63-Tage-Regime

        figo = make_subplots(rows=2, cols=1, shared_xaxes=True,
                             row_heights=[0.72, 0.28], vertical_spacing=0.04)
        figo.add_trace(go.Scatter(x=ratio.index, y=ema21, name="EMA 21",
                                  line=dict(color="#e05a5a", width=1.5)),
                       row=1, col=1)
        figo.add_trace(go.Scatter(x=ratio.index, y=ratio, name="OvsD-Ratio",
                                  line=dict(color=MINT, width=2.2),
                                  fill="tonexty",
                                  fillcolor="rgba(63,224,160,0.12)"),
                       row=1, col=1)
        figo.add_trace(go.Bar(x=roc5.index, y=roc5, name="RoC 5T",
                              marker_color=[MINT if v >= 0 else "#e05a5a"
                                            for v in roc5.fillna(0)]),
                       row=2, col=1)
        figo.add_hline(y=0, line=dict(color="#243063", width=1), row=2, col=1)

        # 63-Tage-Regime als Hintergrund (gruen = Offense-Regime, rot = Defense)
        reg = (regime63 > 0)
        seg_start = None
        prev = None
        for ts, val in reg.dropna().items():
            if prev is None or val != prev:
                if seg_start is not None:
                    figo.add_vrect(x0=seg_start, x1=ts,
                                   fillcolor=MINT if prev else "#e05a5a",
                                   opacity=0.07, line_width=0)
                seg_start = ts
            prev = val
        if seg_start is not None and prev is not None:
            figo.add_vrect(x0=seg_start, x1=reg.index[-1],
                           fillcolor=MINT if prev else "#e05a5a",
                           opacity=0.07, line_width=0)

        figo.update_layout(
            title=dict(text=f"OvsD-Indikator ({ovsd_mode}) · "
                            "(XLK+XLC+XLY) / (XLU+XLV+XLP) · ×100",
                       font=dict(size=15, color="#fff")),
            height=480, margin=dict(t=45, l=0, r=0, b=0),
            paper_bgcolor=NAVY_BG, plot_bgcolor=NAVY_BG,
            font=dict(color="#fff"), showlegend=True,
            legend=dict(orientation="h", y=1.10, x=1, xanchor="right"),
            bargap=0.1,
        )
        figo.update_xaxes(gridcolor="#243063")
        figo.update_yaxes(gridcolor="#243063", title_text="Ratio", row=1, col=1)
        figo.update_yaxes(gridcolor="#243063", title_text="RoC %", row=2, col=1)
        st.plotly_chart(figo, use_container_width=True, key="ovsd_line")

        above = ratio.iloc[-1] >= ema21.iloc[-1]
        r63 = regime63.dropna()
        reg_txt = ""
        if not r63.empty:
            reg_txt = (" · 63T-Regime: "
                       + ("OFFENSE (gruener Hintergrund)" if r63.iloc[-1] > 0
                          else "DEFENSE (roter Hintergrund)"))
        st.caption(
            f"Ratio {'ueber' if above else 'unter'} EMA-21 -> "
            f"{'Offense fuehrt (Risk-ON-Neigung)' if above else 'Defense fuehrt (Risk-OFF-Neigung)'} · "
            f"Letzter Wert: {ratio.iloc[-1]:.2f} vs. EMA {ema21.iloc[-1]:.2f}"
            f"{reg_txt} · Stand: {c.index[-1]:%Y-%m-%d}"
        )

# ----- Tab: Generaele (Mega-Cap-Baskets vs. Fussvolk) -----
GENERALS_FILE = os.path.join(BASE, "generals.csv")

if view == "Generaele":
    if not os.path.exists(GENERALS_FILE):
        st.error("generals.csv fehlt im App-Ordner.")
    else:
        gcol1, gcol2 = st.columns([3, 2])
        with gcol1:
            tfg = st.radio("Zeitfenster", list(TIMEFRAMES.keys()),
                           horizontal=True, label_visibility="collapsed",
                           key="tf_gen")
        with gcol2:
            agg_mode = st.radio("Aggregation", ["Median", "Mean"],
                                horizontal=True, key="gen_agg",
                                label_visibility="collapsed")

        gens = pd.read_csv(GENERALS_FILE)
        gens["Ticker"] = gens["Ticker"].astype(str).str.upper().str.strip()
        ew_map = gens.groupby("Sektor")["EW_ETF"].first().to_dict()
        allsyms = tuple(sorted(set(gens["Ticker"])
                               | set(gens["EW_ETF"].dropna()) | {"SPY"}))
        with st.spinner("Lade Generaele..."):
            closes_g = fetch_closes(allsyms)
        chg_g = compute_changes(closes_g)[tfg]

        spy = chg_g.get("SPY", np.nan)
        rows = []
        for sek, grp in gens.groupby("Sektor"):
            vals = chg_g.reindex(grp["Ticker"]).dropna()
            if vals.empty:
                continue
            agg = vals.median() if agg_mode == "Median" else vals.mean()
            ew = chg_g.get(ew_map.get(sek), np.nan)
            rows.append({
                "Sektor": sek,
                "Generaele %": agg,
                "vs SPY %": agg - spy,
                "Fussvolk (EW-ETF) %": ew,
                "Spread G-EW %": agg - ew if pd.notna(ew) else np.nan,
                "Staerkster": f"{vals.idxmax()} {vals.max():+.1f}%",
                "Schwaechster": f"{vals.idxmin()} {vals.min():+.1f}%",
            })
        gdf = (pd.DataFrame(rows)
               .sort_values("vs SPY %", ascending=False)
               .reset_index(drop=True))

        num_cols = ["Generaele %", "vs SPY %", "Fussvolk (EW-ETF) %",
                    "Spread G-EW %"]
        st.dataframe(
            gdf.style
            .map(col_pct, subset=num_cols)
            .format({c: "{:+.2f} %" for c in num_cols}),
            use_container_width=True, hide_index=True,
            height=42 + 35 * len(gdf),
        )
        st.caption(
            f"SPY {tfg}: {spy:+.2f} % · Baskets equal-weight "
            f"({agg_mode}) · Fussvolk = Invesco Equal-Weight-Sektor-ETF · "
            f"Spread > 0: Generaele fuehren, Spread < 0: Breite fuehrt · "
            f"Stand: {closes_g.index[-1]:%Y-%m-%d}"
        )

        # Mitglieder-Detail: Sektor waehlen
        sel_g = st.selectbox("Basket-Detail", ["–"] + gdf["Sektor"].tolist(),
                             label_visibility="collapsed")
        if sel_g != "–":
            grp = gens[gens["Sektor"] == sel_g]
            mem = pd.DataFrame({
                "Ticker": grp["Ticker"],
                f"{tfg} %": chg_g.reindex(grp["Ticker"]).values,
            }).dropna()
            mem["vs SPY %"] = mem[f"{tfg} %"] - spy
            mem = mem.sort_values(f"{tfg} %", ascending=False)
            ticker_table(
                mem.style
                .map(col_pct, subset=[f"{tfg} %", "vs SPY %"])
                .format({f"{tfg} %": "{:+.2f} %", "vs SPY %": "{:+.2f} %"}),
                mem, key=f"gen_mem_{sel_g}",
                use_container_width=True, hide_index=True,
            )
        st.caption("Baskets editierbar im Tab 'Universum' (generals.csv): "
                   "Ticker, Sektor, EW_ETF.")

# ----- Tab 5: Breadth -----
def breadth_card(left_lbl: str, right_lbl: str, up: int, down: int,
                 mid_lbl: str = "") -> str:
    """Kompakte Karte im Stil der TradingView-Leiste: gruen links, rot rechts,
    geteilter Balken. Gibt HTML zurueck."""
    total = max(up + down, 1)
    lp, rp = up / total * 100, down / total * 100
    mid = (f"<span style='color:#9fb0e8;font-size:12px'>{mid_lbl}</span>"
           if mid_lbl else "")
    html = f"""
    <div style="background:#10182f;border:1px solid #243063;border-radius:8px;
                padding:10px 12px;flex:1;min-width:230px">
      <div style="display:flex;justify-content:space-between;align-items:baseline">
        <span style="color:{MINT};font-weight:800;font-size:13px">{left_lbl}</span>
        {mid}
        <span style="color:#e05a5a;font-weight:800;font-size:13px">{right_lbl}</span>
      </div>
      <div style="display:flex;justify-content:space-between;margin:3px 0 6px">
        <span style="color:{MINT};font-size:13px;font-weight:700">
          {lp:.1f} % ({up})</span>
        <span style="color:#e05a5a;font-size:13px;font-weight:700">
          ({down}) {rp:.1f} %</span>
      </div>
      <div style="display:flex;height:7px;border-radius:4px;overflow:hidden;
                  background:#243063">
        <div style="background:{MINT};width:{lp:.1f}%"></div>
        <div style="width:2px"></div>
        <div style="background:#e05a5a;width:{rp:.1f}%"></div>
      </div>
    </div>"""
    # Einzeilig ausgeben: eingerueckte Zeilen wuerden Markdown-Codebloecke ausloesen
    return " ".join(line.strip() for line in html.splitlines())


def breadth_derived(df: pd.DataFrame, freq: str) -> pd.DataFrame:
    """A/D-Linie, NH-NL, McClellan und Stockbee-Ratios aus der Rohreihe."""
    d = df.sort_values("date").set_index("date").copy()
    d["ad_net"] = d["adv"] - d["dec"]
    d["ad_line"] = d["ad_net"].cumsum()
    d["nh_nl"] = d["nh"] - d["nl"]
    tot = (d["adv"] + d["dec"]).where(lambda s: s > 0)
    rana = (d["adv"] - d["dec"]) / tot * 1000       # ratio-adjusted
    d["mcclellan"] = (rana.ewm(span=19, adjust=False).mean()
                      - rana.ewm(span=39, adjust=False).mean())
    if freq == "daily":
        for n in (5, 10):
            dn = d["dn4"].rolling(n).sum()
            d[f"ratio{n}"] = d["up4"].rolling(n).sum() / dn.where(dn > 0)
    else:
        d["ratio5"] = d["up4"] / d["dn4"].where(d["dn4"] > 0)
        d["ratio10"] = np.nan
    return d


def render_breadth_chart(d: pd.DataFrame, panels: list, bench: pd.Series | None,
                         bench_sym: str, scan_n: pd.Series | None,
                         freq: str) -> None:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    red, blue, yellow, pink = "#e05a5a", "#7aa2ff", "#ffd166", "#ff5fa2"
    titles = {
        "Benchmark": f"{bench_sym} (Schlusskurs)",
        "% ueber Moving Averages": "% ueber SMA20 (gelb) · SMA50 (mint) · "
                                   "SMA200 (blau) · T2108/SMA40 (pink)",
        "Stages": "Stage 2 Aufwaertstrend (blau) vs. Stage 4 Abwaertstrend "
                  "(pink) in %",
        "Neue Hochs - Tiefs": "Neue 52W-Hochs minus -Tiefs",
        "A/D-Linie": "Advance/Decline-Linie (kumuliert)",
        "McClellan-Oszillator": "McClellan-Oszillator (ratio-adjusted)",
        "Up 4% / Down 4%": "Up 4 % (mint) / Down 4 % (rot) mit Volumen",
        "Stockbee-Ratio 5T / 10T": ("Up4/Down4-Ratio 5 Tage (mint) · "
                                    "10 Tage (gelb)" if freq == "daily"
                                    else "Up4/Down4-Ratio je Woche"),
        "+-25 % im Quartal": "+25 % (mint) / -25 % (rot) in 65 Tagen",
        "Scanner-Treffer": "Titel, die den Scanner bestanden haetten",
    }
    fig = make_subplots(rows=len(panels), cols=1, shared_xaxes=True,
                        vertical_spacing=0.045,
                        subplot_titles=[titles[p] for p in panels])
    x = d.index
    sign_colors = lambda s: [MINT if v >= 0 else red for v in s.fillna(0)]

    for row, p in enumerate(panels, start=1):
        add = lambda tr: fig.add_trace(tr, row=row, col=1)
        if p == "Benchmark" and bench is not None:
            add(go.Scatter(x=x, y=bench.reindex(x), name=bench_sym,
                           line=dict(color="#ffffff", width=1.6)))
        elif p == "% ueber Moving Averages":
            for col, nm, c in [("p_ab20", "SMA20", yellow), ("p_ab50", "SMA50", MINT),
                               ("p_ab200", "SMA200", blue), ("p_ab40", "T2108", pink)]:
                add(go.Scatter(x=x, y=d[col], name=nm,
                               line=dict(color=c, width=1.5)))
            for lvl in (20, 80):
                fig.add_hline(y=lvl, line=dict(color="#4a5a8a", dash="dot",
                                               width=1), row=row, col=1)
        elif p == "Stages":
            add(go.Scatter(x=x, y=d["p_s2"], name="Stage 2",
                           line=dict(color=blue, width=1.8)))
            add(go.Scatter(x=x, y=d["p_s4"], name="Stage 4",
                           line=dict(color=pink, width=1.8)))
        elif p == "Neue Hochs - Tiefs":
            add(go.Bar(x=x, y=d["nh_nl"], name="NH-NL",
                       marker_color=sign_colors(d["nh_nl"])))
        elif p == "A/D-Linie":
            add(go.Scatter(x=x, y=d["ad_line"], name="A/D",
                           line=dict(color=MINT, width=1.6)))
        elif p == "McClellan-Oszillator":
            add(go.Bar(x=x, y=d["mcclellan"], name="McClellan",
                       marker_color=sign_colors(d["mcclellan"])))
        elif p == "Up 4% / Down 4%":
            add(go.Bar(x=x, y=d["up4"], name="Up 4%", marker_color=MINT))
            add(go.Bar(x=x, y=-d["dn4"], name="Down 4%", marker_color=red))
        elif p == "Stockbee-Ratio 5T / 10T":
            add(go.Scatter(x=x, y=d["ratio5"], name="Ratio 5T",
                           line=dict(color=MINT, width=1.5)))
            if d["ratio10"].notna().any():
                add(go.Scatter(x=x, y=d["ratio10"], name="Ratio 10T",
                               line=dict(color=yellow, width=1.5)))
            fig.add_hline(y=1, line=dict(color="#4a5a8a", dash="dot", width=1),
                          row=row, col=1)
        elif p == "+-25 % im Quartal":
            add(go.Bar(x=x, y=d["up25q"], name="+25 %", marker_color=MINT))
            add(go.Bar(x=x, y=-d["dn25q"], name="-25 %", marker_color=red))
        elif p == "Scanner-Treffer" and scan_n is not None:
            add(go.Bar(x=x, y=scan_n.reindex(x), name="Treffer",
                       marker_color=blue))

    fig.update_layout(
        height=210 * len(panels) + 40, margin=dict(t=30, l=0, r=0, b=0),
        paper_bgcolor=NAVY_BG, plot_bgcolor=NAVY_BG, font=dict(color="#fff"),
        showlegend=False, barmode="relative", bargap=0.15, hovermode="x unified",
    )
    fig.update_annotations(font=dict(size=12, color="#cfd6f0"), x=0,
                           xanchor="left")
    fig.update_xaxes(gridcolor="#243063",
                     rangebreaks=[dict(bounds=["sat", "mon"])]
                     if freq == "daily" else None)
    fig.update_yaxes(gridcolor="#243063", zerolinecolor="#4a5a8a")
    st.plotly_chart(fig, use_container_width=True, key="breadth_hist")


if view == "Breadth":
    meta_b = load_data_meta()
    raw_b = pd.DataFrame()
    if meta_b:
        bc1, bc2, bc3 = st.columns([2, 1.2, 2.2])
        with bc1:
            br_uni = st.selectbox("Universum", list(BREADTH_UNIVERSES),
                                  format_func=BREADTH_UNIVERSES.get,
                                  key="br_uni", label_visibility="collapsed")
        with bc2:
            br_freq_lbl = st.radio("Ansicht", ["Tag", "Woche"], horizontal=True,
                                   key="br_freq", label_visibility="collapsed")
        with bc3:
            br_rng = st.radio("Zeitraum", list(BREADTH_RANGES), index=2,
                              horizontal=True, key="br_rng",
                              label_visibility="collapsed")
        br_freq = "daily" if br_freq_lbl == "Tag" else "weekly"
        raw_b = load_breadth(br_freq)

    if raw_b.empty:
        st.info("Noch keine Breadth-Historie im Repo. Auf GitHub unter "
                "**Actions -> Daily Breadth -> Run workflow** einmal mit "
                "`backfill_years = 2` starten; danach laeuft die Erfassung "
                "jeden Handelstag automatisch.")
    else:
        d_all = breadth_derived(raw_b[raw_b["universe"] == br_uni], br_freq)
        n_rows = BREADTH_RANGES[br_rng]
        if n_rows and br_freq == "weekly":
            n_rows = max(n_rows // 5, 4)
        d_b = d_all.iloc[-n_rows:] if n_rows else d_all

        # --- Breadth-Score (Folie "Market Metrics - Summary") ---
        if "p_ab_e10" in raw_b.columns:
            last_rows = (raw_b.sort_values("date").groupby("universe").last())
            cards = "".join(
                score_card(BREADTH_UNIVERSES[u], trend_score(last_rows.loc[u]))
                for u in SCORE_UNIVERSES if u in last_rows.index)
            sc_sel = trend_score(last_rows.loc[br_uni]) if br_uni in last_rows.index else np.nan
            lbl_sel, col_sel_s, mult = score_label(sc_sel)
            preset = st.session_state.get("risk_preset", 1.0)
            size_txt = ("–" if pd.isna(mult) else f"{preset * mult:.2f} %")
            cards += (
                f"<div style='background:#10182f;border:1px solid {col_sel_s};"
                f"border-radius:8px;padding:10px 12px;flex:1.2;min-width:190px'>"
                f"<div style='color:#9fb0e8;font-size:11px'>Vorschlag Risiko je "
                f"Trade · {BREADTH_UNIVERSES[br_uni]}</div>"
                f"<div style='color:{col_sel_s};font-size:26px;font-weight:900'>"
                f"{size_txt}</div><div style='color:#9fb0e8;font-size:11px'>"
                f"{'' if pd.isna(mult) else f'{mult:.2f} x {preset:.2f} % Vorgabe'}"
                f" · Score {'' if pd.isna(sc_sel) else f'{sc_sel:.0f}'} {lbl_sel}"
                f"</div></div>")
            st.markdown(f"<div style='display:flex;gap:10px;flex-wrap:wrap;"
                        f"margin-bottom:10px'>{cards}</div>",
                        unsafe_allow_html=True)
            pc1, pc2 = st.columns([1, 4])
            with pc1:
                st.number_input("Risiko-Vorgabe je Trade (%)", min_value=0.1,
                                max_value=5.0, value=1.0, step=0.25,
                                key="risk_preset")
            with pc2:
                st.caption(
                    "Trend-Struktur-Score = Mittel aus % ueber EMA10, EMA20, "
                    "SMA50, SMA200, EMA10 >= EMA20, SMA50 >= SMA200, Monat "
                    "positiv und obere Haelfte der 20-Tage-Spanne. Risk-on ab "
                    "60 (volle Vorgabe), neutral 40-60 (halbe), Risk-off unter "
                    "40 (ein Viertel). Eigene Konstruktion nach dem Aufbau der "
                    "Folie – die Original-Formel ist nicht veroeffentlicht.")

        # --- Karten: letzter Tag / letzte Woche ---
        last_b = d_all.iloc[-1]
        n_b = int(last_b["n"])

        def split(p):
            up = int(round((p if pd.notna(p) else 0) / 100 * n_b))
            return up, max(n_b - up, 0)

        row1 = (
            breadth_card("Advancing", "Declining", int(last_b["adv"]),
                         int(last_b["dec"]))
            + breadth_card("New High", "New Low", int(last_b["nh"]),
                           int(last_b["nl"]))
            + breadth_card("Above", "Below", *split(last_b["p_ab50"]), "SMA50")
            + breadth_card("Above", "Below", *split(last_b["p_ab200"]), "SMA200")
        )
        row2 = (
            breadth_card("Up on Volume", "Down on Volume",
                         int(last_b["up_vol"]), int(last_b["dn_vol"]))
            + breadth_card("Up 4%", "Down 4%", int(last_b["up4"]),
                           int(last_b["dn4"]))
            + breadth_card("+25% Quartal", "-25% Quartal",
                           int(last_b["up25q"]), int(last_b["dn25q"]))
            + breadth_card("EMA10>20>SMA50", "nicht", *split(last_b["p_stack"]))
        )
        st.markdown(f"<div style='display:flex;gap:10px;flex-wrap:wrap'>{row1}"
                    f"</div><div style='display:flex;gap:10px;flex-wrap:wrap;"
                    f"margin-top:10px'>{row2}</div>", unsafe_allow_html=True)
        per = "Woche bis" if br_freq == "weekly" else "Stand"
        st.caption(
            f"{BREADTH_UNIVERSES[br_uni]} · {n_b} Titel · {per} "
            f"{d_all.index[-1]:%d.%m.%Y} · Stage 2: {last_b['p_s2']:.0f} % · "
            f"Stage 4: {last_b['p_s4']:.0f} % · T2108: {last_b['p_ab40']:.0f} % · "
            f"McClellan: {last_b['mcclellan']:+.0f}"
            + (" · Woche: Hochs/Tiefs, Up4/Down4 und Volumen = Wochensumme"
               if br_freq == "weekly" else ""))

        # --- Market Metrics (Folie 8) fuer das gewaehlte Universum ---
        if "p_ab_e10" in d_all.columns and pd.notna(last_b.get("p_ab_e10")):
            with st.expander("Market Metrics · Above / Below je Kennzahl",
                             expanded=False):
                mm = market_metrics_table(last_b)

                def col_share(v):
                    if pd.isna(v):
                        return ""
                    return ("color: #3fe0a0; font-weight: 700" if v >= 50
                            else "color: #e05a5a; font-weight: 700")

                st.dataframe(
                    mm.style.map(col_share, subset=["Anteil %"])
                    .format({"Anteil %": fmt_num("{:.1f}")}),
                    use_container_width=True, hide_index=True,
                    height=42 + 35 * len(mm))
                st.caption("Above/Below bei Prozent-Kennzahlen aus dem Anteil "
                           "und der Titelzahl zurueckgerechnet. Day Chg, 4 %, "
                           "20-Tage- und 52-Wochen-Hochs sind echte Zaehler.")

        # --- Verlauf ---
        default_panels = ["Benchmark", "% ueber Moving Averages",
                          "Neue Hochs - Tiefs", "Up 4% / Down 4%",
                          "McClellan-Oszillator"]
        if br_uni == "scan":
            default_panels = ["Benchmark", "Scanner-Treffer",
                              "% ueber Moving Averages", "Up 4% / Down 4%"]
        panels = st.multiselect("Charts", BREADTH_PANELS, default=default_panels,
                                key=f"br_panels_{br_uni}")
        bench_df = load_benchmarks()
        bsym = BENCH_FOR[br_uni]
        bench_s = (bench_df.set_index("date")[bsym]
                   if not bench_df.empty and bsym in bench_df else None)
        scan_rows = raw_b[raw_b["universe"] == "scan"].set_index("date")["n"]
        if panels:
            render_breadth_chart(d_b, [p for p in BREADTH_PANELS if p in panels],
                                 bench_s, bsym, scan_rows, br_freq)

        # --- Market Monitor (Stockbee-Stil) ---
        st.markdown("#### Market Monitor")
        mon = d_all.iloc[::-1].head(30 if br_freq == "daily" else 26)
        mon_tbl = pd.DataFrame({
            "Datum": mon.index.strftime("%d.%m.%y"),
            "Up 4%": mon["up4"], "Down 4%": mon["dn4"],
            "Ratio 5T": mon["ratio5"], "Ratio 10T": mon["ratio10"],
            "+25% Q": mon["up25q"], "-25% Q": mon["dn25q"],
            "+13% 34T": mon["up13_34"], "-13% 34T": mon["dn13_34"],
            "NH": mon["nh"], "NL": mon["nl"],
            "% >SMA20": mon["p_ab20"], "T2108": mon["p_ab40"],
            "% >SMA50": mon["p_ab50"], "% >SMA200": mon["p_ab200"],
            "% Stage 2": mon["p_s2"],
            bsym: (bench_s.reindex(mon.index).values
                   if bench_s is not None else np.nan),
        })

        def col_ratio(v):
            if pd.isna(v):
                return ""
            if v >= 2:
                return "background-color: rgba(63,224,160,0.7); color: #fff"
            if v <= 0.5:
                return "background-color: rgba(224,90,90,0.7); color: #fff"
            return ""

        def col_level(v):
            if pd.isna(v):
                return ""
            if v >= 60:
                return f"background-color: rgba(63,224,160,{min((v-50)/60, .8):.2f}); color: #fff"
            if v <= 40:
                return f"background-color: rgba(224,90,90,{min((50-v)/60, .8):.2f}); color: #fff"
            return ""

        def hl_pairs(row):
            styles = [""] * len(row)
            for a, b in (("Up 4%", "Down 4%"), ("+25% Q", "-25% Q"),
                         ("+13% 34T", "-13% 34T"), ("NH", "NL")):
                ia, ib = row.index.get_loc(a), row.index.get_loc(b)
                if row[a] > row[b] * 1.5:
                    styles[ia] = "color: #3fe0a0; font-weight: 700"
                elif row[b] > row[a] * 1.5:
                    styles[ib] = "color: #e05a5a; font-weight: 700"
            return styles

        pct_mon = ["% >SMA20", "T2108", "% >SMA50", "% >SMA200", "% Stage 2"]
        st.dataframe(
            mon_tbl.style
            .apply(hl_pairs, axis=1)
            .map(col_ratio, subset=["Ratio 5T", "Ratio 10T"])
            .map(col_level, subset=pct_mon)
            .format({k: fmt_num(v) for k, v in
                     {"Ratio 5T": "{:.2f}", "Ratio 10T": "{:.2f}",
                      bsym: "{:,.2f}",
                      **{c: "{:.1f}" for c in pct_mon}}.items()}),
            use_container_width=True, hide_index=True,
            height=42 + 35 * len(mon_tbl),
        )
        st.caption(
            f"Letzter Datenlauf: {meta_b.get('last_run_utc', '?')} UTC · "
            f"{meta_b.get('tickers_loaded', '?')}/{meta_b.get('tickers_requested', '?')} "
            f"Titel geladen · Russell 2000: {meta_b.get('r2000_source', '?')} · "
            "Historie mit heutiger Index-Zusammensetzung (Survivorship-Bias) · "
            "Up/Down 4 % = Stockbee (Volumen > Vortag, >= 100k) · "
            "NH/NL = 252-Tage-Extreme.")

# ----- Tab: Scanner (eigene Universumsliste) -----
def load_scanner_config() -> dict:
    import json as _json
    if not os.path.exists(SCANNER_CONFIG):
        return {}
    with open(SCANNER_CONFIG, encoding="utf-8-sig") as f:
        return {k: v for k, v in _json.load(f).items() if not k.startswith("_")}


# ----- Correction Risk v1.1 (Schattenmodus, nur S&P 500) -----
# Regeln eingefroren, Doku in docs/correction_risk/. Keine Ampel, keine Alerts.
if view == "Correction Risk":
    from tab_correction_risk import render_correction_risk_tab
    render_correction_risk_tab()

# ----- Leader-Baum: Sektor > Theme > Industrie > Aktien (nur data/, kein Abruf) -----
if view == "Leader-Baum":
    from tab_leader_tree import render_leader_tree_tab
    render_leader_tree_tab(load_scan_snapshot(), load_data_meta(),
                           render_detail_chart)

# ----- ATR-Matrix nach Steve Jacobs (Abstand zum SMA50 in ATR, nur data/) -----
if view == "ATR-Matrix":
    from atr_matrix import render_atr_matrix
    render_atr_matrix(load_scan_snapshot())

if view == "Scanner":
    snap = load_scan_snapshot()
    if snap.empty:
        st.info("Noch kein Scanner-Snapshot – er entsteht beim taeglichen "
                "GitHub-Actions-Lauf (data/scan/snapshot.csv).")
    else:
        cfg_s = load_scanner_config()

        def fnum(col, label, key, default, step=1.0, scale=1.0):
            val = None if default is None else float(default) / scale
            return col.number_input(label, value=val, step=step, key=key,
                                    placeholder="aus")

        with st.expander("Filter", expanded=True):
            f1 = st.columns(5)
            f_uni = f1[0].multiselect("Index", ["S&P 500", "Nasdaq", "Russell 2000"],
                                      placeholder="alle", key="sc_uni")
            f_sec = f1[1].multiselect("Sektor", sorted(snap["Sector"].dropna().unique()),
                                      placeholder="alle", key="sc_sec")
            trend_keys = list(TREND_OPTS)
            f_trend = f1[2].selectbox(
                "Trend", trend_keys, format_func=TREND_OPTS.get, key="sc_trend",
                index=trend_keys.index(cfg_s.get("trend"))
                if cfg_s.get("trend") in trend_keys else 0)
            f_rs = fnum(f1[3], "RS min (1-99)", "sc_rs", cfg_s.get("min_rs"))
            f_irs = fnum(f1[4], "Industrie-RS min (One Rule)", "sc_irs",
                         cfg_s.get("min_industry_rs"))

            f2 = st.columns(4)
            f_price = fnum(f2[0], "Kurs min $", "sc_price", cfg_s.get("min_price"))
            f_cap = fnum(f2[1], "Market Cap min (Mio $)", "sc_cap",
                         cfg_s.get("min_market_cap"), step=100.0, scale=1e6)
            f_avol = fnum(f2[2], "AVOL min (Tsd. Stueck)", "sc_avol",
                          cfg_s.get("min_avol"), step=100.0, scale=1e3)
            f_rvol = fnum(f2[3], "RVOL min", "sc_rvol", cfg_s.get("min_rvol"), step=0.1)

            f3 = st.columns(6)
            f_atr_lo = fnum(f3[0], "ATR% min", "sc_atr_lo", cfg_s.get("min_atr_pct"), 0.5)
            f_atr_hi = fnum(f3[1], "ATR% max", "sc_atr_hi", cfg_s.get("max_atr_pct"), 0.5)
            f_g50_lo = fnum(f3[2], "Gain vom MA50 % min", "sc_g_lo", cfg_s.get("min_gain50"))
            f_g50_hi = fnum(f3[3], "Gain vom MA50 % max", "sc_g_hi", cfg_s.get("max_gain50"))
            f_ax_lo = fnum(f3[4], "ATR%-Multiple MA50 min", "sc_ax_lo",
                           cfg_s.get("min_atrx50"), 0.5)
            f_ax_hi = fnum(f3[5], "ATR%-Multiple MA50 max", "sc_ax_hi",
                           cfg_s.get("max_atrx50"), 0.5)

            f4 = st.columns(3)
            f_c10 = f4[0].checkbox("Close > EMA10", key="sc_c10",
                                   value=bool(cfg_s.get("close_above_ema10")))
            f_c20 = f4[1].checkbox("Close > EMA20", key="sc_c20",
                                   value=bool(cfg_s.get("close_above_ema20")))
            f_stack = f4[2].checkbox("EMA10 + EMA20 ueber SMA50", key="sc_stack",
                                     value=bool(cfg_s.get("ema10_20_above_sma50")))

        res = snap.copy()
        m = pd.Series(True, index=res.index)

        def rng(col, lo, hi, scale=1.0):
            global m
            if lo is not None:
                m &= res[col] >= lo * scale
            if hi is not None:
                m &= res[col] <= hi * scale

        if f_uni:
            um = pd.Series(False, index=res.index)
            for lbl, col in (("S&P 500", "SP500"), ("Nasdaq", "NASDAQ"),
                             ("Russell 2000", "R2000")):
                if lbl in f_uni:
                    um |= res[col].astype(bool)
            m &= um
        if f_sec:
            m &= res["Sector"].isin(f_sec)
        rng("RS", f_rs, None)
        if "IndRS" in res.columns:
            rng("IndRS", f_irs, None)
        rng("Price", f_price, None)
        rng("MarketCap", f_cap, None, 1e6)
        rng("AVOL", f_avol, None, 1e3)
        rng("RVOL", f_rvol, None)
        rng("ATR%", f_atr_lo, f_atr_hi)
        rng("Gain50%", f_g50_lo, f_g50_hi)
        rng("ATRx50", f_ax_lo, f_ax_hi)
        if f_c10:
            m &= res["Price"] > res["EMA10"]
        if f_c20:
            m &= res["Price"] > res["EMA20"]
        if f_stack:
            m &= (res["EMA10"] > res["SMA50"]) & (res["EMA20"] > res["SMA50"])
        if f_trend == "stage2":
            m &= res["Stage"] == 2
        elif f_trend == "sma50_above_sma200":
            m &= res["SMA50"] > res["SMA200"]
        elif f_trend == "above_sma200":
            m &= res["Price"] > res["SMA200"]
        res = res[m].copy()

        # "Neu" = heute in der gespeicherten Scanner-Liste, gestern nicht
        hist_s = load_scan_history()
        new_set = set()
        if not hist_s.empty:
            days_s = sorted(hist_s["date"].unique())
            today_hits = set(hist_s.loc[hist_s["date"] == days_s[-1], "Ticker"])
            prev_hits = (set(hist_s.loc[hist_s["date"] == days_s[-2], "Ticker"])
                         if len(days_s) > 1 else set())
            new_set = today_hits - prev_hits
        res.insert(1, "Neu", res["Ticker"].map(lambda t: "★" if t in new_set else ""))

        res = res.sort_values(["RS", "Gain50%"], ascending=False).reset_index(drop=True)
        scan_view = pd.DataFrame({
            "Ticker": res["Ticker"], "Neu": res["Neu"], "Name": res["Name"],
            "Sektor": res["Sector"], "Branche": res["Industry"],
            "Cap Mrd $": res["MarketCap"] / 1e9, "Kurs": res["Price"],
            "1D %": res["Chg%"], "ATR%": res["ATR%"], "Gain MA50 %": res["Gain50%"],
            "ATRx MA50": res["ATRx50"], "AVOL Mio": res["AVOL"] / 1e6,
            "RVOL": res["RVOL"], "RS": res["RS"].astype("Int64"),
            "Ind-RS": (res["IndRS"].astype("Int64") if "IndRS" in res.columns
                       else pd.Series(pd.NA, index=res.index, dtype="Int64")),
            "Stage": res["Stage"].astype("Int64"), "1M %": res["Perf1M%"],
            "3M %": res["Perf3M%"], "vom Hoch %": res["FromHigh%"],
        })

        def col_atrx(v):
            if pd.isna(v):
                return ""
            if v > 4:
                return "background-color: rgba(224,90,90,0.65); color: #fff"
            if v < 0:
                return "color: #9fb0e8"
            return ""

        def col_rvol_s(v):
            if pd.isna(v):
                return ""
            return ("background-color: rgba(63,224,160,0.75); color: #fff"
                    if v >= 1.5 else "")

        st.markdown(f"**{len(scan_view)} Treffer** von {len(snap)} Titeln"
                    + (f" · ★ neu in der gespeicherten Liste: {len(new_set)}"
                       if new_set else ""))
        ticker_table(
            scan_view.style
            .map(col_pct, subset=["1D %", "1M %", "3M %"])
            .map(col_atrx, subset=["ATRx MA50"])
            .map(col_rvol_s, subset=["RVOL"])
            .format({k: fmt_num(v) for k, v in
                     {"Cap Mrd $": "{:,.2f}", "Kurs": "{:,.2f}",
                      "1D %": "{:+.2f}", "ATR%": "{:.2f}",
                      "Gain MA50 %": "{:+.1f}", "ATRx MA50": "{:+.2f}",
                      "AVOL Mio": "{:.2f}", "RVOL": "{:.2f}",
                      "1M %": "{:+.1f}", "3M %": "{:+.1f}",
                      "vom Hoch %": "{:+.1f}"}.items()}),
            scan_view, key="scan_table", name_col="Name",
            use_container_width=True, hide_index=True,
            height=min(42 + 35 * len(scan_view), 900))

        ex1, ex2 = st.columns(2)
        with ex1:
            st.download_button("Treffer als CSV", scan_view.to_csv(index=False),
                               file_name="scanner_treffer.csv", mime="text/csv")
            tv = ",".join(f"{e}:{t}" for e, t in zip(res["Exchange"], res["Ticker"])
                          if e in ("NASDAQ", "NYSE", "AMEX"))
            st.text_area("TradingView-Watchlist (kopieren & importieren)", tv,
                         height=90)
        with ex2:
            new_cfg = {
                "min_price": f_price, "min_market_cap": f_cap * 1e6 if f_cap else None,
                "min_industry_rs": f_irs,
                "min_avol": f_avol * 1e3 if f_avol else None, "min_rvol": f_rvol,
                "min_atr_pct": f_atr_lo, "max_atr_pct": f_atr_hi,
                "min_gain50": f_g50_lo, "max_gain50": f_g50_hi,
                "min_atrx50": f_ax_lo, "max_atrx50": f_ax_hi,
                "close_above_ema10": f_c10, "close_above_ema20": f_c20,
                "ema10_20_above_sma50": f_stack, "trend": f_trend,
            }
            if st.button("Filter als Scanner-Liste speichern", type="primary"):
                import json as _json
                with open(SCANNER_CONFIG, "w", encoding="utf-8") as f:
                    _json.dump({"_hinweis": "Scanner-Kriterien fuer die eigene "
                                "Universumsliste. null = Filter aus.", **new_cfg},
                               f, indent=2)
                st.success("scanner_config.json gespeichert – gilt ab dem "
                           "naechsten Datenlauf.")
            st.caption("Lokal wird die Datei direkt gespeichert. In der Cloud "
                       "ist das Dateisystem fluechtig: dort den Inhalt unten in "
                       "scanner_config.json im GitHub-Repo einfuegen. RS-Filter "
                       "und Index/Sektor wirken nur hier in der Ansicht.")
            import json as _json
            st.code(_json.dumps(new_cfg, indent=2), language="json")

        # --- Industrie-RS ("One Rule To Rule Them All") ---
        ind_rs = load_industry_rs()
        if not ind_rs.empty:
            with st.expander("Branchen-Staerke · fuehrende Gruppen (One Rule)",
                             expanded=False):
                render_industry_block(ind_rs, load_scan_snapshot(), key="scan",
                                      with_top=False)

        st.caption(
            f"Stand {load_data_meta().get('last_date', '?')} · ATR% = ATR14/Kurs · "
            "Gain MA50 = Abstand zum SMA50 · ATRx MA50 = Gain MA50 / ATR% "
            "(rot > 4 = ueberdehnt) · AVOL = Ø Volumen 50T · RVOL = Volumen / "
            "AVOL · RS = IBD-Stil gegen alle ~4.400 Titel · ★ = neu in der "
            "gespeicherten Scanner-Liste.")

# ----- Tab: Stock Map (Index-Konstituenten, Finviz-Stil) -----
INDEX_FILES = {
    "S&P 500 (All Stocks)": ("idx_sp500.csv", True),
    "Nasdaq 100": ("idx_nasdaq100.csv", True),
    "Dow Jones 30": ("idx_dow.csv", False),
    "Small Caps (S&P 600 als Russell-Proxy)": ("idx_smallcap.csv", True),
}

# Groessenklassen (Market Cap in US-Dollar), untere Grenze inklusive
CAP_BUCKETS = {
    "Small Cap (300 Mio - 2 Mrd)": (3e8, 2e9),
    "Mid Cap (2 - 10 Mrd)": (2e9, 1e10),
    "Large Cap (10 - 200 Mrd)": (1e10, 2e11),
    "Mega Cap (ab 200 Mrd)": (2e11, float("inf")),
}


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def load_market_caps() -> pd.Series:
    """Market Caps aus data/universe/master.csv (taeglicher Datenlauf).

    Kein Extra-Abruf bei Yahoo: die Liste entsteht ohnehin fuer den Scanner
    und deckt S&P 500, Nasdaq und Russell 2000 ab.
    """
    path = os.path.join(DATA_DIR, "universe", "master.csv")
    if not os.path.exists(path):
        return pd.Series(dtype=float)
    m = pd.read_csv(path, keep_default_na=False, na_values=[""],
                    dtype={"Ticker": str})
    m["Ticker"] = m["Ticker"].str.upper().str.strip()
    return pd.to_numeric(m.set_index("Ticker")["MarketCap"], errors="coerce")


@st.cache_data(ttl=600, show_spinner=False)
def fetch_index_ohlcv(tickers: tuple) -> tuple:
    """Closes + Volumen fuer eine Index-Konstituentenliste.

    Geht ueber fetch_bulk (2 Jahre), damit stage_analysis() fuer dieselben
    Ticker den Cache trifft statt ein zweites Mal zu laden.
    """
    d = fetch_bulk(tuple(tickers), HISTORY_PERIOD)
    closes = d.get("Close", pd.DataFrame())
    closes = closes.dropna(how="all") if not closes.empty else closes
    return closes, d.get("Volume")


if view == "Stock Map":
    col_sel, col_tf = st.columns([2, 3])
    with col_sel:
        idx_choice = st.selectbox("Index", list(INDEX_FILES.keys()),
                                  label_visibility="collapsed")
    with col_tf:
        tfi = st.radio("Zeitfenster", list(TIMEFRAMES.keys()), horizontal=True,
                       label_visibility="collapsed", key="tf_idx")
    fc1, fc2 = st.columns(2)
    with fc1:
        cap_sel = st.multiselect("Groessenklasse", list(CAP_BUCKETS),
                                 placeholder="Groessenklasse (leer = alle)",
                                 key="idx_caps", label_visibility="collapsed")
    with fc2:
        stage_sel = st.multiselect(
            "Stage", STAGE_ORDER, placeholder="Stage (leer = alle)",
            format_func=lambda s: f"{s} {STAGE_SHORT[s]}",
            key="idx_stages", label_visibility="collapsed")

    fname, use_industry = INDEX_FILES[idx_choice]
    fpath = os.path.join(BASE, fname)
    if not os.path.exists(fpath):
        st.error(f"{fname} fehlt im App-Ordner.")
    elif not st.session_state.get("idx_on"):
        st.button("Stock Map laden (S&P 500 / Small Caps: ~1-2 Min beim "
                  "ersten Mal, danach 10 min gecacht)", key="idx_btn",
                  on_click=lambda: st.session_state.update(idx_on=True))
    else:
        idx_uni = pd.read_csv(fpath)
        idx_uni["Ticker"] = idx_uni["Ticker"].astype(str).str.upper().str.strip()
        n_all = len(idx_uni)
        caps_all = load_market_caps()
        idx_uni["MarketCap"] = idx_uni["Ticker"].map(caps_all)
        n_nocap = int(idx_uni["MarketCap"].isna().sum())
        if cap_sel:
            # Vor dem Download filtern – spart bei S&P 500 / Small Caps Zeit
            keep = pd.Series(False, index=idx_uni.index)
            for b in cap_sel:
                lo, hi = CAP_BUCKETS[b]
                keep |= idx_uni["MarketCap"].between(lo, hi, inclusive="left")
            idx_uni = idx_uni[keep]
            if idx_uni.empty:
                st.warning("Kein Titel in dieser Groessenklasse.")
                st.stop()
        n_titles = len(idx_uni)
        tick_i = tuple(idx_uni["Ticker"])
        with st.spinner(f"Lade {n_titles} Titel..."):
            closes_i, vol_i = fetch_index_ohlcv(tick_i)
        with st.spinner("Bestimme Stages..."):
            stages_i = stage_analysis(tick_i)      # gleicher Cache wie oben

        chg_i = compute_changes(closes_i) if not closes_i.empty else pd.DataFrame()
        dfi = idx_uni.merge(chg_i, left_on="Ticker", right_index=True,
                            how="left")
        dfi = dfi.dropna(subset=[tfi]) if tfi in dfi.columns else dfi.iloc[0:0]
        if not stages_i.empty:
            dfi = dfi.merge(stages_i[["Stage"]], left_on="Ticker",
                            right_index=True, how="left")
            dfi["Stage"] = dfi["Stage"].fillna("–")
        else:
            dfi["Stage"] = "–"
        dfi_all = dfi.copy()                       # fuer das Stage-Dashboard
        if stage_sel:
            dfi = dfi[dfi["Stage"].isin(stage_sel)]
        if dfi.empty:
            st.error("Keine Kursdaten geladen." if dfi_all.empty
                     else "Kein Titel in den gewaehlten Stages.")
        else:
            # Kachelgroesse: Dollar-Volumen (20 Tage) statt Market Cap –
            # aus demselben Download berechenbar, kein Extra-Abruf pro Titel.
            if vol_i is not None:
                dv = (closes_i.iloc[-20:] * vol_i.iloc[-20:]).mean()
                dfi["Size"] = np.sqrt(dfi["Ticker"].map(dv).fillna(dv.median())
                                      .clip(lower=1))
            else:
                dfi["Size"] = 1.0

            limit_i = TIMEFRAMES[tfi][1]
            path = ([px.Constant("Alle"), "Sector", "Industry", "Ticker"]
                    if use_industry and "Industry" in dfi.columns
                    else [px.Constant("Alle"), "Sector", "Ticker"])
            dfi["ShortName"] = dfi["Name"].astype(str).str.slice(0, 28)

            figi = px.treemap(
                dfi, path=path, values="Size", color=tfi,
                color_continuous_scale=COLOR_SCALE,
                range_color=(-limit_i, limit_i),
                custom_data=["Last", "1D", "1W", "2W", "4W", "Ticker", "Name",
                             "Stage"],
            )
            idxp = list(TIMEFRAMES.keys()).index(tfi) + 1
            figi.update_traces(
                texttemplate="<b>%{label}</b><br>%{customdata["
                             + str(idxp) + "]:.2f} %",
                textposition="middle center",
                hovertemplate=(
                    "<b>%{customdata[5]}</b> · %{customdata[6]}<br>"
                    "Kurs: %{customdata[0]:,.2f}<br>"
                    "1D: %{customdata[1]:.2f} % · 1W: %{customdata[2]:.2f} %<br>"
                    "2W: %{customdata[3]:.2f} % · 4W: %{customdata[4]:.2f} %<br>"
                    "Stage: %{customdata[7]}"
                    "<extra></extra>"
                ),
                marker=dict(line=dict(width=0.7, color=NAVY_BG)),
            )
            figi.update_layout(
                margin=dict(t=10, l=0, r=0, b=0), height=760,
                paper_bgcolor=NAVY_BG,
                font=dict(family="Arial, sans-serif", color="#ffffff"),
                coloraxis_colorbar=dict(title="%",
                                        tickfont=dict(color="#ffffff")),
            )
            st.caption("Tipp: Kachel anklicken -> Detail-Chart. Sektor-Kopf "
                       "anklicken -> Zoom in den Sektor, 'Alle' oben fuehrt "
                       "zurueck.")
            evi = st.plotly_chart(figi, use_container_width=True, key="map_idx",
                                  on_select="rerun", selection_mode="points")
            try:
                ipts = evi["selection"]["points"]
            except (TypeError, KeyError):
                ipts = []
            if ipts:
                lab = ipts[0].get("label")
                hit = dfi[dfi["Ticker"] == lab]
                if not hit.empty:
                    render_detail_chart(lab, hit["Name"].iloc[0])
                    code_i = hit["Stage"].iloc[0]
                    st.caption(f"Stage {code_i} · {STAGE_LABELS.get(code_i, '')}")
            if (dfi_all["Stage"] != "–").any():
                render_stage_dashboard(dfi_all[["Ticker", "Stage", "1D"]], "idx",
                                       f"Stage-Analyse · {idx_choice}")
            st.caption(
                f"{idx_choice} · {len(dfi)} von {n_all} Titeln"
                + (f" · Filter: {', '.join(cap_sel)}" if cap_sel else "")
                + (f" · Stages: {', '.join(stage_sel)}" if stage_sel else "")
                + (f" · {n_nocap} ohne Market Cap (nicht filterbar)"
                   if n_nocap else "")
                + f" · Kachelgroesse = Dollar-Volumen (20T-Schnitt) · "
                f"Stand: {closes_i.index[-1]:%Y-%m-%d} · Quelle: Yahoo, "
                f"Market Cap aus data/universe/master.csv. "
                f"Konstituenten via Wikipedia-Listen (idx_*.csv, editierbar)."
            )

# ----- Tab: Theme Tracker (Gruppen aus themes.csv, Logik des Excel-Trackers) -----
THEMES_FILE = os.path.join(BASE, "themes.csv")
TT_PERF = {"1D": 1, "1W": 5, "2W": 10, "4W": 21,
           "3M": 63, "6M": 126, "12M": 252}
QUAD_ORDER = ["Leading", "Improving", "Weakening", "Lagging", "keine Daten"]
QUAD_COLOR = {"Leading": MINT, "Improving": "#7aa2ff", "Weakening": "#ffd166",
              "Lagging": "#ff5fa2", "keine Daten": "#8a93b8"}


@st.cache_data(ttl=600, show_spinner=False)
def load_themes() -> pd.DataFrame:
    """themes.csv: Theme, Role (member/benchmark), Ticker, Name, Benchmark."""
    if not os.path.exists(THEMES_FILE):
        return pd.DataFrame()
    df = pd.read_csv(THEMES_FILE, keep_default_na=False, na_values=[""],
                     dtype=str)
    df["Ticker"] = df["Ticker"].fillna("").str.upper().str.strip()
    df["Role"] = df["Role"].fillna("member").str.strip().str.lower()
    df["Name"] = df["Name"].fillna(df["Ticker"])
    df["Benchmark"] = df["Benchmark"].fillna("").str.upper().str.strip()
    return df[df["Ticker"] != ""].reset_index(drop=True)


@st.cache_data(ttl=600, show_spinner=False)
def fetch_theme_ohlcv(tickers: tuple) -> dict:
    """Ein Download fuer alle Theme-Ticker (2 Jahre fuer 12M-Performance).

    Unbereinigt wie im Excel-Tracker – die SMA- und 52-Wochen-Werte stimmen
    damit auf die Nachkommastelle mit der Tabelle ueberein.
    """
    return bulk_download(list(tickers), "2y", auto_adjust=False)


@st.cache_data(ttl=600, show_spinner=False)
def theme_metrics(tickers: tuple, atr_period: int = 14) -> pd.DataFrame:
    """Kennzahlen je Ticker, Stand letzter Handelstag.

    Formeln wie im Excel-Tracker (dort gegengerechnet): SMA20/50/200,
    ATR = Wilder ueber `atr_period` Tage, % vom 52-Wochen-Hoch gegen das
    hoechste High der letzten 252 Tage, ATR-Extension vom SMA50 in % und in
    ATR-Vielfachen. EMA10 = Standard-EMA (span 10); die Excel-Spalte weicht
    je nach Titel um bis zu 1,5 % ab (andere Datenquelle).
    """
    d = fetch_theme_ohlcv(tickers)
    C = d.get("Close")
    if C is None or C.empty:
        return pd.DataFrame()
    H = d.get("High", C)
    L = d.get("Low", C)
    V = d.get("Volume")
    out = {}
    for t in C.columns:
        c = C[t].dropna()
        if len(c) < 25:
            continue
        h, l = H[t].reindex(c.index), L[t].reindex(c.index)
        tr = pd.concat([h - l, (h - c.shift()).abs(),
                        (l - c.shift()).abs()], axis=1).max(axis=1)
        atr_s = tr.ewm(alpha=1 / atr_period, adjust=False).mean()
        atr, last = atr_s.iloc[-1], c.iloc[-1]
        ma = {"EMA10": c.ewm(span=10, adjust=False).mean().iloc[-1]}
        for n, key in ((20, "SMA20"), (50, "SMA50"), (200, "SMA200")):
            ma[key] = c.rolling(n).mean().iloc[-1] if len(c) >= n else np.nan
        sma50 = ma["SMA50"]

        r = {"Kurs": last, **ma, "ATR$": atr, "ATR%": atr / last * 100}
        for lbl, n in TT_PERF.items():
            r[lbl] = (last / c.iloc[-(n + 1)] - 1) * 100 if len(c) > n else np.nan
        hi52 = h.iloc[-252:].max()
        r["52W%"] = (last / hi52 - 1) * 100 if hi52 and hi52 > 0 else np.nan
        r["ATRext%"] = (last / sma50 - 1) * 100 if sma50 and sma50 > 0 else np.nan
        r["ATRextX"] = (last - sma50) / atr if atr and atr > 0 else np.nan
        r["ATRchg%"] = ((atr / atr_s.iloc[-21] - 1) * 100
                        if len(atr_s) > 21 and atr_s.iloc[-21] else np.nan)
        r["Entry1"] = sma50 + 3 * atr if pd.notna(sma50) else np.nan
        r["Entry2"] = sma50 + 4 * atr if pd.notna(sma50) else np.nan
        if V is not None and t in V.columns:
            r["DVol"] = (c * V[t].reindex(c.index)).iloc[-63:].mean() / 1e6
        else:
            r["DVol"] = np.nan
        r["Trend"] = int(sum(bool(last > ma[k]) for k in
                             ("EMA10", "SMA20", "SMA50", "SMA200")
                             if pd.notna(ma[k])))
        out[t] = r
    # astype(float): nach dem Transponieren waeren die Spalten object-dtype,
    # dann greift na_rep in der Tabellen-Formatierung nicht ("None" statt "–").
    df = pd.DataFrame(out).T.astype(float)
    df.index.name = "Ticker"
    return df


def atr_light(x: float, go_from: float, go_to: float, no_entry_to: float) -> str:
    """Entry-Ampel aus der ATR-Extension zum SMA50 (Excel-Parameterblock)."""
    if pd.isna(x):
        return "–"
    if x < 0:
        return "unter MA50"
    if x < go_from:
        return "Aufbau"
    if x <= go_to:
        return "GO"
    if x <= no_entry_to:
        return "kein Entry"
    return "extended"


def zone_52w(v: float, pivot: float, leader: float, damaged: float) -> str:
    if pd.isna(v):
        return "–"
    if v >= pivot:
        return "Pivot-Zone"
    if v >= leader:
        return "Leader"
    if v >= damaged:
        return "Mittelfeld"
    return "Angeschlagen"


def momentum_quadrant(met: pd.DataFrame, members: list,
                      bench: str) -> pd.DataFrame:
    """RRG-Quadranten gegen den Gruppen-Benchmark.

    Rel = Performance Titel minus Performance Benchmark (Prozentpunkte).
    Langfrist = Mittel aus Rel 6M und Rel 12M, sonst Rel 3M.
    Kurzfrist = Rel 4W. Leading = beides > 0, Weakening = nur Langfrist,
    Improving = nur Kurzfrist, Lagging = keines von beiden.
    """
    rows = [t for t in dict.fromkeys(members) if t in met.index]
    if bench not in met.index or not rows:
        return pd.DataFrame()
    b = met.loc[bench]
    rel = pd.DataFrame({f"Rel {w}": met.loc[rows, w] - b[w]
                        for w in ("4W", "3M", "6M", "12M")})
    rel["Langfrist"] = (rel[["Rel 6M", "Rel 12M"]].mean(axis=1)
                        .fillna(rel["Rel 3M"]))
    rel["Kurzfrist"] = rel["Rel 4W"]
    ok = rel["Langfrist"].notna() & rel["Kurzfrist"].notna()
    lf, kf = rel["Langfrist"] > 0, rel["Kurzfrist"] > 0
    rel["Quadrant"] = np.select(
        [~ok, lf & kf, lf & ~kf, ~lf & kf],
        ["keine Daten", "Leading", "Weakening", "Improving"],
        default="Lagging")
    rel["_o"] = rel["Quadrant"].map({q: i for i, q in enumerate(QUAD_ORDER)})
    rel = rel.sort_values(["_o", "Langfrist"], ascending=[True, False])
    rel.insert(0, "Rang", range(1, len(rel) + 1))
    return rel.drop(columns="_o")


def render_rrg(rel: pd.DataFrame, bench: str, group: str) -> None:
    """RRG-Streudiagramm: Langfrist (x) gegen Kurzfrist (y)."""
    import plotly.graph_objects as go

    d = rel[rel["Quadrant"] != "keine Daten"]
    if d.empty:
        return
    xr = max(abs(d["Langfrist"]).max(), 1.0) * 1.25
    yr = max(abs(d["Kurzfrist"]).max(), 1.0) * 1.25
    fig = go.Figure()
    for x0, x1, y0, y1, col in ((0, xr, 0, yr, MINT), (-xr, 0, 0, yr, "#7aa2ff"),
                                (0, xr, -yr, 0, "#ffd166"),
                                (-xr, 0, -yr, 0, "#ff5fa2")):
        fig.add_shape(type="rect", x0=x0, x1=x1, y0=y0, y1=y1, layer="below",
                      fillcolor=col, opacity=0.07, line_width=0)
    for q, ax, ay in (("Leading", xr, yr), ("Improving", -xr, yr),
                      ("Weakening", xr, -yr), ("Lagging", -xr, -yr)):
        fig.add_annotation(x=ax * 0.97, y=ay * 0.95, text=q, showarrow=False,
                           xanchor="right" if ax > 0 else "left",
                           font=dict(color=QUAD_COLOR[q], size=12))
    fig.add_trace(go.Scatter(
        x=d["Langfrist"], y=d["Kurzfrist"], mode="markers+text",
        text=d.index, textposition="top center",
        textfont=dict(color="#fff", size=11),
        marker=dict(size=13, color=[QUAD_COLOR[q] for q in d["Quadrant"]],
                    line=dict(color=NAVY_BG, width=1.5)),
        customdata=np.stack([d["Rel 4W"], d["Rel 3M"], d["Rel 6M"],
                             d["Rel 12M"]], axis=-1),
        hovertemplate=("<b>%{text}</b><br>Langfrist %{x:+.1f} Pp · "
                       "Kurzfrist %{y:+.1f} Pp<br>"
                       "Rel 4W %{customdata[0]:+.1f} · "
                       "Rel 3M %{customdata[1]:+.1f}<br>"
                       "Rel 6M %{customdata[2]:+.1f} · "
                       "Rel 12M %{customdata[3]:+.1f}<extra></extra>"),
        showlegend=False))
    fig.add_hline(y=0, line=dict(color="#4a5a8a", width=1))
    fig.add_vline(x=0, line=dict(color="#4a5a8a", width=1))
    fig.update_layout(
        title=dict(text=f"{group} · Momentum-Quadrant relativ zu {bench}",
                   font=dict(size=15, color="#fff")),
        height=470, margin=dict(t=45, l=0, r=0, b=0),
        paper_bgcolor=NAVY_BG, plot_bgcolor=NAVY_BG, font=dict(color="#fff"),
        xaxis=dict(title="Langfrist (Ø Rel 6M/12M, Prozentpunkte)",
                   gridcolor="#243063", range=[-xr, xr], zeroline=False),
        yaxis=dict(title="Kurzfrist (Rel 4W, Pp)", gridcolor="#243063",
                   range=[-yr, yr], zeroline=False))
    st.plotly_chart(fig, use_container_width=True, key="rrg_chart")


if view == "Theme Tracker":
    themes = load_themes()
    if themes.empty:
        st.warning("themes.csv fehlt oder ist leer – Gruppen im Tab "
                   "'Universum' pflegen.")
    else:
        groups = list(dict.fromkeys(themes["Theme"]))
        tcol1, tcol2 = st.columns([2, 3])
        with tcol1:
            grp = st.selectbox("Gruppe", groups, key="tt_group",
                               label_visibility="collapsed")
        sub = themes[themes["Theme"] == grp]
        bench = next((b for b in sub["Benchmark"] if b), "XLK")
        n_member = int((sub["Role"] == "member").sum())
        with tcol2:
            st.caption(f"Benchmark: {bench} · {n_member} Titel · "
                       "Quelle: Yahoo (~15 min)")

        with st.expander("Parameter (Vorgaben aus dem Excel-Tracker)"):
            p1 = st.columns(4)
            atr_n = int(p1[0].number_input("ATR-Periode (Tage)", value=14,
                                          min_value=5, max_value=50, step=1,
                                          key="tt_atr_n"))
            go_from = p1[1].number_input("Ampel GO ab (x ATR)", value=3.0,
                                         step=0.5, key="tt_go_from")
            go_to = p1[2].number_input("GO bis (x ATR)", value=4.99, step=0.5,
                                       key="tt_go_to")
            no_entry = p1[3].number_input("Kein Entry bis (x ATR)", value=7.0,
                                          step=0.5, key="tt_no_entry")
            p2 = st.columns(4)
            z_pivot = p2[0].number_input("52W Pivot-Zone ab (%)", value=-5.0,
                                         step=1.0, key="tt_pivot")
            z_leader = p2[1].number_input("52W Leader ab (%)", value=-15.0,
                                          step=1.0, key="tt_leader")
            z_dam = p2[2].number_input("52W Angeschlagen ab (%)", value=-25.0,
                                       step=1.0, key="tt_dam")
            dark_red = p2[3].number_input("Perf. dunkelrot ab (%)", value=-3.0,
                                          step=1.0, key="tt_darkred")

        with st.spinner(f"Lade {len(set(sub['Ticker']) | {bench})} Titel..."):
            met = theme_metrics(tuple(sorted(set(sub["Ticker"]) | {bench})),
                                atr_n)
        if met.empty:
            st.error("Keine Kursdaten geladen.")
        else:
            PCT_T = ["1D %", "1W %", "2W %", "4W %", "3M %", "6M %", "12M %"]
            MA_COLS = ["EMA10", "SMA20", "SMA50", "SMA200"]
            FMT_T = {k: fmt_num(v) for k, v in {
                "Kurs": "{:,.2f}", "$-Vol Ø3M Mio": "{:,.0f}",
                "EMA10": "{:,.2f}", "SMA20": "{:,.2f}", "SMA50": "{:,.2f}",
                "SMA200": "{:,.2f}", "vom 52W-Hoch %": "{:+.1f}",
                "ATR %": "{:.2f}", "ATR $": "{:,.2f}",
                "ATR-Veränd. %": "{:+.1f}", "Ext. MA50 %": "{:+.2f}",
                "Ext. MA50 x": "{:+.2f}", "Entry 3x": "{:,.2f}",
                "Entry 4x": "{:,.2f}", "Trend": "{:.0f}",
                **{c: "{:+.2f}" for c in PCT_T}}.items()}

            def build_theme_table(role: str) -> pd.DataFrame:
                part = sub[sub["Role"] == role].drop_duplicates("Ticker")
                idx = [t for t in part["Ticker"] if t in met.index]
                if not idx:
                    return pd.DataFrame()
                m = met.loc[idx]
                names = part.set_index("Ticker")["Name"].reindex(idx)
                return pd.DataFrame({
                    "Aktie": names.values, "Ticker": idx,
                    "Kurs": m["Kurs"], "1D %": m["1D"], "1W %": m["1W"],
                    "2W %": m["2W"], "4W %": m["4W"], "3M %": m["3M"],
                    "6M %": m["6M"], "12M %": m["12M"],
                    "$-Vol Ø3M Mio": m["DVol"], "Trend": m["Trend"],
                    "EMA10": m["EMA10"], "SMA20": m["SMA20"],
                    "SMA50": m["SMA50"], "SMA200": m["SMA200"],
                    "vom 52W-Hoch %": m["52W%"],
                    "52W-Zone": [zone_52w(v, z_pivot, z_leader, z_dam)
                                 for v in m["52W%"]],
                    "ATR %": m["ATR%"], "ATR $": m["ATR$"],
                    "ATR-Veränd. %": m["ATRchg%"],
                    "Ext. MA50 %": m["ATRext%"], "Ext. MA50 x": m["ATRextX"],
                    "Entry 3x": m["Entry1"], "Entry 4x": m["Entry2"],
                    "Ampel": [atr_light(x, go_from, go_to, no_entry)
                              for x in m["ATRextX"]],
                }).reset_index(drop=True)

            def col_perf(v):
                """Wie im Excel: ab Schwelle dunkelrot, sonst Verlauf rot/mint."""
                if pd.isna(v):
                    return ""
                if v <= dark_red:
                    return "background-color: rgba(150,30,30,0.9); color: #fff"
                if v > 0.05:
                    return (f"background-color: rgba(63,224,160,"
                            f"{min(abs(v) / 8, 0.85):.2f}); color: #fff")
                if v < -0.05:
                    return (f"background-color: rgba(224,90,90,"
                            f"{min(abs(v) / 8, 0.85):.2f}); color: #fff")
                return f"background-color: {NAVY_CARD}; color: #fff"

            def col_zone(v):
                return {
                    "Pivot-Zone": "background-color: rgba(63,224,160,0.8); color: #fff",
                    "Leader": "background-color: rgba(63,224,160,0.4); color: #fff",
                    "Mittelfeld": f"background-color: {NAVY_CARD}; color: #fff",
                    "Angeschlagen": "background-color: rgba(224,90,90,0.7); color: #fff",
                }.get(v, "")

            def col_ampel(v):
                return {
                    "GO": "background-color: rgba(63,224,160,0.85); color: #fff",
                    "Aufbau": f"background-color: {NAVY_CARD}; color: #fff",
                    "kein Entry": "background-color: rgba(255,209,102,0.8); color: #000",
                    "extended": "background-color: rgba(224,90,90,0.85); color: #fff",
                    "unter MA50": "color: #9fb0e8",
                }.get(v, "")

            def col_trend(v):
                if pd.isna(v):
                    return ""
                if v >= 3:
                    return (f"background-color: rgba(63,224,160,"
                            f"{0.85 if v == 4 else 0.45}); color: #fff")
                if v <= 1:
                    return (f"background-color: rgba(224,90,90,"
                            f"{0.85 if v == 0 else 0.45}); color: #fff")
                return f"background-color: {NAVY_CARD}; color: #fff"

            def style_theme(t: pd.DataFrame):
                def ma_vs_price(row):
                    out = []
                    for c in t.columns:
                        if c in MA_COLS and pd.notna(row[c]):
                            out.append("color: #3fe0a0"
                                       if row["Kurs"] > row[c]
                                       else "color: #e05a5a")
                        else:
                            out.append("")
                    return out

                return (t.style
                        .apply(ma_vs_price, axis=1)
                        .map(col_perf, subset=PCT_T)
                        .map(col_zone, subset=["52W-Zone"])
                        .map(col_ampel, subset=["Ampel"])
                        .map(col_trend, subset=["Trend"])
                        .map(col_pct, subset=["Ext. MA50 %"])
                        .format(FMT_T))

            tbl_t = build_theme_table("member")
            st.caption("Tipp: Zeile oder Ticker anklicken -> Detail-Chart darunter · "
                       "MA-Spalten mint = Kurs darueber, rot = darunter · "
                       "Trend = Anzahl der MAs unter dem Kurs (0-4).")
            ticker_table(style_theme(tbl_t), tbl_t, key="theme_table",
                         name_col="Aktie", use_container_width=True,
                         hide_index=True, height=42 + 35 * len(tbl_t))

            bench_tbl = build_theme_table("benchmark")
            if not bench_tbl.empty:
                st.markdown("#### Benchmarks")
                ticker_table(style_theme(bench_tbl), bench_tbl,
                             key="theme_bench", name_col="Aktie",
                             use_container_width=True, hide_index=True,
                             height=42 + 35 * len(bench_tbl))

            missing_t = sorted({t for t in sub.loc[sub["Role"] == "member",
                                                   "Ticker"]
                                if t not in met.index})
            if missing_t:
                st.caption(f"Ohne Daten: {', '.join(missing_t)}")

            # --- Momentum-Quadrant (RRG) ---
            st.markdown("#### Momentum-Quadrant")
            rel_t = momentum_quadrant(
                met, list(sub.loc[sub["Role"] == "member", "Ticker"]), bench)
            if rel_t.empty:
                st.info(f"Benchmark {bench} ohne Daten – Quadrant nicht "
                        "berechenbar.")
            else:
                render_rrg(rel_t, bench, grp)
                REL_C = ["Langfrist", "Kurzfrist", "Rel 4W", "Rel 3M",
                         "Rel 6M", "Rel 12M"]
                qt = rel_t.reset_index()[["Rang", "Ticker", "Quadrant"] + REL_C]

                def col_quad(v):
                    c = QUAD_COLOR.get(v)
                    return (f"background-color: {c}; color: #10182f; "
                            "font-weight: 700") if c else ""

                ticker_table(
                    qt.style
                    .map(col_quad, subset=["Quadrant"])
                    .map(col_pct, subset=REL_C)
                    .format({c: fmt_num("{:+.1f}") for c in REL_C}),
                    qt, key="theme_quad",
                    use_container_width=True, hide_index=True,
                    height=42 + 35 * len(qt))
                cnt = rel_t["Quadrant"].value_counts()
                st.caption(
                    "Verteilung: "
                    + " · ".join(f"{q} {int(cnt[q])}" for q in QUAD_ORDER
                                 if cnt.get(q, 0))
                    + f" · Rel = Titel minus {bench} in Prozentpunkten · "
                    "Langfrist = Ø Rel 6M/12M (sonst Rel 3M), "
                    "Kurzfrist = Rel 4W")

            st.caption(
                f"Stand: {pd.Timestamp.today():%d.%m.%Y} · ATR = Wilder "
                f"{atr_n} Tage · Ext. MA50 x = (Kurs - SMA50) / ATR · Ampel: "
                f"GO {go_from:g} bis {go_to:g} x ATR, kein Entry bis "
                f"{no_entry:g} x, darueber extended · Entry 3x/4x = SMA50 + 3 "
                f"bzw. 4 ATR · 52W-Hoch = hoechstes High der letzten 252 Tage · "
                f"$-Vol = Ø Kurs x Volumen der letzten 63 Tage · ATR-Veränd. = "
                f"ATR gegen den Wert vor 21 Tagen.")

# ----- Tab: Kalender (US-Makro, Quelle: Concretum) -----
CAL_BASE = "https://calendar.concretumgroup.com/api"


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def fetch_cal_catalog() -> list:
    import urllib.request, json as _json
    req = urllib.request.Request(CAL_BASE + "/events/catalog/",
                                 headers={"User-Agent": "Mozilla/5.0"})
    return _json.loads(urllib.request.urlopen(req, timeout=15).read())["events"]


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def fetch_cal_events(codes: tuple, days: int) -> pd.DataFrame:
    import urllib.request, json as _json, datetime as _dt
    start = _dt.date.today()
    end = start + _dt.timedelta(days=days)
    url = (f"{CAL_BASE}/events/preview/?events={','.join(codes)}"
           f"&start={start}&end={end}&layout=long"
           f"&include_assumed_time=true&ordering=event_date&page_size=200")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    rows = _json.loads(urllib.request.urlopen(req, timeout=15).read())["rows"]
    return pd.DataFrame(rows)


if view == "Kalender":
    try:
        catalog = fetch_cal_catalog()
    except Exception as e:
        catalog = []
        st.error(f"Kalender-Quelle nicht erreichbar ({e}).")
    if catalog:
        code2name = {e["event_code"]: e["event_name"] for e in catalog}
        default_codes = [c for c in ["fomc", "cpi", "nfp", "pce", "gdp",
                                     "ppi", "retail", "claims"]
                         if c in code2name]
        ccol1, ccol2 = st.columns([3, 1])
        with ccol1:
            sel = st.multiselect("Events", list(code2name.keys()),
                                 default=default_codes,
                                 format_func=lambda c: code2name[c],
                                 label_visibility="collapsed")
        with ccol2:
            horizon = st.selectbox("Zeitraum", [14, 30, 60, 90], index=2,
                                   format_func=lambda d: f"{d} Tage",
                                   label_visibility="collapsed")
        if sel:
            with st.spinner("Lade Kalender..."):
                ev = fetch_cal_events(tuple(sorted(sel)), int(horizon))
            if ev.empty:
                st.info("Keine Events im Zeitraum.")
            else:
                from zoneinfo import ZoneInfo
                ev["event_date"] = pd.to_datetime(ev["event_date"])
                today = pd.Timestamp.today().normalize()
                ev["In Tagen"] = (ev["event_date"] - today).dt.days

                def de_time(row):
                    t = row["assumed_time_et"]
                    if not t:
                        return "–"
                    et = pd.Timestamp(f"{row['event_date'].date()} {t}",
                                      tz="America/New_York")
                    return et.tz_convert("Europe/Berlin").strftime("%H:%M")

                ev["Zeit ET"] = ev["assumed_time_et"].replace("", "–")
                ev["Zeit DE"] = ev.apply(de_time, axis=1)
                ev["Datum"] = ev["event_date"].dt.strftime("%a %d.%m.%Y")
                ev["Zeit best."] = ev["time_verified"].map(
                    {True: "ja", False: "angenommen"})
                out = ev[["Datum", "In Tagen", "event_name", "Zeit ET",
                          "Zeit DE", "Zeit best."]].rename(
                    columns={"event_name": "Event"})

                def row_hl(row):
                    if row["In Tagen"] <= 1:
                        return ["background-color: rgba(63,224,160,0.25)"] \
                            * len(row)
                    if row["In Tagen"] <= 7:
                        return [f"background-color: {NAVY_CARD}"] * len(row)
                    return [""] * len(row)

                st.dataframe(out.style.apply(row_hl, axis=1),
                             use_container_width=True, hide_index=True,
                             height=42 + 35 * len(out))
                nxt = out.iloc[0]
                st.caption(
                    f"Naechstes Event: {nxt['Event']} am {nxt['Datum']} "
                    f"({nxt['Zeit DE']} Uhr DE) · Gruen = heute/morgen, "
                    f"dunkel = diese Woche · 'angenommen' = Uhrzeit noch "
                    f"nicht offiziell bestaetigt · Quelle: "
                    f"calendar.concretumgroup.com (Concretum Group)."
                )

# ----- Tab 7: Universum -----
if view == "Universum":
    st.caption("Aktien/ETF-Universum (tickers.csv) – Yahoo-Notation, Zeilen via + hinzufuegen.")
    edited = st.data_editor(load_csv(TICKER_FILE), num_rows="dynamic",
                            use_container_width=True, key="ed_stocks")
    if st.button("Aktien/ETF speichern", type="primary"):
        save_csv(edited, TICKER_FILE)
        st.cache_data.clear()
        st.success("Gespeichert.")
    st.divider()
    st.caption("Generaele-Baskets (generals.csv) – Spalten: Ticker, Sektor, "
               "EW_ETF (Equal-Weight-Vergleichs-ETF des Sektors).")
    edited_g = st.data_editor(pd.read_csv(GENERALS_FILE)
                              if os.path.exists(GENERALS_FILE)
                              else pd.DataFrame(columns=["Ticker", "Sektor",
                                                         "EW_ETF"]),
                              num_rows="dynamic", use_container_width=True,
                              key="ed_gen")
    if st.button("Generaele speichern"):
        edited_g.to_csv(GENERALS_FILE, index=False)
        st.cache_data.clear()
        st.success("Gespeichert.")
    st.divider()
    st.caption("Futures/Makro-Universum (futures.csv).")
    edited_f = st.data_editor(load_csv(FUTURES_FILE), num_rows="dynamic",
                              use_container_width=True, key="ed_fut")
    if st.button("Futures speichern"):
        save_csv(edited_f, FUTURES_FILE)
        st.cache_data.clear()
        st.success("Gespeichert.")
    st.divider()
    st.caption("Theme-Tracker-Gruppen (themes.csv) – Spalten: Theme, Role "
               "(member/benchmark), Ticker, Name, Benchmark (Ticker fuer den "
               "Momentum-Quadranten).")
    edited_t = st.data_editor(load_themes() if os.path.exists(THEMES_FILE)
                              else pd.DataFrame(columns=["Theme", "Role",
                                                         "Ticker", "Name",
                                                         "Benchmark"]),
                              num_rows="dynamic", use_container_width=True,
                              key="ed_themes")
    if st.button("Theme-Gruppen speichern"):
        edited_t.to_csv(THEMES_FILE, index=False)
        st.cache_data.clear()
        st.success("Gespeichert.")
