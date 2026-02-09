"""
Signal generator: detects exploitable spread between fair value and Polymarket price.

Core logic:
1. Compute fair value of digital option from spot price + vol
2. Compare to Polymarket best bid/ask
3. Generate BUY/SELL/HOLD signal when spread exceeds threshold
4. Track signal quality metrics for monitoring
"""

import time
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional
from collections import deque

from arbitrage.pricing import price_digital_call, DigitalPriceResult
from arbitrage.polymarket_client import PolymarketOrderBook

logger = logging.getLogger(__name__)


class SignalType(Enum):
    BUY = "BUY"       # Polymarket underpriced → buy on Poly
    SELL = "SELL"      # Polymarket overpriced → sell on Poly
    HOLD = "HOLD"      # No actionable spread


@dataclass
class Signal:
    """An actionable trading signal."""
    type: SignalType
    timestamp: float

    # Prices
    spot_price: float
    fair_value: float
    poly_best_bid: Optional[float]
    poly_best_ask: Optional[float]
    poly_mid: Optional[float]

    # Edge
    edge_vs_ask: Optional[float]   # fair_value - best_ask (positive = buy signal)
    edge_vs_bid: Optional[float]   # best_bid - fair_value (positive = sell signal)
    edge_pct: float                # Best edge as percentage

    # Greeks at signal time
    delta: float
    gamma: float
    vega: float

    # Market microstructure
    poly_spread: Optional[float]
    poly_bid_size: Optional[float]
    poly_ask_size: Optional[float]

    # Vol used
    sigma: float
    strike: float
    time_to_expiry: float


@dataclass
class SpreadSnapshot:
    """Point-in-time spread observation for monitoring."""
    timestamp: float
    spot_price: float
    fair_value: float
    poly_mid: Optional[float]
    poly_bid: Optional[float]
    poly_ask: Optional[float]
    spread_to_mid: Optional[float]
    spread_to_ask: Optional[float]
    spread_to_bid: Optional[float]
    sigma: float


