"""
run_swing_tracker.py
====================
Paper-trade the short-term strategy forward, one evening at a time, with the
*same* mechanics as backtest.py — so what you trade matches what was tested.

Each `scan` (run after the markets close):
  1. Fills the orders printed by the previous scan at the next session's open
     (slippage + commission, exactly like the backtest), unless you recorded
     your real fill with `fill`.
  2. Runs DecisionEngine.run_day() on the latest close (backtest context, so no
     extra live-only exits), updating peaks, breakeven and trailing stops.
  3. Prints your positions with their stops, and the SELL / BUY orders for the
     next open. Missed evenings are caught up day by day.

A tracker stores a full copy of the strategy config when it is started
(config.py defaults + the tracker's own slot/size/momentum settings) and
applies exactly that copy on every scan, then restores the caller's config.
So the GUIs' Settings tab can't change how an existing tracker trades, and a
tracker behaves the same whether it is driven from the CLI, app.py or
app_web.py.

All accounting is in EUR when the universe mixes currencies (src/fx.py);
prices and stops are also shown in each stock's own currency for ordering.

Usage:
  python src/run_swing_tracker.py init --equity 10000 --markets US,EU \\
      --max-positions 3 --position-size 0.33 --no-momentum-exit
  python src/run_swing_tracker.py scan
  python src/run_swing_tracker.py fill CB --price 379.50 --shares 9   # optional: your real fill
  python src/run_swing_tracker.py skip AAPL                           # optional: you did not place it
  python src/run_swing_tracker.py status

State lives in portfolio/swing_tracker.json (git-ignored). Research and paper
trading only — not financial advice.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import importlib.util
import io
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, TextIO

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pandas as pd

import config
from adaptive_tuner import AdaptiveTuner
from backtest import _mark_to_market, _top_velocity_tickers
from decision_engine import DecisionEngine

STATE_PATH = Path(__file__).parent.parent / "portfolio" / "swing_tracker.json"
_MIN_BARS = 50          # same warm-up as backtest.py
_HISTORY_YEARS = 4

# Strategy-config dicts a tracker snapshots at start and re-applies on each scan
_CONFIG_NAMES = ["ACCOUNT", "RISK", "REGIME", "MARKET_PARAMS", "GATE_DEFAULTS",
                 "TUNER_PARAMS", "MOMENTUM_EXIT", "RANKING", "QUALITY_FILTER",
                 "DYNAMIC_UNIVERSE"]

DEFAULT_SETTINGS: Dict[str, Any] = {
    "equity": 10_000.0, "markets": ["US", "EU"], "max_positions": 3,
    "position_size": 0.33, "momentum_exit": False,
    "commission": 0.001, "slippage": 0.001,
}


class TrackerError(Exception):
    """A user-facing problem (no tracker yet, unknown order, …)."""


# ── Config snapshot ───────────────────────────────────────────────────────────

def _pristine_config() -> Any:
    """A fresh copy of config.py's defaults, untouched by any GUI patching."""
    path = Path(config.__file__)
    spec = importlib.util.spec_from_file_location("_mastermind_config_defaults", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_engine_config(settings: Dict[str, Any]) -> Dict[str, Any]:
    """config.py defaults with the tracker's own settings applied."""
    base = _pristine_config()
    snap = {n: copy.deepcopy(getattr(base, n)) for n in _CONFIG_NAMES}
    size = settings["position_size"]
    snap["RISK"]["MAX_OPEN_POSITIONS"] = settings["max_positions"]
    snap["RISK"]["MAX_POSITION_SIZE_PCT"] = size
    snap["RISK"]["MAX_TOTAL_CONCENTRATION_PCT"] = max(size, min(0.32, size * 1.33))
    snap["MOMENTUM_EXIT"]["ENABLED"] = settings["momentum_exit"]
    snap["ACCOUNT"]["commission"] = settings["commission"]
    snap["ACCOUNT"]["slippage"] = settings["slippage"]
    return json.loads(json.dumps(snap, default=_jsonable))


def _put(name: str, value: Any) -> None:
    live = getattr(config, name)
    live.clear()
    live.update(copy.deepcopy(value))


@contextlib.contextmanager
def use_tracker_config(state: Dict[str, Any]) -> Iterator[None]:
    """Apply the tracker's stored config for the duration, then restore the caller's."""
    saved = {n: copy.deepcopy(getattr(config, n)) for n in _CONFIG_NAMES}
    cfg = state.get("engine_config") or build_engine_config(state["settings"])
    try:
        for n in _CONFIG_NAMES:
            if n in cfg:
                _put(n, cfg[n])
        yield
    finally:
        for n, v in saved.items():
            _put(n, v)


# ── State ─────────────────────────────────────────────────────────────────────

def _jsonable(o: Any) -> Any:
    """numpy scalars -> Python numbers/bools; anything else -> str."""
    return o.item() if hasattr(o, "item") else str(o)


def tracker_exists(path: Path = STATE_PATH) -> bool:
    return Path(path).exists()


def load_state(path: Path = STATE_PATH) -> Dict[str, Any]:
    path = Path(path)
    if not path.exists():
        raise TrackerError("No tracker has been started yet. Start one first.")
    return json.loads(path.read_text())


def save_state(state: Dict[str, Any], path: Path = STATE_PATH) -> None:
    path = Path(path)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(state, indent=1, default=_jsonable))


