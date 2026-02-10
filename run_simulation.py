#!/usr/bin/env python3
"""
Local simulation to validate the full pipeline without network access.

Generates synthetic BTC price data (GBM) and fake Polymarket orderbooks
with configurable latency, then runs the entire system end-to-end.
"""

import asyncio
import sys
import time
import math
import random
import logging
from datetime import datetime, timezone

sys.path.insert(0, ".")

from arbitrage.pricing import price_digital_call, implied_vol_from_market_price
from arbitrage.volatility import CombinedVolEstimator
from arbitrage.polymarket_client import PolymarketOrderBook, OrderBookLevel
from arbitrage.signal import SignalGenerator, SignalType
from arbitrage.executor import Executor, Position
from arbitrage.monitor import Monitor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("simulation")


class SyntheticPriceGenerator:
    """
    Generates BTC prices via Geometric Brownian Motion.

    dS = μ*S*dt + σ*S*dW
    """

    def __init__(self, S0: float = 97000, mu: float = 0.0, sigma: float = 0.60, dt: float = 1.0):
        self.price = S0
        self.mu = mu
        self.sigma = sigma
        self.dt = dt / (365.25 * 24 * 3600)  # dt in seconds → years

    def next(self) -> float:
        dW = random.gauss(0, 1) * math.sqrt(self.dt)
        self.price *= math.exp((self.mu - 0.5 * self.sigma**2) * self.dt + self.sigma * dW)
        return self.price


class SyntheticPolymarketBook:
    """
    Generates a fake Polymarket orderbook that lags the fair value.

    Simulates:
    - Structural latency (book updates lag by N seconds)
    - Wide spread (2-5%)
    - Occasional mispricing (where the edge lives)
    """

    def __init__(self, spread: float = 0.03, latency_seconds: float = 2.0, noise: float = 0.02):
        self.spread = spread
        self.latency_seconds = latency_seconds
        self.noise = noise
        self._price_history: list[tuple[float, float]] = []  # (timestamp, fair_value)

    def record_fair_value(self, fair_value: float, timestamp: float):
        """Record the current fair value (will be used with delay)."""
        self._price_history.append((timestamp, fair_value))
        # Keep only recent history
        if len(self._price_history) > 1000:
            self._price_history = self._price_history[-500:]

    def get_book(self, current_time: float) -> PolymarketOrderBook:
        """
        Generate an orderbook that reflects the fair value from N seconds ago,
        plus random noise and spread.
        """
        # Find the fair value from `latency_seconds` ago
        target_time = current_time - self.latency_seconds
        lagged_fv = None

        for ts, fv in reversed(self._price_history):
            if ts <= target_time:
                lagged_fv = fv
                break

        if lagged_fv is None and self._price_history:
            lagged_fv = self._price_history[0][1]

        if lagged_fv is None:
            return PolymarketOrderBook(market_id="SIM", timestamp=current_time)

        # Add noise
        noisy_mid = lagged_fv + random.gauss(0, self.noise)
        noisy_mid = max(0.01, min(0.99, noisy_mid))

        half_spread = self.spread / 2

        bid = round(max(0.01, noisy_mid - half_spread), 4)
        ask = round(min(0.99, noisy_mid + half_spread), 4)

        return PolymarketOrderBook(
            market_id="SIM",
            bids=[OrderBookLevel(price=bid, size=random.uniform(50, 500))],
            asks=[OrderBookLevel(price=ask, size=random.uniform(50, 500))],
            timestamp=current_time,
        )