class SignalGenerator:
    """
    Generates trading signals by comparing digital option fair value
    to Polymarket orderbook prices.

    The key insight: Polymarket prices react slowly (~200-500ms) to
    spot movements due to on-chain settlement on Polygon. When we detect
    a move on Binance, we can act on Polymarket before the book adjusts.
    """

    def __init__(
        self,
        strike: float,
        expiry_timestamp: float,
        threshold: float = 0.03,
        min_edge_after_costs: float = 0.01,
        poly_fee_rate: float = 0.02,    # ~2% roundtrip on Polymarket
        max_history: int = 50000,
    ):
        """
        Parameters
        ----------
        strike : float
            Strike price (e.g., 100000 for "BTC > 100k").
        expiry_timestamp : float
            Unix timestamp of market expiry.
        threshold : float
            Minimum raw spread to generate a signal.
        min_edge_after_costs : float
            Minimum edge after fees/slippage.
        poly_fee_rate : float
            Estimated Polymarket roundtrip cost (spread + fees + gas).
        """
        self.strike = strike
        self.expiry_timestamp = expiry_timestamp
        self.threshold = threshold
        self.min_edge_after_costs = min_edge_after_costs
        self.poly_fee_rate = poly_fee_rate

        # History for analysis
        self.spread_history: deque[SpreadSnapshot] = deque(maxlen=max_history)
        self.signal_history: deque[Signal] = deque(maxlen=10000)

        # Stats
        self.total_signals = 0
        self.buy_signals = 0
        self.sell_signals = 0

    @property
    def time_to_expiry(self) -> float:
        """Time to expiry in years."""
        seconds_left = max(0, self.expiry_timestamp - time.time())
        return seconds_left / (365.25 * 24 * 3600)

    def generate(
        self,
        spot_price: float,
        sigma: float,
        orderbook: PolymarketOrderBook,
    ) -> Signal:
        """
        Generate a signal from current market state.

        Parameters
        ----------
        spot_price : float
            Current BTC spot from Binance (fast feed).
        sigma : float
            Current annualized vol estimate.
        orderbook : PolymarketOrderBook
            Latest Polymarket orderbook snapshot.

        Returns
        -------
        Signal
            The trading signal with full context.
        """
        T = self.time_to_expiry
        now = time.time()

        # Price the digital
        pricing = price_digital_call(spot_price, self.strike, T, sigma)
        fair = pricing.fair_value

        poly_bid = orderbook.best_bid
        poly_ask = orderbook.best_ask
        poly_mid = orderbook.mid
        poly_spread = orderbook.spread

        # Compute edges
        edge_vs_ask = (fair - poly_ask) if poly_ask is not None else None
        edge_vs_bid = (poly_bid - fair) if poly_bid is not None else None

        # Net edge after costs
        net_buy_edge = (edge_vs_ask - self.poly_fee_rate) if edge_vs_ask is not None else None
        net_sell_edge = (edge_vs_bid - self.poly_fee_rate) if edge_vs_bid is not None else None

        # Determine signal type
        signal_type = SignalType.HOLD
        best_edge = 0.0

        if net_buy_edge is not None and net_buy_edge > self.min_edge_after_costs:
            if edge_vs_ask > self.threshold:
                signal_type = SignalType.BUY
                best_edge = edge_vs_ask
                self.buy_signals += 1

        if net_sell_edge is not None and net_sell_edge > self.min_edge_after_costs:
            if edge_vs_bid is not None and edge_vs_bid > self.threshold:
                # If both buy and sell are valid, pick the larger edge
                if signal_type == SignalType.HOLD or edge_vs_bid > (edge_vs_ask or 0):
                    signal_type = SignalType.SELL
                    best_edge = edge_vs_bid
                    self.sell_signals += 1

        if signal_type != SignalType.HOLD:
            self.total_signals += 1

        # Record spread snapshot
        spread_mid = (fair - poly_mid) if poly_mid is not None else None
        snapshot = SpreadSnapshot(
            timestamp=now,
            spot_price=spot_price,
            fair_value=fair,
            poly_mid=poly_mid,
            poly_bid=poly_bid,
            poly_ask=poly_ask,
            spread_to_mid=spread_mid,
            spread_to_ask=edge_vs_ask,
            spread_to_bid=edge_vs_bid,
            sigma=sigma,
        )
        self.spread_history.append(snapshot)

        signal = Signal(
            type=signal_type,
            timestamp=now,
            spot_price=spot_price,
            fair_value=fair,
            poly_best_bid=poly_bid,
            poly_best_ask=poly_ask,
            poly_mid=poly_mid,
            edge_vs_ask=edge_vs_ask,
            edge_vs_bid=edge_vs_bid,
            edge_pct=best_edge,
            delta=pricing.delta,
            gamma=pricing.gamma,
            vega=pricing.vega,
            poly_spread=poly_spread,
            poly_bid_size=orderbook.best_bid_size,
            poly_ask_size=orderbook.best_ask_size,
            sigma=sigma,
            strike=self.strike,
            time_to_expiry=T,
        )

        if signal_type != SignalType.HOLD:
            self.signal_history.append(signal)
            logger.info(
                f"SIGNAL: {signal_type.value} | "
                f"fair={fair:.4f} ask={poly_ask} bid={poly_bid} | "
                f"edge={best_edge:.4f} | "
                f"spot={spot_price:.0f} σ={sigma:.2%} T={T:.4f}y"
            )

        return signal

    def get_spread_stats(self, lookback_seconds: float = 300) -> dict:
        """
        Compute spread statistics over a lookback window.

        Useful for monitoring and deciding if the strategy is viable.
        """
        now = time.time()
        cutoff = now - lookback_seconds
        recent = [s for s in self.spread_history if s.timestamp > cutoff]

        if not recent:
            return {"n_observations": 0}

        spreads_to_mid = [s.spread_to_mid for s in recent if s.spread_to_mid is not None]
        spreads_to_ask = [s.spread_to_ask for s in recent if s.spread_to_ask is not None]
        spreads_to_bid = [s.spread_to_bid for s in recent if s.spread_to_bid is not None]

        import numpy as np

        stats = {
            "n_observations": len(recent),
            "window_seconds": lookback_seconds,
        }

        if spreads_to_mid:
            arr = np.array(spreads_to_mid)
            stats["spread_to_mid_mean"] = float(np.mean(arr))
            stats["spread_to_mid_std"] = float(np.std(arr))
            stats["spread_to_mid_min"] = float(np.min(arr))
            stats["spread_to_mid_max"] = float(np.max(arr))

        if spreads_to_ask:
            arr = np.array(spreads_to_ask)
            stats["edge_buy_mean"] = float(np.mean(arr))
            stats["edge_buy_max"] = float(np.max(arr))
            stats["buy_opportunities"] = int(np.sum(arr > self.threshold))

        if spreads_to_bid:
            arr = np.array(spreads_to_bid)
            stats["edge_sell_mean"] = float(np.mean(arr))
            stats["edge_sell_max"] = float(np.max(arr))
            stats["sell_opportunities"] = int(np.sum(arr > self.threshold))

        stats["total_signals"] = self.total_signals
        stats["buy_signals"] = self.buy_signals
        stats["sell_signals"] = self.sell_signals

        return stats