def new_state(settings: Dict[str, Any], universe: Dict[str, List[str]], start: str) -> Dict[str, Any]:
    return {"settings": dict(settings), "engine_config": build_engine_config(settings),
            "universe": universe, "start": start, "last_date": None,
            "cash": float(settings["equity"]), "positions": [], "closed": [],
            "pending": None, "tuner": None, "equity_curve": []}


# ── Data ──────────────────────────────────────────────────────────────────────

def load_market_data(watchlist: Dict[str, List[str]], quiet: bool = True):
    """Return (raw local-currency OHLC, account-currency OHLC + indicators, currency)."""
    from data import fetch_all
    from fx import base_currency_for, convert_data_map, ticker_currency
    from indicators import calculate_all

    sink = io.StringIO()
    with contextlib.redirect_stdout(sink) if quiet else contextlib.nullcontext():
        raw = fetch_all(watchlist, years=_HISTORY_YEARS)
        base = base_currency_for(raw)
        conv = convert_data_map(raw, base, years=_HISTORY_YEARS) if base else raw
    dm = {t: calculate_all(df) for t, df in conv.items()}
    ccy = base or (ticker_currency(next(iter(raw))) if raw else "")
    return raw, dm, ccy


# ── Core: one trading day, mirroring backtest.run_backtest's loop body ────────

