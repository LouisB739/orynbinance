"""
Real-time monitoring dashboard for the arbitrage system.

Outputs to terminal with periodic spread stats, position info,
and signal log. Also writes CSV logs for offline analysis.
"""

import asyncio
import time
import csv
import os
import logging
from datetime import datetime, timezone
from typing import Optional
from pathlib import Path

from arbitrage.signal import SignalGenerator, Signal, SignalType, SpreadSnapshot
from arbitrage.executor import Executor
from arbitrage.volatility import VolEstimate

logger = logging.getLogger(__name__)

# Log directory
LOG_DIR = Path("logs")


class Monitor:
    """
    Real-time monitoring and logging for the arbitrage system.

    Provides:
    1. Terminal output with spread/position updates
    2. CSV logging of every spread observation
    3. Signal log with execution details
    4. Periodic stats summary
    """

    def __init__(
        self,
        signal_gen: SignalGenerator,
        executor: Optional[Executor] = None,
        log_interval: float = 5.0,
        stats_interval: float = 60.0,
    ):
        self.signal_gen = signal_gen
        self.executor = executor
        self.log_interval = log_interval
        self.stats_interval = stats_interval

        self._running = False
        self._spread_csv: Optional[csv.writer] = None
        self._spread_file = None
        self._signal_csv: Optional[csv.writer] = None
        self._signal_file = None
        self._start_time: float = 0

    def setup_logging(self):
        """Initialize CSV log files."""
        LOG_DIR.mkdir(exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Spread log
        spread_path = LOG_DIR / f"spreads_{timestamp}.csv"
        self._spread_file = open(spread_path, "w", newline="")
        self._spread_csv = csv.writer(self._spread_file)
        self._spread_csv.writerow([
            "timestamp", "spot_price", "fair_value", "poly_mid",
            "poly_bid", "poly_ask", "spread_to_mid", "spread_to_ask",
            "spread_to_bid", "sigma",
        ])

        # Signal log
        signal_path = LOG_DIR / f"signals_{timestamp}.csv"
        self._signal_file = open(signal_path, "w", newline="")
        self._signal_csv = csv.writer(self._signal_file)
        self._signal_csv.writerow([
            "timestamp", "type", "spot_price", "fair_value",
            "poly_bid", "poly_ask", "edge_pct", "delta",
            "sigma", "strike", "time_to_expiry",
        ])

        logger.info(f"Logging spreads to {spread_path}")
        logger.info(f"Logging signals to {signal_path}")

    def log_spread(self, snapshot: SpreadSnapshot):
        """Write a spread observation to CSV."""
        if self._spread_csv:
            self._spread_csv.writerow([
                f"{snapshot.timestamp:.3f}",
                f"{snapshot.spot_price:.2f}",
                f"{snapshot.fair_value:.6f}",
                f"{snapshot.poly_mid:.6f}" if snapshot.poly_mid else "",
                f"{snapshot.poly_bid:.6f}" if snapshot.poly_bid else "",
                f"{snapshot.poly_ask:.6f}" if snapshot.poly_ask else "",
                f"{snapshot.spread_to_mid:.6f}" if snapshot.spread_to_mid else "",
                f"{snapshot.spread_to_ask:.6f}" if snapshot.spread_to_ask else "",
                f"{snapshot.spread_to_bid:.6f}" if snapshot.spread_to_bid else "",
                f"{snapshot.sigma:.6f}",
            ])
            self._spread_file.flush()

    def log_signal(self, signal: Signal):
        """Write a signal to CSV."""
        if self._signal_csv:
            self._signal_csv.writerow([
                f"{signal.timestamp:.3f}",
                signal.type.value,
                f"{signal.spot_price:.2f}",
                f"{signal.fair_value:.6f}",
                f"{signal.poly_best_bid:.6f}" if signal.poly_best_bid else "",
                f"{signal.poly_best_ask:.6f}" if signal.poly_best_ask else "",
                f"{signal.edge_pct:.6f}",
                f"{signal.delta:.8f}",
                f"{signal.sigma:.6f}",
                f"{signal.strike:.2f}",
                f"{signal.time_to_expiry:.8f}",
            ])
            self._signal_file.flush()

    async def run_display_loop(self):
        """Periodic terminal output of system state."""
        self._running = True
        self._start_time = time.time()
        last_stats_time = time.time()

        while self._running:
            await asyncio.sleep(self.log_interval)

            # Compact status line
            self._print_status_line()

            # Periodic detailed stats
            if time.time() - last_stats_time > self.stats_interval:
                self._print_stats()
                last_stats_time = time.time()

    def _print_status_line(self):
        """Print a compact one-line status update."""
        history = self.signal_gen.spread_history
        if not history:
            return

        latest = history[-1]
        uptime = time.time() - self._start_time

        parts = [
            f"[{datetime.now().strftime('%H:%M:%S')}]",
            f"BTC={latest.spot_price:,.0f}",
            f"FV={latest.fair_value:.4f}",
        ]

        if latest.poly_mid is not None:
            parts.append(f"PM={latest.poly_mid:.4f}")
        if latest.spread_to_mid is not None:
            parts.append(f"Δ={latest.spread_to_mid:+.4f}")

        parts.append(f"σ={latest.sigma:.1%}")
        parts.append(f"sigs={self.signal_gen.total_signals}")

        if self.executor:
            pos = self.executor.get_position_summary()
            if pos["poly_shares"] > 0:
                parts.append(f"pos={pos['poly_side']}{pos['poly_shares']:.0f}")
                parts.append(f"pnl={pos['realized_pnl']:+.2f}")

        parts.append(f"up={uptime:.0f}s")

        print(" | ".join(parts))

    def _print_stats(self):
        """Print detailed statistics summary."""
        stats = self.signal_gen.get_spread_stats(lookback_seconds=300)

        print("\n" + "=" * 70)
        print(f"  SPREAD STATS (last 5 min) — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("=" * 70)
        print(f"  Observations:     {stats.get('n_observations', 0)}")

        if "spread_to_mid_mean" in stats:
            print(f"  Spread to mid:    mean={stats['spread_to_mid_mean']:+.4f}  "
                  f"std={stats['spread_to_mid_std']:.4f}  "
                  f"[{stats['spread_to_mid_min']:+.4f}, {stats['spread_to_mid_max']:+.4f}]")

        if "edge_buy_mean" in stats:
            print(f"  Buy edge:         mean={stats['edge_buy_mean']:+.4f}  "
                  f"max={stats['edge_buy_max']:+.4f}  "
                  f"opportunities={stats.get('buy_opportunities', 0)}")

        if "edge_sell_mean" in stats:
            print(f"  Sell edge:        mean={stats['edge_sell_mean']:+.4f}  "
                  f"max={stats['edge_sell_max']:+.4f}  "
                  f"opportunities={stats.get('sell_opportunities', 0)}")

        print(f"  Total signals:    {stats.get('total_signals', 0)} "
              f"(buy={stats.get('buy_signals', 0)}, sell={stats.get('sell_signals', 0)})")

        if self.executor:
            pos = self.executor.get_position_summary()
            print(f"\n  POSITION")
            print(f"  Poly:             {pos['poly_side']} {pos['poly_shares']:.1f} shares "
                  f"@ {pos['poly_avg_entry']:.4f} (${pos['poly_notional']:.2f})")
            print(f"  Hedge:            {pos['hedge_side']} {pos['hedge_qty_btc']:.4f} BTC "
                  f"(${pos['hedge_size_usd']:.2f})")
            print(f"  Net delta:        ${pos['net_delta_usd']:.2f}")
            print(f"  Realized PnL:     ${pos['realized_pnl']:+.2f}")
            print(f"  Trades:           {pos['n_trades']} "
                  f"(failed={pos['failed_executions']})")
            if pos["avg_latency_ms"] > 0:
                print(f"  Avg latency:      {pos['avg_latency_ms']:.0f}ms")

        print("=" * 70 + "\n")

    async def stop(self):
        self._running = False
        if self._spread_file:
            self._spread_file.close()
        if self._signal_file:
            self._signal_file.close()