def run_simulation():
    """Run the full pipeline with synthetic data."""

    # Parameters
    S0 = 97000.0
    strike = 100000.0
    true_vol = 0.60
    expiry_days = 50
    expiry_ts = time.time() + expiry_days * 24 * 3600
    n_steps = 2000           # Number of 1-second ticks to simulate
    poly_latency = 2.0       # Polymarket lags by 2 seconds
    poly_spread = 0.03       # 3% bid-ask on Polymarket
    poly_noise = 0.015       # Random noise in Polymarket pricing

    tick_interval = 5.0          # Seconds between ticks (more realistic)
    warmup_ticks = 500           # Vol estimator warmup before main loop

    # Components
    price_gen = SyntheticPriceGenerator(S0=S0, sigma=true_vol, dt=tick_interval)
    vol_estimator = CombinedVolEstimator()
    poly_book_gen = SyntheticPolymarketBook(
        spread=poly_spread, latency_seconds=poly_latency, noise=poly_noise
    )

    signal_gen = SignalGenerator(
        strike=strike,
        expiry_timestamp=expiry_ts,
        threshold=0.03,
        min_edge_after_costs=0.01,
        poly_fee_rate=0.02,
    )

    # Warm up vol estimator with synthetic history
    warmup_gen = SyntheticPriceGenerator(S0=S0 * 0.99, sigma=true_vol, dt=tick_interval)
    warmup_start = time.time() - (warmup_ticks + n_steps) * tick_interval
    for i in range(warmup_ticks):
        wp = warmup_gen.next()
        wt = warmup_start + i * tick_interval
        vol_estimator.update(wp, wt)

    warmup_vol = vol_estimator.get_current_vol()

    # Startup
    T = expiry_days / 365.25
    initial_fv = price_digital_call(S0, strike, T, true_vol)

    print("\n" + "=" * 70)
    print("  SIMULATION MODE — Synthetic GBM + Lagged Polymarket Book")
    print("=" * 70)
    print(f"  Initial price:   {S0:,.0f}")
    print(f"  Strike:          {strike:,.0f}")
    print(f"  True vol:        {true_vol:.0%}")
    print(f"  Expiry:          {expiry_days} days")
    print(f"  Initial FV:      {initial_fv.fair_value:.4f}")
    print(f"  Initial delta:   {initial_fv.delta:.6f}")
    print(f"  Poly latency:    {poly_latency}s")
    print(f"  Poly spread:     {poly_spread:.0%}")
    print(f"  Tick interval:   {tick_interval}s")
    print(f"  Warmup vol:      {warmup_vol:.1%}" if warmup_vol else "  Warmup vol:      N/A")
    print(f"  Simulating:      {n_steps} ticks ({tick_interval}s each)")
    print("=" * 70 + "\n")

    # Simulation loop
    wall_clock_start = time.time()
    start_sim = warmup_start + warmup_ticks * tick_interval
    signals_log = []
    vol_ready = warmup_vol is not None
    sigma = warmup_vol or true_vol

    for step in range(n_steps):
        t = start_sim + step * tick_interval  # Simulated timestamp

        # Generate new price
        spot = price_gen.next()

        # Update vol estimator
        est = vol_estimator.update(spot, t)
        if est:
            vol_ready = True
            sigma = est.annualized_vol

        # Compute fair value and record for Polymarket lag
        T_remaining = max(0, expiry_ts - t) / (365.25 * 24 * 3600)
        fv = price_digital_call(spot, strike, T_remaining, sigma)
        poly_book_gen.record_fair_value(fv.fair_value, t)

        # Get lagged Polymarket book
        book = poly_book_gen.get_book(t)

        # Generate signal
        signal = signal_gen.generate(spot, sigma, book)

        if signal.type != SignalType.HOLD:
            signals_log.append(signal)

        # Print periodic updates
        if step % 200 == 0:
            mid = book.mid
            spread_str = f"{fv.fair_value - mid:+.4f}" if mid else "N/A"
            print(
                f"  t={step:>5d} | BTC={spot:>10,.1f} | "
                f"FV={fv.fair_value:.4f} | PM_mid={mid or 0:.4f} | "
                f"Δ(FV-PM)={spread_str} | σ={sigma:.1%} | "
                f"signals={signal_gen.total_signals}"
            )

    # Results
    elapsed = time.time() - wall_clock_start
    stats = signal_gen.get_spread_stats(lookback_seconds=n_steps * tick_interval + 1)

    print("\n" + "=" * 70)
    print("  SIMULATION RESULTS")
    print("=" * 70)
    print(f"  Ticks simulated:     {n_steps}")
    print(f"  Elapsed (real):      {elapsed:.1f}s")
    print(f"  Final BTC price:     {price_gen.price:,.1f}")

    final_fv = price_digital_call(price_gen.price, strike, T, sigma)
    print(f"  Final fair value:    {final_fv.fair_value:.4f}")

    est_vol = vol_estimator.get_current_vol()
    if est_vol:
        print(f"  Estimated vol:       {est_vol:.1%} (true: {true_vol:.0%})")

    print(f"\n  SIGNALS")
    print(f"  Total:               {signal_gen.total_signals}")
    print(f"  Buy signals:         {signal_gen.buy_signals}")
    print(f"  Sell signals:        {signal_gen.sell_signals}")

    if stats.get("edge_buy_mean"):
        print(f"  Avg buy edge:        {stats['edge_buy_mean']:+.4f}")
        print(f"  Max buy edge:        {stats['edge_buy_max']:+.4f}")
    if stats.get("edge_sell_mean"):
        print(f"  Avg sell edge:       {stats['edge_sell_mean']:+.4f}")
        print(f"  Max sell edge:       {stats['edge_sell_max']:+.4f}")

    if stats.get("spread_to_mid_mean") is not None:
        print(f"\n  SPREAD STATS")
        print(f"  Mean spread to mid:  {stats['spread_to_mid_mean']:+.4f}")
        print(f"  Std spread to mid:   {stats['spread_to_mid_std']:.4f}")
        print(f"  Range:               [{stats['spread_to_mid_min']:+.4f}, {stats['spread_to_mid_max']:+.4f}]")

    # Show some example signals
    if signals_log:
        print(f"\n  SAMPLE SIGNALS (first 10):")
        print(f"  {'Type':<6} {'Spot':>10} {'FV':>8} {'PM Ask':>8} {'PM Bid':>8} {'Edge':>8}")
        print(f"  {'-'*6} {'-'*10} {'-'*8} {'-'*8} {'-'*8} {'-'*8}")
        for sig in signals_log[:10]:
            ask_str = f"{sig.poly_best_ask:.4f}" if sig.poly_best_ask else "N/A"
            bid_str = f"{sig.poly_best_bid:.4f}" if sig.poly_best_bid else "N/A"
            print(
                f"  {sig.type.value:<6} {sig.spot_price:>10,.1f} "
                f"{sig.fair_value:>8.4f} {ask_str:>8} {bid_str:>8} "
                f"{sig.edge_pct:>+8.4f}"
            )

    # Theoretical PnL estimate
    if signals_log:
        total_edge = sum(s.edge_pct for s in signals_log)
        avg_edge = total_edge / len(signals_log)
        # Assume $100 per trade, net of 2% roundtrip costs
        net_per_trade = (avg_edge - 0.02) * 100
        total_theoretical = net_per_trade * len(signals_log)
        print(f"\n  THEORETICAL PnL (assuming $100/trade)")
        print(f"  Avg edge per signal: {avg_edge:.2%}")
        print(f"  Avg net per trade:   ${net_per_trade:+.2f}")
        print(f"  Total ({len(signals_log)} trades):   ${total_theoretical:+.2f}")

    print("=" * 70 + "\n")


if __name__ == "__main__":
    run_simulation()
