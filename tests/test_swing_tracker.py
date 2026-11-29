"""
The swing tracker must trade exactly like backtest.run_backtest: same entries,
same exits, same P&L — even when its state is saved and reloaded between days.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import config  # noqa: E402


def _series(seed: int, periods: int = 320, trend: float = 0.0012, vol: float = 0.018) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start="2021-01-01", periods=periods)
    close = 100 * np.cumprod(1 + trend + vol * rng.standard_normal(periods))
    open_ = close * (1 + 0.004 * rng.standard_normal(periods))
    high = np.maximum(close, open_) * (1 + 0.006 * np.abs(rng.standard_normal(periods)))
    low = np.minimum(close, open_) * (1 - 0.006 * np.abs(rng.standard_normal(periods)))
    volume = np.abs(rng.normal(2_000_000, 400_000, periods))
    return pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close,
                         "Volume": volume}, index=dates)


@pytest.fixture
def restore_config():
    saved = (copy.deepcopy(config.RISK), copy.deepcopy(config.MOMENTUM_EXIT),
             copy.deepcopy(config.ACCOUNT))
    yield
    config.RISK.clear(); config.RISK.update(saved[0])
    config.MOMENTUM_EXIT.clear(); config.MOMENTUM_EXIT.update(saved[1])
    config.ACCOUNT.clear(); config.ACCOUNT.update(saved[2])


SETTINGS = {"equity": 10_000.0, "markets": ["US"], "max_positions": 3, "position_size": 0.33,
            "momentum_exit": False, "commission": 0.001, "slippage": 0.001}


def _new_state(universe, start):
    return {"settings": dict(SETTINGS), "universe": universe, "start": start, "last_date": None,
            "cash": SETTINGS["equity"], "positions": [], "closed": [], "pending": None,
            "tuner": None, "equity_curve": []}


def _data():
    from indicators import calculate_all
    tickers = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    raw = {t: _series(seed=i + 3) for i, t in enumerate(tickers)}
    return raw, {t: calculate_all(df) for t, df in raw.items()}, {"US": tickers}


def test_tracker_matches_backtest(restore_config):
    import run_swing_tracker as T
    from backtest import run_backtest

    T.apply_settings(SETTINGS)
    raw, dm, wl = _data()
    start, mid = "2021-06-01", pd.Timestamp("2021-09-01")
    bt = run_backtest(market="US", start=start, end="2021-12-31", initial_equity=10_000,
                      watchlist_override=wl, data_map_override=dm)
    assert bt["closed_trades"], "fixture should produce trades"

    state = _new_state(wl, start)
    T.advance(state, raw, dm, upto=mid)
    state = json.loads(json.dumps(state, default=T._jsonable))   # a new evening
    T.advance(state, raw, dm, upto=pd.Timestamp("2021-12-31"))

    bt_closed = sorted((t["ticker"], t["entry_date"], t["shares"], round(t["pnl"], 2))
                       for t in bt["closed_trades"])
    tr_closed = sorted((c["ticker"], c["entry_date"], c["shares"], round(c["pnl"], 2))
                       for c in state["closed"])
    assert tr_closed == bt_closed

    # The backtest sells anything still flagged on its last day at that close;
    # compare positions that the tracker is not about to sell.
    selling = {o["ticker"] for o in (state["pending"] or {}).get("sells", [])}
    bt_open = sorted((p["ticker"], p["shares"]) for p in bt["open_positions"])
    tr_open = sorted((p["ticker"], p["shares"]) for p in state["positions"]
                     if p["ticker"] not in selling)
    assert tr_open == bt_open


def test_manual_fill_and_skip(restore_config):
    import run_swing_tracker as T

    T.apply_settings(SETTINGS)
    raw, dm, wl = _data()
    state = _new_state(wl, "2021-06-01")
    days = sorted(dm["AAA"].index[dm["AAA"].index >= "2021-06-01"])
    for d in days:                       # advance until the engine proposes a buy
        T.advance(state, raw, dm, upto=d)
        if state["pending"] and state["pending"]["buys"]:
            break
    assert state["pending"]["buys"], "fixture should produce a buy"
    ticker = state["pending"]["buys"][0]["ticker"]
    nxt = days[days.index(pd.Timestamp(state["last_date"])) + 1]
    nxt_s = nxt.strftime("%Y-%m-%d")

    filled = copy.deepcopy(state)
    filled["pending"]["buys"][0].update({"fill_local": 50.0, "fill_shares": 7})
    T.advance(filled, raw, dm, upto=nxt)
    pos = {p["ticker"]: p for p in filled["positions"]}
    assert pos[ticker]["shares"] == 7
    assert pos[ticker]["entry_price"] == pytest.approx(50.0)
    assert pos[ticker]["entry_date"] == nxt_s

    skipped = copy.deepcopy(state)
    skipped["pending"]["buys"][0]["skipped"] = True
    T.advance(skipped, raw, dm, upto=nxt)
    assert all(not (p["ticker"] == ticker and p["entry_date"] == nxt_s)
               for p in skipped["positions"])
