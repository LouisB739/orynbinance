#!/usr/bin/env python3
"""
Live arbitrage mode — monitors AND trades.

ONLY run this after monitoring for 1-2 weeks and validating edge.

Usage:
    # Dry run (recommended first):
    python run_arbitrage.py --strike 100000 --expiry 2025-03-31 \
        --token-id <polymarket_yes_token_id> --dry-run

    # Live (with real execution):
    python run_arbitrage.py --strike 100000 --expiry 2025-03-31 \
        --token-id <polymarket_yes_token_id> --max-position 500
"""

import asyncio
import argparse
import logging
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, ".")

from config import (
    DEFAULT_SYMBOL, VOL_EWMA_LAMBDA,
    SPREAD_THRESHOLD, MIN_EDGE_AFTER_COSTS, MAX_POSITION_USD,
)
from arbitrage.pricing import price_digital_call
from arbitrage.volatility import CombinedVolEstimator
from arbitrage.binance_feed import BinanceFeed, BinancePerpFeed, fetch_klines
from arbitrage.polymarket_client import PolymarketClient, PolymarketBookPoller
from arbitrage.signal import SignalGenerator, SignalType
from arbitrage.executor import Executor
from arbitrage.monitor import Monitor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("arbitrage")


def parse_expiry(expiry_str: str) -> float:
    dt = datetime.strptime(expiry_str, "%Y-%m-%d").replace(
        hour=23, minute=59, second=59, tzinfo=timezone.utc
    )
    return dt.timestamp()


async def bootstrap_vol(vol_estimator: CombinedVolEstimator, symbol: str):
    logger.info("Bootstrapping vol from historical klines...")
    try:
        klines = await fetch_klines(symbol=symbol, interval="1m", limit=500)
        for k in klines:
            vol_estimator.update(k["close"], k["close_time"])

        vol = vol_estimator.get_current_vol()
        if vol:
            logger.info(f"Bootstrap complete: σ = {vol:.2%}")
        return vol
    except Exception as e:
        logger.error(f"Bootstrap failed: {e}")
        return None