def _fill_pending(state: Dict[str, Any], dm: Dict[str, pd.DataFrame],
                  raw: Dict[str, pd.DataFrame], day: pd.Timestamp,
                  prev_day_close: Dict[str, pd.DataFrame]) -> None:
    """Execute the previous scan's orders at `day`'s open (backtest next_day)."""
    pend = state.get("pending")
    if not pend:
        return
    comm = config.ACCOUNT.get("commission", 0.001)
    slip = config.ACCOUNT.get("slippage", 0.001)

    def open_px(t: str, side: str) -> Optional[float]:
        df = dm.get(t)
        if df is None or day not in df.index:
            return None
        px = float(df.at[day, "Open"])
        if not (px > 0):
            return None
        return round(px * (1 + slip) if side == "buy" else px * (1 - slip), 6)

    def manual_px(order: Dict[str, Any]) -> Optional[float]:
        """A user-recorded fill, converted from local currency to account currency."""
        if "fill_local" not in order:
            return None
        t = order["ticker"]
        r, d = raw.get(t), dm.get(t)
        if r is None or d is None or day not in r.index or day not in d.index:
            return None
        rate = float(d.at[day, "Open"]) / float(r.at[day, "Open"])
        return float(order["fill_local"]) * rate

    # Exits first (cash returns before entries, as in the backtest)
    held = {p["ticker"]: p for p in state["positions"]}
    for order in pend["sells"]:
        t = order["ticker"]
        pos = held.get(t)
        if pos is None or order.get("skipped"):
            continue
        px = manual_px(order) or open_px(t, "sell")
        if px is None:
            prev = prev_day_close.get(t)
            px = float(prev.iloc[-1]["Close"]) if prev is not None else pos["entry_price"]
        shares = pos["shares"]
        proceeds = px * shares - comm * px * shares
        pnl = proceeds - float(pos["cost"])
        state["cash"] += proceeds
        state["closed"].append({**pos, "exit_date": day.strftime("%Y-%m-%d"),
                                "exit_price": round(px, 6), "pnl": round(pnl, 2),
                                "exit_reason": order.get("reason", "")})
        del held[t]
    state["positions"] = list(held.values())

    # Entries
    equity = pend["equity"]
    baseline = config.RISK.get("MAX_POSITION_SIZE_PCT", 0.12)
    conc = config.RISK.get("MAX_TOTAL_CONCENTRATION_PCT", 0.18)
    owned = {p["ticker"] for p in state["positions"]}
    for order in pend["buys"]:
        t = order["ticker"]
        if t in owned or order.get("skipped"):
            continue
        px = manual_px(order) or open_px(t, "buy")
        if px is None or px <= 0:
            continue
        if "fill_shares" in order:
            shares = int(order["fill_shares"])
        else:
            scale = 1.5 if t in pend["leaders"] else 1.0
            target = min(equity * baseline * scale, equity * conc)
            shares = math.floor(target / (px * (1 + comm)))
            if shares <= 0:
                continue
            target_cost = px * shares * (1 + comm)
            cost = px * shares + comm * px * shares
            if cost > state["cash"]:
                shares = int(state["cash"] / (px * (1 + comm)))
                if shares <= 0:
                    continue
                cost = px * shares * (1 + comm)
                min_fill = config.RISK.get("MIN_FILL_PCT", {}).get(order["market"], 0.0)
                if cost < min_fill * target_cost:
                    continue
        cost = px * shares + comm * px * shares
        if shares <= 0 or cost > state["cash"] + 1e-6:
            continue
        stop = px - order["stop_mult"] * order["atr"]
        state["cash"] -= cost
        pos = {
            "ticker": t, "market": order["market"], "sector": order["sector"],
            "entry_price": px, "entry_date": day.strftime("%Y-%m-%d"),
            "shares": shares, "stop_loss": stop, "stop_loss_initial": stop,
            "trail_mult": order["trail_mult"], "peak_price": px,
            "atr_at_entry": order["atr"], "risk_pct": order["risk_pct"],
            "regime": order["regime"], "is_high_vol": order["is_high_vol"],
            "cost": round(cost, 2), "quality_score": None,
        }
        state["positions"].append(pos)
        owned.add(t)
    state["pending"] = None


