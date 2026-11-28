"""
fx.py
=====
Currency helpers so multi-currency backtests are accounted in one currency.

Yahoo quotes each listing in its local currency — and London (.L) listings in
pence (GBp), not pounds.  Mixing those raw prices in one cash ledger treats
2,500 pence as €2,500, so a US+EU backtest's cash, sizing and P&L were in
meaningless mixed units.  `convert_data_map()` turns every OHLC series into a
single base currency using daily Yahoo FX closes (forward-filled across
holidays).  Volume is left in shares.

`base_currency_for()` keeps single-currency runs (e.g. an IN-only or US-only
backtest) untouched, so previously validated results such as RUN17 are not
affected; only genuinely mixed universes are converted (to EUR, the account
currency).
"""

from __future__ import annotations

from typing import Dict, Iterable, Optional

import pandas as pd

ACCOUNT_CURRENCY = "EUR"

_EUR_SUFFIXES = {"DE", "PA", "AS", "MI", "MC", "HE", "BR", "LS", "VI", "IR", "F"}
_SUFFIX_CCY = {
    "L": "GBp", "SW": "CHF", "CO": "DKK", "ST": "SEK", "OL": "NOK",
    "NS": "INR", "BO": "INR",
}
# Yahoo pair "EURxxx=X" = units of xxx per 1 EUR
_EUR_PAIR = {
    "USD": "EURUSD=X", "GBP": "EURGBP=X", "CHF": "EURCHF=X", "DKK": "EURDKK=X",
    "SEK": "EURSEK=X", "NOK": "EURNOK=X", "INR": "EURINR=X",
}


def ticker_currency(ticker: str) -> str:
    """Quote currency of a Yahoo ticker ('GBp' = pence for .L listings)."""
    if "." in ticker and not ticker.endswith("=X"):
        suf = ticker.rsplit(".", 1)[-1].upper()
        if suf in _EUR_SUFFIXES:
            return "EUR"
        if suf in _SUFFIX_CCY:
            return _SUFFIX_CCY[suf]
    return "USD"


def _major(ccy: str) -> str:
    return "GBP" if ccy == "GBp" else ccy


def base_currency_for(tickers: Iterable[str]) -> Optional[str]:
    """None if all tickers share one quote currency (no conversion needed),
    else the account currency."""
    ccys = {ticker_currency(t) for t in tickers}
    return None if len(ccys) <= 1 else ACCOUNT_CURRENCY


def fetch_fx(currencies: Iterable[str], years: int = 4) -> Dict[str, pd.Series]:
    """Daily close of EURxxx for each needed currency (via the parquet cache)."""
    from data import fetch_history
    out: Dict[str, pd.Series] = {}
    for ccy in {_major(c) for c in currencies} - {"EUR"}:
        df = fetch_history(_EUR_PAIR[ccy], years=years)
        s = df["Close"].astype(float)
        s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
        out[ccy] = s[~s.index.duplicated(keep="last")].sort_index()
    return out


def rate_to_base(ccy: str, base: str, fx: Dict[str, pd.Series],
                 index: pd.DatetimeIndex) -> pd.Series:
    """Series r so that price_base = price_local * r on each date of `index`."""
    def eur_per_unit(c: str) -> pd.Series:
        if c == "EUR":
            return pd.Series(1.0, index=index)
        s = fx[c].reindex(fx[c].index.union(index)).ffill().bfill().reindex(index)
        return 1.0 / s

    r = eur_per_unit(_major(ccy)) / eur_per_unit(_major(base))
    if ccy == "GBp":
        r = r / 100.0
    if base == "GBp":
        r = r * 100.0
    return r


def convert_df(df: pd.DataFrame, ccy: str, base: str,
               fx: Dict[str, pd.Series]) -> pd.DataFrame:
    if ccy == base:
        return df
    out = df.copy()
    idx = pd.to_datetime(out.index).tz_localize(None).normalize()
    r = rate_to_base(ccy, base, fx, pd.DatetimeIndex(idx)).to_numpy()
    for col in ("Open", "High", "Low", "Close", "Adj Close"):
        if col in out.columns:
            out[col] = out[col].astype(float) * r
    return out


def convert_data_map(data_map: Dict[str, pd.DataFrame], base: str,
                     years: int = 4) -> Dict[str, pd.DataFrame]:
    """Convert raw OHLCV frames (before indicators) into `base` currency."""
    ccys = {ticker_currency(t) for t in data_map} | {base}
    fx = fetch_fx(ccys, years=years)
    return {t: convert_df(df, ticker_currency(t), base, fx)
            for t, df in data_map.items()}
