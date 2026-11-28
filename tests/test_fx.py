"""Tests for src/fx.py — currency detection and conversion to one base currency."""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from fx import base_currency_for, convert_df, rate_to_base, ticker_currency  # noqa: E402


def _fx():
    idx = pd.to_datetime(["2026-01-02", "2026-01-05"])
    return {
        "USD": pd.Series([1.10, 1.20], index=idx),   # USD per EUR
        "GBP": pd.Series([0.85, 0.80], index=idx),   # GBP per EUR
    }


class TestTickerCurrency:
    @pytest.mark.parametrize("t,ccy", [
        ("AAPL", "USD"), ("BRK-B", "USD"), ("SAP.DE", "EUR"), ("ENEL.MI", "EUR"),
        ("AZN.L", "GBp"), ("NESN.SW", "CHF"), ("NOVO-B.CO", "DKK"), ("TCS.NS", "INR"),
    ])
    def test_suffixes(self, t, ccy):
        assert ticker_currency(t) == ccy

    def test_single_currency_needs_no_conversion(self):
        assert base_currency_for(["TCS.NS", "INFY.NS"]) is None
        assert base_currency_for(["AAPL", "MSFT"]) is None

    def test_mixed_converts_to_eur(self):
        assert base_currency_for(["AAPL", "SAP.DE"]) == "EUR"
        assert base_currency_for(["SAP.DE", "AZN.L"]) == "EUR"


class TestConversion:
    def test_usd_to_eur(self):
        idx = pd.DatetimeIndex(pd.to_datetime(["2026-01-02", "2026-01-05"]))
        r = rate_to_base("USD", "EUR", _fx(), idx)
        assert r.iloc[0] == pytest.approx(1 / 1.10)
        assert r.iloc[1] == pytest.approx(1 / 1.20)

    def test_pence_to_eur(self):
        idx = pd.DatetimeIndex(pd.to_datetime(["2026-01-02"]))
        # 1000 pence = £10 = 10 / 0.85 EUR
        df = pd.DataFrame({"Open": [1000.0], "High": [1000.0], "Low": [1000.0],
                           "Close": [1000.0], "Volume": [5]}, index=idx)
        out = convert_df(df, "GBp", "EUR", _fx())
        assert out["Close"].iloc[0] == pytest.approx(10 / 0.85)
        assert out["Volume"].iloc[0] == 5

    def test_holiday_forward_fill(self):
        idx = pd.DatetimeIndex(pd.to_datetime(["2026-01-03"]))   # no FX print
        r = rate_to_base("USD", "EUR", _fx(), idx)
        assert r.iloc[0] == pytest.approx(1 / 1.10)

    def test_same_currency_unchanged(self):
        df = pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime(["2026-01-02"]))
        assert convert_df(df, "EUR", "EUR", _fx()) is df