def _run_engine(state: Dict[str, Any], day: pd.Timestamp,
                data_today: Dict[str, pd.DataFrame]) -> None:
    """Engine pass on `day`'s close; store orders for the next open."""
    wl = {m: [t for t in ts if t in data_today] for m, ts in state["universe"].items()}
    equity = _mark_to_market(state["cash"], state["positions"], data_today)
    tuner = AdaptiveTuner.from_dict(state["tuner"]) if state.get("tuner") else AdaptiveTuner()
    engine = DecisionEngine(tuner=tuner)
    engine.peak_equity = max(state.get("peak_equity", equity), equity)
    with contextlib.redirect_stdout(io.StringIO()):
        res = engine.run_day(today=day, data_map=data_today, portfolio=state["positions"],
                             equity=equity, context="backtest", watchlist=wl)
    leaders = sorted(_top_velocity_tickers(data_today, wl, top_n=3))

    sells = [{"ticker": p["ticker"], "reason": p.get("exit_reason", "")} for p in res["exits"]]
    exited = {o["ticker"] for o in sells}
    # Positions keep their updated stops; exiting ones stay until the sale fills
    state["positions"] = res["held"] + list(res["exits"])
    buys, seen = [], set()
    for e in res["new_entries"] + res["replacement_queue"]:
        t = e["ticker"]
        if t in seen:
            continue
        seen.add(t)
        reg = e.get("regime") if isinstance(e.get("regime"), dict) else {}
        buys.append({
            "ticker": t, "market": e.get("market", "US"), "sector": e.get("sector", "Unknown"),
            "stop_mult": reg.get("stop_mult", 2.0), "atr": e.get("atr", 0) or 0,
            "trail_mult": e.get("trail_mult", 5.0), "risk_pct": reg.get("risk_pct", 0.05),
            "regime": reg.get("label", "Normal"), "is_high_vol": e.get("is_high_vol", False),
        })
    state["pending"] = {"from_date": day.strftime("%Y-%m-%d"), "equity": equity,
                        "leaders": leaders, "sells": sells, "buys": buys}
    state["tuner"] = engine.tuner.to_dict()
    state["peak_equity"] = engine.peak_equity
    state["last_date"] = day.strftime("%Y-%m-%d")
    state["equity_curve"].append({"date": state["last_date"], "equity": round(equity, 2)})
    for p in state["positions"]:
        if p["ticker"] in exited:
            p["_selling"] = True


def advance(state: Dict[str, Any], raw: Dict[str, pd.DataFrame],
            dm: Dict[str, pd.DataFrame], upto: Optional[pd.Timestamp] = None) -> List[str]:
    """Process every trading day after state['last_date'] (from 'start') up to `upto`.
    Call inside `use_tracker_config(state)`."""
    start = pd.Timestamp(state["start"])
    last = pd.Timestamp(state["last_date"]) if state.get("last_date") else None
    days = sorted({d for df in dm.values() for d in df.index
                   if d >= start and (last is None or d > last) and (upto is None or d <= upto)})
    done = []
    for day in days:
        data_today = {t: df[df.index <= day] for t, df in dm.items()}
        data_today = {t: d for t, d in data_today.items() if len(d) >= _MIN_BARS}
        prev = {t: df[df.index < day] for t, df in dm.items()}
        for p in state["positions"]:
            p.pop("_selling", None)
        _fill_pending(state, dm, raw, day, prev)
        _run_engine(state, day, data_today)
        done.append(day.strftime("%Y-%m-%d"))
    return done


# ── Reporting ─────────────────────────────────────────────────────────────────

def _local(t: str, eur_px: float, raw, dm) -> str:
    from fx import ticker_currency
    r, d = raw.get(t), dm.get(t)
    ccy = ticker_currency(t)
    if r is None or d is None or r.empty:
        return ""
    rate = float(r["Close"].iloc[-1]) / float(d["Close"].iloc[-1])
    val = eur_px * rate
    if ccy == "GBp":
        return f"{val:,.0f}p"
    return f"{ccy} {val:,.2f}"


