"""
run_backtest.py
===============
CLI backtest runner.

Usage:
  python src/run_backtest.py
  python src/run_backtest.py --market US
  python src/run_backtest.py --market EU --start 2020-01-01 --years 5
  python src/run_backtest.py --market ALL --start 2021-01-01
  python src/run_backtest.py --market US,EU --start 2026-01-01 --equity 10000 \
      --max-positions 5 --position-size 0.20 --no-momentum-exit
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import ACCOUNT, WATCHLIST, DYNAMIC_UNIVERSE, RISK, MOMENTUM_EXIT
from backtest import run_backtest
from report import backtest_report


def main() -> None:
    parser = argparse.ArgumentParser(description="Mastermind Pro — backtester")
    parser.add_argument("--market",      default="ALL",
                        help="ALL, US, EU, IN, or a comma list like US,EU (default: ALL)")
    parser.add_argument("--start",       default=None,
                        help="Start date YYYY-MM-DD")
    parser.add_argument("--end",         default=None,
                        help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--years",       type=int, default=3,
                        help="Years of history when --start not given (default: 3)")
    parser.add_argument("--equity",      type=float, default=None,
                        help="Initial equity (default: from config)")
    parser.add_argument("--slippage",   type=float, default=None,
                        help="Slippage fraction (default: 0.001)")
    parser.add_argument("--commission", type=float, default=None,
                        help="Commission fraction (default: 0.001)")
    parser.add_argument("--no-dynamic", action="store_true",
                        help="Use hardcoded watchlist instead of dynamic index constituents")
    parser.add_argument("--max-positions", type=int, default=None,
                        help="Override RISK MAX_OPEN_POSITIONS (applies to all markets)")
    parser.add_argument("--position-size", type=float, default=None,
                        help="Override MAX_POSITION_SIZE_PCT, e.g. 0.20; leader cap "
                             "becomes min(0.32, 1.33x) of it")
    parser.add_argument("--no-momentum-exit", action="store_true",
                        help="Disable the momentum-exit timer")
    args = parser.parse_args()

    markets_req = [m.strip().upper() for m in args.market.split(",") if m.strip()]
    valid = {"ALL", "US", "EU", "IN"}
    if not markets_req or any(m not in valid for m in markets_req) or (
            "ALL" in markets_req and len(markets_req) > 1):
        parser.error(f"--market must be ALL or a comma list of US,EU,IN (got {args.market!r})")

    if args.max_positions is not None:
        RISK["MAX_OPEN_POSITIONS"] = args.max_positions
    if args.position_size is not None:
        RISK["MAX_POSITION_SIZE_PCT"] = args.position_size
        RISK["MAX_TOTAL_CONCENTRATION_PCT"] = max(args.position_size,
                                                  min(0.32, args.position_size * 1.33))
    if args.no_momentum_exit:
        MOMENTUM_EXIT["ENABLED"] = False

    equity = args.equity or ACCOUNT["equity"]
    active_markets = (list(WATCHLIST.keys()) if markets_req == ["ALL"] else markets_req)
    label  = "ALL_MARKETS" if markets_req == ["ALL"] else "+".join(active_markets) + "_only"
    market_arg = active_markets[0] if len(active_markets) == 1 else "ALL"

    # Build watchlist (dynamic index constituents or hardcoded fallback)
    use_dyn = DYNAMIC_UNIVERSE.get("ENABLED", False) and not args.no_dynamic
    if use_dyn:
        from universe import get_dynamic_watchlist
        score_top_n = DYNAMIC_UNIVERSE.get("SCORE_TOP_N", {})
        print(f"\nBuilding dynamic universe "
              f"(US={score_top_n.get('US','—')}, "
              f"EU={score_top_n.get('EU','—')}, "
              f"IN={score_top_n.get('IN','—')})…")
        watchlist_override = get_dynamic_watchlist(
            active_markets, score_top_n,
            max_age_days=DYNAMIC_UNIVERSE.get("MAX_AGE_DAYS", 7),
            as_of=args.start,
        )
    else:
        watchlist_override = {m: WATCHLIST[m] for m in active_markets if m in WATCHLIST}

    total_tickers = sum(len(v) for v in watchlist_override.values())
    print(f"\nBacktest: market={args.market}  equity={equity:,.0f}  "
          f"tickers={total_tickers}  dynamic={'yes' if use_dyn else 'no'}")

    result = run_backtest(
        market=market_arg,
        start=args.start,
        end=args.end,
        years=args.years,
        initial_equity=equity,
        slippage=args.slippage,
        commission=args.commission,
        watchlist_override=watchlist_override,
    )

    if "error" in result:
        print(f"ERROR: {result['error']}")
        sys.exit(1)

    backtest_report(result, market_label=label)


if __name__ == "__main__":
    main()
