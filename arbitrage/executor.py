"""
Trade execution and delta hedging.

Handles:
1. Polymarket order execution (buy/sell binary tokens)
2. Binance perp hedge execution (delta-neutralize)
3. Position tracking
4. Rehedging logic when delta drifts beyond threshold
"""

import asyncio
import time
import logging
import hashlib
import hmac
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlencode

import aiohttp

from arbitrage.signal import Signal, SignalType
from arbitrage.pricing import price_digital_call, compute_hedge_ratio
from arbitrage.polymarket_client import PolymarketClient
from config import (
    BINANCE_REST_URL,
    BINANCE_API_KEY,
    BINANCE_SECRET_KEY,
    MAX_POSITION_USD,
    HEDGE_DELTA_THRESHOLD,
)

logger = logging.getLogger(__name__)


@dataclass
class Position:
    """Tracks current position across both legs."""
    # Polymarket leg
    poly_token_id: str = ""
    poly_side: str = ""           # "LONG" or "SHORT" (YES tokens)
    poly_shares: float = 0.0
    poly_avg_entry: float = 0.0
    poly_notional_usd: float = 0.0

    # Binance hedge leg
    hedge_symbol: str = "BTCUSDT"
    hedge_side: str = ""          # "LONG" or "SHORT"
    hedge_size_usd: float = 0.0
    hedge_qty: float = 0.0       # In BTC

    # Tracking
    realized_pnl: float = 0.0
    n_trades: int = 0
    last_hedge_time: float = 0.0
    last_hedge_delta: float = 0.0

    @property
    def is_flat(self) -> bool:
        return self.poly_shares == 0.0

    @property
    def net_delta_usd(self) -> float:
        """Net dollar delta across both legs."""
        poly_delta = self.poly_notional_usd * self.last_hedge_delta
        if self.poly_side == "SHORT":
            poly_delta = -poly_delta

        hedge_delta = self.hedge_size_usd
        if self.hedge_side == "SHORT":
            hedge_delta = -hedge_delta

        return poly_delta + hedge_delta


@dataclass
class ExecutionResult:
    """Result of a trade execution."""
    success: bool
    side: str
    size: float
    price: float
    venue: str
    order_id: str = ""
    error: str = ""
    latency_ms: float = 0.0