def report(state: Dict[str, Any], raw, dm, ccy: str, out: Optional[TextIO] = None) -> str:
    """Write the positions / orders report to `out` (if given) and return it.
    Call inside `use_tracker_config(state)` so sizing estimates use the tracker's config."""
    lines: List[str] = []
    p_ = lines.append
    sym = "€" if ccy == "EUR" else (ccy + " ")
    last = state.get("last_date")
    data_today = {t: df[df.index <= pd.Timestamp(last)] for t, df in dm.items()} if last else dm
    eq = _mark_to_market(state["cash"], list(state["positions"]), data_today)
    s = state["settings"]
    p_(f"Swing tracker — as of close {last or '(not scanned yet)'}   "
       f"(settings: {s['max_positions']} slots × {s['position_size']:.0%}, "
       f"momentum exit {'on' if s['momentum_exit'] else 'off'}, markets {','.join(s['markets'])})")
    p_(f"Equity {sym}{eq:,.0f}  ({(eq / s['equity'] - 1) * 100:+.1f}% since {state['start']})   "
       f"cash {sym}{state['cash']:,.0f}")

    held = [p for p in state["positions"] if not p.get("_selling")]
    if held:
        p_("")
        p_("HOLD")
        for p in held:
            t = p["ticker"]
            close = float(data_today[t]["Close"].iloc[-1]) if t in data_today else p["entry_price"]
            pl = close * p["shares"] - p["cost"]
            p_(f"  {t:10} {p['shares']:>5} sh  close {_local(t, close, raw, dm):>14}  "
               f"P&L {sym}{pl:+,.0f}   stop {_local(t, p['stop_loss'], raw, dm):>14}"
               f"  ({(p['stop_loss'] / close - 1) * 100:+.1f}%)")
    pend = state.get("pending") or {"sells": [], "buys": []}
    if pend["sells"]:
        p_("")
        p_("SELL at next open")
        for o in pend["sells"]:
            pos = next((x for x in state["positions"] if x["ticker"] == o["ticker"]), None)
            note = "  (skipped)" if o.get("skipped") else (
                f"  (your fill: {o['fill_local']})" if "fill_local" in o else "")
            p_(f"  {o['ticker']:10} {pos['shares'] if pos else '?':>5} sh   reason: {o['reason']}{note}")
    if pend["buys"]:
        p_("")
        p_("BUY at next open (shares are an estimate from today's close; "
           "the tracker re-sizes at the real open)")
        comm = config.ACCOUNT.get("commission", 0.001)
        slip = config.ACCOUNT.get("slippage", 0.001)
        est_cash = state["cash"] + sum(
            float(data_today[o["ticker"]]["Close"].iloc[-1]) * next(
                x["shares"] for x in state["positions"] if x["ticker"] == o["ticker"])
            for o in pend["sells"] if o["ticker"] in data_today
            and any(x["ticker"] == o["ticker"] for x in state["positions"]))
        for o in pend["buys"]:
            t = o["ticker"]
            if t not in data_today:
                continue
            if o.get("skipped"):
                p_(f"  {t:10}  (skipped)")
                continue
            close = float(data_today[t]["Close"].iloc[-1])
            scale = 1.5 if t in pend["leaders"] else 1.0
            target = min(pend["equity"] * config.RISK["MAX_POSITION_SIZE_PCT"] * scale,
                         pend["equity"] * config.RISK["MAX_TOTAL_CONCENTRATION_PCT"])
            target = min(target, est_cash)
            sh = math.floor(target / (close * (1 + slip) * (1 + comm)))
            if sh <= 0:
                p_(f"  {t:10}  not enough cash for a position")
                continue
            est_cash -= sh * close * (1 + comm)
            stop = close - o["stop_mult"] * o["atr"]
            note = f"  (your fill: {o['fill_local']})" if "fill_local" in o else ""
            p_(f"  {t:10} ~{sh:>4} sh  ~{sym}{sh * close:,.0f}   last close "
               f"{_local(t, close, raw, dm):>14}   starting stop ≈ {_local(t, stop, raw, dm)} "
               f"({(stop / close - 1) * 100:.1f}%){note}")
    if not pend["sells"] and not pend["buys"]:
        p_("")
        p_("No orders for the next open.")
    if state["closed"]:
        tot = sum(c["pnl"] for c in state["closed"])
        p_("")
        p_(f"Closed trades: {len(state['closed'])}, realised {sym}{tot:+,.0f}")
    p_("")
    p_("Research and paper trading only — not financial advice.")
    text = "\n".join(lines) + "\n"
    if out is not None:
        out.write(text)
    return text