async def run_arbitrage(
    strike: float,
    expiry_ts: float,
    token_id: str,
    symbol: str,
    poly_poll_interval: float,
    max_position: float,
    dry_run: bool,
    rehedge_interval: float,
):
    """Main arbitrage loop."""

    # Components
    vol_estimator = CombinedVolEstimator(ewma_decay=VOL_EWMA_LAMBDA)
    binance_feed = BinanceFeed(symbol.lower())
    perp_feed = BinancePerpFeed(symbol.lower())
    poly_client = PolymarketClient()

    signal_gen = SignalGenerator(
        strike=strike,
        expiry_timestamp=expiry_ts,
        threshold=SPREAD_THRESHOLD,
        min_edge_after_costs=MIN_EDGE_AFTER_COSTS,
    )

    executor = Executor(
        poly_client=poly_client,
        token_id=token_id,
        hedge_symbol=symbol.upper(),
        max_position_usd=max_position,
        dry_run=dry_run,
    )

    monitor = Monitor(
        signal_gen=signal_gen,
        executor=executor,
        log_interval=5.0,
        stats_interval=60.0,
    )
    monitor.setup_logging()

    # Bootstrap vol
    initial_vol = await bootstrap_vol(vol_estimator, symbol.upper())
    if initial_vol is None:
        initial_vol = 0.60
        logger.warning(f"Using fallback vol: {initial_vol:.0%}")

    current_vol = initial_vol

    # Binance trade callback — update vol
    async def on_trade(trade):
        nonlocal current_vol
        est = vol_estimator.update(trade.price, trade.timestamp)
        if est:
            current_vol = est.annualized_vol

    binance_feed.on_trade = on_trade

    # Polymarket book update — generate signal + execute
    async def on_poly_update(book):
        spot = binance_feed.last_price
        if spot is None:
            return

        signal = signal_gen.generate(spot, current_vol, book)

        # Log
        if signal_gen.spread_history:
            monitor.log_spread(signal_gen.spread_history[-1])

        if signal.type != SignalType.HOLD:
            monitor.log_signal(signal)

            # Execute
            result = await executor.execute_signal(signal)
            if result and result.success:
                logger.info(
                    f"FILLED: {result.side} {result.size:.1f} @ {result.price:.4f} "
                    f"on {result.venue} ({result.latency_ms:.0f}ms)"
                )

    poly_poller = PolymarketBookPoller(poly_client, token_id, poly_poll_interval)
    poly_poller.on_update = on_poly_update

    # Periodic rehedge task
    async def rehedge_loop():
        while True:
            await asyncio.sleep(rehedge_interval)
            spot = binance_feed.last_price
            if spot and not executor.position.is_flat:
                T = signal_gen.time_to_expiry
                await executor.check_and_rehedge(spot, current_vol, strike, T)

    # Startup info
    T = max(0, expiry_ts - time.time()) / (365.25 * 24 * 3600)
    mode = "DRY RUN" if dry_run else "LIVE TRADING"

    print("\n" + "=" * 70)
    print(f"  CRYPTO ARBITRAGE LATENCY — {mode}")
    print("=" * 70)
    print(f"  Strike:          {strike:,.0f}")
    print(f"  Expiry:          {datetime.fromtimestamp(expiry_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"  Time to expiry:  {T:.4f} years ({T*365:.1f} days)")
    print(f"  Initial vol:     {current_vol:.1%}")
    print(f"  Max position:    ${max_position:,.0f}")
    print(f"  Threshold:       {SPREAD_THRESHOLD:.1%} raw / {MIN_EDGE_AFTER_COSTS:.1%} net")
    print(f"  Symbol:          {symbol}")
    print(f"  Token ID:        {token_id}")
    print(f"  Rehedge every:   {rehedge_interval}s")
    if dry_run:
        print(f"\n  ⚠ DRY RUN — orders will NOT be sent")
    print("=" * 70 + "\n")

    # Run all concurrent tasks
    tasks = [
        asyncio.create_task(binance_feed.start()),
        asyncio.create_task(perp_feed.start()),
        asyncio.create_task(poly_poller.start()),
        asyncio.create_task(monitor.run_display_loop()),
        asyncio.create_task(rehedge_loop()),
    ]

    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        await binance_feed.stop()
        await perp_feed.stop()
        await poly_poller.stop()
        await monitor.stop()
        await poly_client.close()

        # Final position report
        if not executor.position.is_flat:
            pos = executor.get_position_summary()
            print("\n  FINAL POSITION (may need manual closing):")
            print(f"  Poly: {pos['poly_side']} {pos['poly_shares']:.1f} shares")
            print(f"  Hedge: {pos['hedge_side']} {pos['hedge_qty_btc']:.4f} BTC")
            print(f"  Realized PnL: ${pos['realized_pnl']:+.2f}")

        logger.info("Arbitrage stopped.")


def main():
    parser = argparse.ArgumentParser(
        description="Crypto arbitrage latency — live trading mode"
    )
    parser.add_argument("--strike", type=float, required=True)
    parser.add_argument("--expiry", type=str, required=True, help="YYYY-MM-DD")
    parser.add_argument("--token-id", type=str, required=True, help="Polymarket YES token ID")
    parser.add_argument("--symbol", type=str, default=DEFAULT_SYMBOL)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    parser.add_argument("--max-position", type=float, default=MAX_POSITION_USD)
    parser.add_argument("--rehedge-interval", type=float, default=30.0,
                        help="Seconds between rehedge checks (default: 30)")
    parser.add_argument("--dry-run", action="store_true", default=False,
                        help="Simulate trades without execution")

    args = parser.parse_args()
    expiry_ts = parse_expiry(args.expiry)

    asyncio.run(run_arbitrage(
        strike=args.strike,
        expiry_ts=expiry_ts,
        token_id=args.token_id,
        symbol=args.symbol,
        poly_poll_interval=args.poll_interval,
        max_position=args.max_position,
        dry_run=args.dry_run,
        rehedge_interval=args.rehedge_interval,
    ))


if __name__ == "__main__":
    main()