class Executor:
    """
    Executes trades on Polymarket and hedges on Binance.

    The execution flow:
    1. Signal comes in (BUY or SELL)
    2. Execute on Polymarket (the slow leg — where the edge is)
    3. Immediately hedge on Binance perps (the fast leg — reliable fill)
    4. Monitor delta and rehedge as needed
    """

    def __init__(
        self,
        poly_client: PolymarketClient,
        token_id: str,
        hedge_symbol: str = "BTCUSDT",
        max_position_usd: float = MAX_POSITION_USD,
        dry_run: bool = True,
    ):
        self.poly_client = poly_client
        self.token_id = token_id
        self.hedge_symbol = hedge_symbol
        self.max_position_usd = max_position_usd
        self.dry_run = dry_run

        self.position = Position(poly_token_id=token_id, hedge_symbol=hedge_symbol)

        # Execution stats
        self.total_executions = 0
        self.failed_executions = 0
        self.total_latency_ms = 0.0

    async def execute_signal(self, signal: Signal) -> Optional[ExecutionResult]:
        """
        Execute a trading signal.

        Parameters
        ----------
        signal : Signal
            The signal to execute.

        Returns
        -------
        ExecutionResult or None
            Execution result, or None if signal is HOLD.
        """
        if signal.type == SignalType.HOLD:
            return None

        # Check position limits
        if not self.position.is_flat:
            current_exposure = abs(self.position.poly_notional_usd)
            if current_exposure >= self.max_position_usd:
                logger.warning(
                    f"Position limit reached ({current_exposure:.0f} USD). Skipping signal."
                )
                return None

        # Determine execution parameters
        if signal.type == SignalType.BUY:
            poly_side = "BUY"
            poly_price = signal.poly_best_ask
            hedge_side = "SELL"  # Short perp to delta-hedge
        else:
            poly_side = "SELL"
            poly_price = signal.poly_best_bid
            hedge_side = "BUY"  # Long perp to delta-hedge

        if poly_price is None:
            logger.warning("No price available on Polymarket. Skipping.")
            return None

        # Size: in number of shares (each share pays $1 at expiry)
        remaining_capacity = self.max_position_usd - abs(self.position.poly_notional_usd)
        trade_size_usd = min(remaining_capacity, 100)  # Conservative: $100 per trade
        n_shares = trade_size_usd / poly_price

        logger.info(
            f"EXECUTING: {poly_side} {n_shares:.1f} shares @ {poly_price:.4f} "
            f"on Polymarket | Hedge: {hedge_side} perp"
        )

        if self.dry_run:
            logger.info("[DRY RUN] Order not sent.")
            result = ExecutionResult(
                success=True,
                side=poly_side,
                size=n_shares,
                price=poly_price,
                venue="polymarket",
                order_id="DRY_RUN",
                latency_ms=0.0,
            )
            self._update_position(signal, poly_side, n_shares, poly_price)
            return result

        # Execute on Polymarket
        start_time = time.time()
        poly_result = await self.poly_client.place_order(
            token_id=self.token_id,
            side=poly_side,
            price=poly_price,
            size=n_shares,
        )
        poly_latency = (time.time() - start_time) * 1000

        if poly_result is None:
            self.failed_executions += 1
            return ExecutionResult(
                success=False, side=poly_side, size=n_shares, price=poly_price,
                venue="polymarket", error="Order placement failed",
                latency_ms=poly_latency,
            )

        # Execute hedge on Binance
        hedge_size = compute_hedge_ratio(
            signal.spot_price, signal.strike, signal.time_to_expiry,
            signal.sigma, trade_size_usd,
        )

        if abs(hedge_size) > 10:  # Only hedge if > $10
            await self._execute_binance_hedge(hedge_side, hedge_size, signal.spot_price)

        # Update position
        self._update_position(signal, poly_side, n_shares, poly_price)

        self.total_executions += 1
        self.total_latency_ms += poly_latency

        return ExecutionResult(
            success=True,
            side=poly_side,
            size=n_shares,
            price=poly_price,
            venue="polymarket",
            order_id=poly_result.get("orderID", ""),
            latency_ms=poly_latency,
        )

    def _update_position(
        self, signal: Signal, side: str, shares: float, price: float
    ):
        """Update internal position tracker."""
        pos = self.position

        if side == "BUY":
            if pos.poly_side == "SHORT" and pos.poly_shares > 0:
                # Closing short
                close_shares = min(shares, pos.poly_shares)
                pnl = close_shares * (pos.poly_avg_entry - price)
                pos.realized_pnl += pnl
                pos.poly_shares -= close_shares
                if pos.poly_shares <= 0:
                    pos.poly_side = ""
                    pos.poly_shares = 0
                    pos.poly_avg_entry = 0
                    pos.poly_notional_usd = 0
            else:
                # Opening or adding to long
                total_cost = pos.poly_shares * pos.poly_avg_entry + shares * price
                pos.poly_shares += shares
                pos.poly_avg_entry = total_cost / pos.poly_shares if pos.poly_shares > 0 else 0
                pos.poly_side = "LONG"
                pos.poly_notional_usd = pos.poly_shares * pos.poly_avg_entry

        elif side == "SELL":
            if pos.poly_side == "LONG" and pos.poly_shares > 0:
                # Closing long
                close_shares = min(shares, pos.poly_shares)
                pnl = close_shares * (price - pos.poly_avg_entry)
                pos.realized_pnl += pnl
                pos.poly_shares -= close_shares
                if pos.poly_shares <= 0:
                    pos.poly_side = ""
                    pos.poly_shares = 0
                    pos.poly_avg_entry = 0
                    pos.poly_notional_usd = 0
            else:
                total_cost = pos.poly_shares * pos.poly_avg_entry + shares * price
                pos.poly_shares += shares
                pos.poly_avg_entry = total_cost / pos.poly_shares if pos.poly_shares > 0 else 0
                pos.poly_side = "SHORT"
                pos.poly_notional_usd = pos.poly_shares * pos.poly_avg_entry

        pos.n_trades += 1
        pos.last_hedge_delta = signal.delta
        pos.last_hedge_time = time.time()

    async def _execute_binance_hedge(
        self, side: str, size_usd: float, current_price: float
    ):
        """Place a market order on Binance Futures for hedging."""
        qty_btc = abs(size_usd) / current_price
        # Round to Binance precision (3 decimals for BTCUSDT)
        qty_btc = round(qty_btc, 3)

        if qty_btc < 0.001:
            logger.info(f"Hedge too small ({qty_btc} BTC). Skipping.")
            return

        binance_side = "SELL" if side == "SELL" else "BUY"

        logger.info(f"HEDGE: {binance_side} {qty_btc} BTC perp @ market")

        if self.dry_run:
            logger.info("[DRY RUN] Binance hedge not sent.")
            if binance_side == "SELL":
                self.position.hedge_side = "SHORT"
            else:
                self.position.hedge_side = "LONG"
            self.position.hedge_size_usd += abs(size_usd)
            self.position.hedge_qty += qty_btc
            return

        # Binance Futures market order
        timestamp = int(time.time() * 1000)
        params = {
            "symbol": self.hedge_symbol,
            "side": binance_side,
            "type": "MARKET",
            "quantity": str(qty_btc),
            "timestamp": str(timestamp),
        }

        query_string = urlencode(params)
        signature = hmac.new(
            BINANCE_SECRET_KEY.encode(), query_string.encode(), hashlib.sha256
        ).hexdigest()
        params["signature"] = signature

        url = f"https://fapi.binance.com/fapi/v1/order"
        headers = {"X-MBX-APIKEY": BINANCE_API_KEY}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, params=params, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        logger.info(f"Binance hedge filled: {data.get('orderId')}")
                        if binance_side == "SELL":
                            self.position.hedge_side = "SHORT"
                        else:
                            self.position.hedge_side = "LONG"
                        self.position.hedge_size_usd += abs(size_usd)
                        self.position.hedge_qty += qty_btc
                    else:
                        error = await resp.text()
                        logger.error(f"Binance hedge failed ({resp.status}): {error}")
        except Exception as e:
            logger.error(f"Binance hedge execution error: {e}")

    async def check_and_rehedge(
        self,
        spot_price: float,
        sigma: float,
        strike: float,
        time_to_expiry: float,
    ):
        """
        Check if delta has drifted enough to warrant rehedging.

        Called periodically to maintain delta neutrality.
        """
        if self.position.is_flat:
            return

        # Current delta
        current_pricing = price_digital_call(spot_price, strike, time_to_expiry, sigma)
        current_delta = current_pricing.delta

        # Delta drift
        drift = abs(current_delta - self.position.last_hedge_delta)

        if drift > HEDGE_DELTA_THRESHOLD:
            logger.info(
                f"REHEDGE: delta drifted {drift:.4f} "
                f"(was {self.position.last_hedge_delta:.4f}, "
                f"now {current_delta:.4f})"
            )

            # Compute new hedge
            new_hedge = compute_hedge_ratio(
                spot_price, strike, time_to_expiry, sigma,
                self.position.poly_notional_usd,
            )
            old_hedge = self.position.hedge_size_usd
            adjustment = new_hedge - old_hedge

            if abs(adjustment) > 10:
                side = "SELL" if adjustment > 0 else "BUY"
                await self._execute_binance_hedge(side, abs(adjustment), spot_price)

            self.position.last_hedge_delta = current_delta
            self.position.last_hedge_time = time.time()

    def get_position_summary(self) -> dict:
        """Return current position state for monitoring."""
        pos = self.position
        return {
            "poly_side": pos.poly_side,
            "poly_shares": pos.poly_shares,
            "poly_avg_entry": pos.poly_avg_entry,
            "poly_notional": pos.poly_notional_usd,
            "hedge_side": pos.hedge_side,
            "hedge_size_usd": pos.hedge_size_usd,
            "hedge_qty_btc": pos.hedge_qty,
            "net_delta_usd": pos.net_delta_usd,
            "realized_pnl": pos.realized_pnl,
            "n_trades": pos.n_trades,
            "total_executions": self.total_executions,
            "failed_executions": self.failed_executions,
            "avg_latency_ms": (
                self.total_latency_ms / self.total_executions
                if self.total_executions > 0 else 0
            ),
        }