# ── Library API (used by the CLI, app.py and app_web.py) ──────────────────────

def init_tracker(equity: float = 10_000.0, markets: Optional[List[str]] = None,
                 max_positions: int = 3, position_size: float = 0.33,
                 momentum_exit: bool = False, commission: float = 0.001,
                 slippage: float = 0.001, start: Optional[str] = None,
                 overwrite: bool = False, path: Path = STATE_PATH) -> Dict[str, Any]:
    """Create a tracker. Its first scan day is `start` (default: the latest close)."""
    from universe import get_dynamic_watchlist
    if tracker_exists(path) and not overwrite:
        raise TrackerError("A tracker already exists. Choose to overwrite it to start over.")
    if equity <= 0 or max_positions <= 0 or not (0 < position_size <= 1):
        raise TrackerError("Equity and slots must be positive, and position size between 0 and 1.")
    mk = [m.strip().upper() for m in (markets or ["US", "EU"]) if m.strip()]
    if not mk or any(m not in ("US", "EU", "IN") for m in mk):
        raise TrackerError(f"Markets must be US, EU and/or IN (got {markets}).")
    settings = {"equity": float(equity), "markets": mk, "max_positions": int(max_positions),
                "position_size": float(position_size), "momentum_exit": bool(momentum_exit),
                "commission": float(commission), "slippage": float(slippage)}
    pristine = _pristine_config()
    with contextlib.redirect_stdout(io.StringIO()):
        wl = get_dynamic_watchlist(mk, pristine.DYNAMIC_UNIVERSE["SCORE_TOP_N"],
                                   max_age_days=pristine.DYNAMIC_UNIVERSE.get("MAX_AGE_DAYS", 7))
    if not start:
        _, dm, _ = load_market_data(wl)
        start = max(df.index[-1] for df in dm.values()).strftime("%Y-%m-%d")
    state = new_state(settings, wl, start)
    save_state(state, path)
    return state


def scan_tracker(path: Path = STATE_PATH) -> Dict[str, Any]:
    """Evening run. Returns {'days': [...processed dates], 'report': text, 'state': state}."""
    state = load_state(path)
    raw, dm, ccy = load_market_data(state["universe"])
    with use_tracker_config(state):
        done = advance(state, raw, dm)
        save_state(state, path)
        text = report(state, raw, dm, ccy)
    return {"days": done, "report": text, "state": state}


def tracker_status(path: Path = STATE_PATH) -> Dict[str, Any]:
    """Report without advancing. Returns {'report': text, 'state': state}."""
    state = load_state(path)
    raw, dm, ccy = load_market_data(state["universe"])
    with use_tracker_config(state):
        text = report(state, raw, dm, ccy)
    return {"report": text, "state": state}


def pending_orders(path: Path = STATE_PATH) -> List[Dict[str, Any]]:
    """Open orders for the next open: [{'side': 'BUY'|'SELL', 'ticker', 'skipped', 'fill_local'}]."""
    if not tracker_exists(path):
        return []
    pend = load_state(path).get("pending") or {"buys": [], "sells": []}
    out = []
    for side, key in (("SELL", "sells"), ("BUY", "buys")):
        for o in pend[key]:
            out.append({"side": side, "ticker": o["ticker"], "skipped": bool(o.get("skipped")),
                        "fill_local": o.get("fill_local"), "fill_shares": o.get("fill_shares")})
    return out


def _find_order(state: Dict[str, Any], ticker: str) -> Dict[str, Any]:
    pend = state.get("pending")
    if not pend:
        raise TrackerError("There are no open orders. Run a scan first.")
    for side in ("buys", "sells"):
        for o in pend[side]:
            if o["ticker"].upper() == ticker.strip().upper():
                return o
    raise TrackerError(f"{ticker} has no open order.")


