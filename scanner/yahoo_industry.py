"""Yahoo-Brancheneinteilung (Sektor / Industrie) je Ticker fuer den Leader-Baum.

Yahoo teilt so ein wie Steve Jacobs' "Leading Stocks in Leading Groups"
(z.B. ANET = Computer Hardware, CRWD = Software - Infrastructure). Die
Nasdaq-Einteilung im Master ist dafuer zu grob.

Ein Screener-Abruf je Industrie statt eines Abrufs je Ticker: rund 145
Abrufe, einmal je Woche. Ergebnis: data/universe/yahoo_industry.csv.

    python -m scanner.yahoo_industry          # nur wenn aelter als 7 Tage
    python -m scanner.yahoo_industry --force  # sofort
"""
import argparse
import os
import time

import pandas as pd

from . import DATA_DIR

PATH = os.path.join(DATA_DIR, "universe", "yahoo_industry.csv")
MASTER_FILE = os.path.join(DATA_DIR, "universe", "master.csv")
MIN_CAP = 5e8          # etwas unter der 1-Mrd-Grenze des Baums
MAX_AGE_DAYS = 7
PAGE = 250
COLS = ["Ticker", "Sector", "Industry", "Updated"]


def clean(name: str) -> str:
    """'Software—Infrastructure' -> 'Software - Infrastructure'."""
    return name.replace("—", " - ")


def read(path: str = PATH) -> pd.DataFrame:
    if not os.path.exists(path):
        return pd.DataFrame(columns=COLS)
    return pd.read_csv(path, keep_default_na=False)     # Ticker "NA" bleibt


def _fetch_industry(yf, industry: str) -> list:
    q = yf.EquityQuery("and", [
        yf.EquityQuery("eq", ["region", "us"]),
        yf.EquityQuery("eq", ["industry", industry]),
        yf.EquityQuery("gt", ["intradaymarketcap", MIN_CAP])])
    out, offset = [], 0
    while True:
        for attempt in range(3):
            try:
                r = yf.screen(q, size=PAGE, offset=offset,
                              sortField="intradaymarketcap", sortAsc=False)
                break
            except Exception as e:                      # meist Rate-Limit
                if attempt == 2:
                    raise
                print(f"[yahoo] {industry}: {e} – neuer Versuch")
                time.sleep(15 * (attempt + 1))
        quotes = r.get("quotes", [])
        out += [x["symbol"] for x in quotes]
        offset += PAGE
        if len(quotes) < PAGE or offset >= r.get("total", 0):
            return out


def refresh(path: str = PATH, pause: float = 0.7) -> pd.DataFrame:
    import yfinance as yf
    from yfinance.const import EQUITY_SCREENER_EQ_MAP

    today = pd.Timestamp.today().strftime("%Y-%m-%d")
    todo = [(s, i) for s, lst in sorted(EQUITY_SCREENER_EQ_MAP["industry"].items())
            for i in sorted(lst)]
    rows = []
    for runde in (1, 2):               # Runde 2: nur die Fehlschlaege nochmal
        errors = []
        for sector, industry in todo:
            try:
                rows += [(t, sector, clean(industry), today)
                         for t in _fetch_industry(yf, industry)]
            except Exception as e:
                errors.append((sector, industry))
                print(f"[yahoo] Runde {runde}, {industry}: {e}")
            time.sleep(pause)
        todo = errors
        if not todo:
            break
    new = pd.DataFrame(rows, columns=COLS)
    if new.empty:
        raise RuntimeError("Yahoo-Screener lieferte nichts")
    # Was diesmal fehlt (Abruf gescheitert, kurz unter MIN_CAP), behaelt die
    # alte Zuordnung
    df = (pd.concat([new, read(path)]).drop_duplicates("Ticker", keep="first")
          .sort_values("Ticker"))
    # nur Titel aus dem Master (sonst kommen tausende OTC-Titel mit)
    if os.path.exists(MASTER_FILE):
        known = pd.read_csv(MASTER_FILE, usecols=["Ticker"], keep_default_na=False)
        df = df[df["Ticker"].isin(known["Ticker"])]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    df.to_csv(path, index=False)
    print(f"[yahoo] {len(new)} Titel zugeordnet, {len(errors)} Industrien mit Fehler")
    return df


def load_or_refresh(force: bool = False, path: str = PATH) -> pd.DataFrame:
    old = read(path)
    if len(old) and not force:
        age = pd.Timestamp.today() - pd.to_datetime(old["Updated"]).max()
        if age.days < MAX_AGE_DAYS:
            return old
    return refresh(path)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    load_or_refresh(force=ap.parse_args().force)
