#!/usr/bin/env python3
"""
Spread monitoring mode — observe only, no trading.

Run this first for 1-2 weeks to:
1. Quantify the average edge (fair value vs Polymarket price)
2. Measure signal frequency and quality
3. Validate your vol model against implied Polymarket vol
4. Estimate realistic PnL before going live

Usage:
    python run_monitor.py --strike 100000 --expiry 2025-03-31 --token-id <polymarket_yes_token_id>

    # Or with defaults for testing:
    python run_monitor.py --strike 100000 --expiry 2025-03-31
"""

import asyncio
import argparse
import logging
import sys
import time
from datetime import datetime, timezone

# Add project root to path
sys.path.insert(0, ".")

from config import DEFAULT_SYMBOL, VOL_EWMA_LAMBDA, SPREAD_THRESHOLD, MIN_EDGE_AFTER_COSTS
from arbitrage.pricing import price_digital_call, implied_vol_from_market_price
from arbitrage.volatility import CombinedVolEstimator
from arbitrage.binance_feed import BinanceFeed, BinancePerpFeed, fetch_klines
from arbitrage.polymarket_client import PolymarketClient, PolymarketBookPoller
from arbitrage.signal import SignalGenerator
from arbitrage.monitor import Monitor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("monitor")


def parse_expiry(expiry_str: str) -> float:
    """Parse expiry date string to Unix timestamp."""
    dt = datetime.strptime(expiry_str, "%Y-%m-%d").replace(
        hour=23, minute=59, second=59, tzinfo=timezone.utc
    )
    return dt.timestamp()


async def bootstrap_vol(vol_estimator: CombinedVolEstimator, symbol: str):
    """Bootstrap vol estimator with historical klines."""
    logger.info("Bootstrapping vol from historical 1m klines...")
    try:
        klines = await fetch_klines(symbol=symbol, interval="1m", limit=500)
        for k in klines:
            vol_estimator.update(k["close"], k["close_time"])

        vol = vol_estimator.get_current_vol()
        logger.info(f"Bootstrap complete: {len(klines)} candles, initial σ = {vol:.2%}" if vol else "Bootstrap failed")
        return vol
    except Exception as e:
        logger.error(f"Bootstrap failed: {e}")
        return None


async def run_monitor(
    strike: float,
    expiry_ts: float,
    token_id: str,
    symbol: str,
    poly_poll_interval: float,
):
    """Main monitoring loop."""

    # Initialize components
    vol_estimator = CombinedVolEstimator(ewma_decay=VOL_EWMA_LAMBDA)
    binance_feed = BinanceFeed(symbol.lower())
    poly_client = PolymarketClient()

    signal_gen = SignalGenerator(
        strike=strike,
        expiry_timestamp=expiry_ts,
        threshold=SPREAD_THRESHOLD,
        min_edge_after_costs=MIN_EDGE_AFTER_COSTS,
    )

    monitor = Monitor(signal_gen=signal_gen, log_interval=5.0, stats_interval=60.0)
    monitor.setup_logging()

    # Bootstrap vol
    initial_vol = await bootstrap_vol(vol_estimator, symbol.upper())
    if initial_vol is None:
        initial_vol = 0.60  # Fallback: 60% for BTC
        logger.warning(f"Using fallback vol: {initial_vol:.0%}")

    current_vol = initial_vol

    # Callbacks
    async def on_trade(trade):
        nonlocal current_vol
        est = vol_estimator.update(trade.price, trade.timestamp)
        if est:
            current_vol = est.annualized_vol

    binance_feed.on_trade = on_trade

    # Signal generation on each Polymarket book update
    async def on_poly_update(book):
        spot = binance_feed.last_price
        if spot is None:
            return

        signal = signal_gen.generate(spot, current_vol, book)

        # Log to CSV
        if signal_gen.spread_history:
            monitor.log_spread(signal_gen.spread_history[-1])

        if signal.type.value != "HOLD":
            monitor.log_signal(signal)

            # Also compute and display implied vol from Polymarket
            if book.mid is not None:
                T = signal_gen.time_to_expiry
                if T > 0:
                    impl_vol = implied_vol_from_market_price(book.mid, spot, strike, T)
                    if impl_vol:
                        logger.info(
                            f"Implied vol from Polymarket: {impl_vol:.1%} "
                            f"(model: {current_vol:.1%}, diff: {impl_vol - current_vol:+.1%})"
                        )

    # Start Polymarket poller
    poly_poller = None
    if token_id:
        poly_poller = PolymarketBookPoller(poly_client, token_id, poly_poll_interval)
        poly_poller.on_update = on_poly_update

    # Print startup info
    T = max(0, expiry_ts - time.time()) / (365.25 * 24 * 3600)
    fv = price_digital_call(100000, strike, T, current_vol)

    print("\n" + "=" * 70)
    print("  CRYPTO ARBITRAGE LATENCY MONITOR")
    print("=" * 70)
    print(f"  Strike:          {strike:,.0f}")
    print(f"  Expiry:          {datetime.fromtimestamp(expiry_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"  Time to expiry:  {T:.4f} years ({T*365:.1f} days)")
    print(f"  Initial vol:     {current_vol:.1%}")
    print(f"  Threshold:       {SPREAD_THRESHOLD:.1%} raw / {MIN_EDGE_AFTER_COSTS:.1%} net")
    print(f"  Symbol:          {symbol}")
    print(f"  Token ID:        {token_id or '(none — Polymarket disabled)'}")
    print(f"  Mode:            MONITOR ONLY (no trades)")
    print("=" * 70 + "\n")

    # Run all tasks concurrently
    tasks = [
        asyncio.create_task(binance_feed.start()),
        asyncio.create_task(monitor.run_display_loop()),
    ]

    if poly_poller:
        tasks.append(asyncio.create_task(poly_poller.start()))

    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        await binance_feed.stop()
        if poly_poller:
            await poly_poller.stop()
        await monitor.stop()
        await poly_client.close()
        logger.info("Monitor stopped.")


def main():
    parser = argparse.ArgumentParser(
        description="Crypto arbitrage latency monitor — observe spreads without trading"
    )
    parser.add_argument(
        "--strike", type=float, required=True,
        help="Strike price for the digital option (e.g., 100000)"
    )
    parser.add_argument(
        "--expiry", type=str, required=True,
        help="Expiry date YYYY-MM-DD (e.g., 2025-03-31)"
    )
    parser.add_argument(
        "--token-id", type=str, default="",
        help="Polymarket YES token ID. If omitted, only prices the digital from Binance spot."
    )
    parser.add_argument(
        "--symbol", type=str, default=DEFAULT_SYMBOL,
        help=f"Binance trading pair (default: {DEFAULT_SYMBOL})"
    )
    parser.add_argument(
        "--poll-interval", type=float, default=0.5,
        help="Polymarket orderbook polling interval in seconds (default: 0.5)"
    )

    args = parser.parse_args()
    expiry_ts = parse_expiry(args.expiry)

    asyncio.run(run_monitor(
        strike=args.strike,
        expiry_ts=expiry_ts,
        token_id=args.token_id,
        symbol=args.symbol,
        poly_poll_interval=args.poll_interval,
    ))


if __name__ == "__main__":
    main()