def record_fill(ticker: str, price: float, shares: Optional[int] = None,
                path: Path = STATE_PATH) -> str:
    """Record your real fill (price in the stock's own currency); applied on the next scan."""
    if not (price > 0):
        raise TrackerError("Fill price must be positive.")
    if shares is not None and shares <= 0:
        raise TrackerError("Shares must be positive.")
    state = load_state(path)
    o = _find_order(state, ticker)
    o["fill_local"] = float(price)
    o.pop("skipped", None)
    if shares is not None:
        o["fill_shares"] = int(shares)
    save_state(state, path)
    return (f"Recorded fill for {o['ticker']} at {price}"
            f"{f' × {shares} shares' if shares else ''} (local currency). "
            f"It is applied on the next scan.")


def skip_order(ticker: str, path: Path = STATE_PATH) -> str:
    """Mark an open order as not placed."""
    state = load_state(path)
    o = _find_order(state, ticker)
    o["skipped"] = True
    o.pop("fill_local", None)
    o.pop("fill_shares", None)
    save_state(state, path)
    return f"{o['ticker']} order marked as not placed."


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description="Mastermind Pro — swing-trading paper tracker")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="Start a new tracker")
    p.add_argument("--equity", type=float, default=DEFAULT_SETTINGS["equity"])
    p.add_argument("--markets", default="US,EU")
    p.add_argument("--max-positions", type=int, default=DEFAULT_SETTINGS["max_positions"])
    p.add_argument("--position-size", type=float, default=DEFAULT_SETTINGS["position_size"])
    p.add_argument("--momentum-exit", action="store_true", help="Enable the momentum-exit timer")
    p.add_argument("--no-momentum-exit", action="store_true",
                   help="Disable the momentum-exit timer (the default)")
    p.add_argument("--commission", type=float, default=DEFAULT_SETTINGS["commission"])
    p.add_argument("--slippage", type=float, default=DEFAULT_SETTINGS["slippage"])
    p.add_argument("--start", default=None,
                   help="First scan day YYYY-MM-DD (default: latest close; orders fill the next open)")
    p.add_argument("--force", action="store_true", help="Overwrite an existing tracker")
    sub.add_parser("scan", help="Evening run: fill yesterday's orders, print tomorrow's")
    p = sub.add_parser("fill", help="Record your real fill for an open order")
    p.add_argument("ticker")
    p.add_argument("--price", type=float, required=True, help="Fill price in the stock's own currency")
    p.add_argument("--shares", type=int, default=None)
    p = sub.add_parser("skip", help="Mark an open order as not placed")
    p.add_argument("ticker")
    sub.add_parser("status", help="Show positions and open orders without advancing")
    args = ap.parse_args()

    try:
        if args.cmd == "init":
            print("Building universe and finding the latest trading day…")
            st = init_tracker(args.equity, args.markets.split(","), args.max_positions,
                              args.position_size, args.momentum_exit and not args.no_momentum_exit,
                              args.commission, args.slippage, args.start, args.force)
            print(f"Tracker started: {sum(len(v) for v in st['universe'].values())} stocks, "
                  f"first scan day {st['start']}. Now run: python src/run_swing_tracker.py scan")
        elif args.cmd == "scan":
            print("Fetching prices…")
            res = scan_tracker()
            d = res["days"]
            print(f"Processed {len(d)} trading day(s): {d[0]} → {d[-1]}\n" if d
                  else "No new trading day since the last scan.\n")
            print(res["report"], end="")
        elif args.cmd == "status":
            print(tracker_status()["report"], end="")
        elif args.cmd == "fill":
            print(record_fill(args.ticker, args.price, args.shares))
        elif args.cmd == "skip":
            print(skip_order(args.ticker))
    except TrackerError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
