"""
Realized volatility estimation for the pricing engine.

Two models:
1. EWMA (Exponentially Weighted Moving Average) — fast, no fitting needed
2. GARCH(1,1) — more accurate, captures vol clustering

Both produce annualized vol estimates from high-frequency returns.
"""

import numpy as np
from collections import deque
from dataclasses import dataclass, field
from typing import Optional
import time


# Annualization factor: crypto trades 24/7/365
# ~525,600 minutes/year, ~8,760 hours/year, 365 days/year
MINUTES_PER_YEAR = 525_600
HOURS_PER_YEAR = 8_760
SECONDS_PER_YEAR = 365.25 * 24 * 3600


@dataclass
class VolEstimate:
    """Volatility estimate with metadata."""
    annualized_vol: float
    method: str
    n_observations: int
    last_updated: float  # timestamp


class EWMAVolEstimator:
    """
    Exponentially Weighted Moving Average volatility.

    σ²_t = λ * σ²_{t-1} + (1-λ) * r²_t

    Fast to compute, good for real-time updates.
    RiskMetrics standard: λ = 0.94 for daily, 0.97 for monthly.
    For high-frequency crypto data, λ = 0.94 works well.
    """

    def __init__(self, decay: float = 0.94, max_prices: int = 10000):
        self.decay = decay
        self.prices: deque = deque(maxlen=max_prices)
        self.timestamps: deque = deque(maxlen=max_prices)
        self.variance: Optional[float] = None
        self._last_price: Optional[float] = None

    def update(self, price: float, timestamp: Optional[float] = None) -> Optional[VolEstimate]:
        """
        Feed a new price observation and update vol estimate.

        Parameters
        ----------
        price : float
            New spot price.
        timestamp : float, optional
            Unix timestamp. Defaults to current time.

        Returns
        -------
        VolEstimate or None
            Updated estimate, or None if not enough data yet.
        """
        ts = timestamp or time.time()
        self.prices.append(price)
        self.timestamps.append(ts)

        if self._last_price is None or self._last_price <= 0:
            self._last_price = price
            return None

        # Log return
        ret = np.log(price / self._last_price)
        self._last_price = price

        if self.variance is None:
            # Initialize with squared return
            self.variance = ret ** 2
            return None

        # EWMA update
        self.variance = self.decay * self.variance + (1 - self.decay) * ret ** 2

        # Annualize based on observation frequency
        ann_vol = self._annualize()

        return VolEstimate(
            annualized_vol=ann_vol,
            method="EWMA",
            n_observations=len(self.prices),
            last_updated=ts,
        )

    def _annualize(self) -> float:
        """Annualize the per-observation variance based on average time between observations."""
        if len(self.timestamps) < 3 or self.variance is None:
            # Default assumption: observations are ~1 second apart
            return np.sqrt(self.variance * SECONDS_PER_YEAR)

        # Compute average interval between observations
        intervals = []
        ts_list = list(self.timestamps)
        for i in range(max(0, len(ts_list) - 50), len(ts_list) - 1):
            dt = ts_list[i + 1] - ts_list[i]
            if dt > 0:
                intervals.append(dt)

        if not intervals:
            return np.sqrt(self.variance * SECONDS_PER_YEAR)

        avg_interval = np.mean(intervals)
        obs_per_year = SECONDS_PER_YEAR / avg_interval

        return np.sqrt(self.variance * obs_per_year)

    def get_current_vol(self) -> Optional[float]:
        """Return current annualized vol estimate, or None if not ready."""
        if self.variance is None:
            return None
        return self._annualize()


class GARCHVolEstimator:
    """
    GARCH(1,1) volatility estimator.

    σ²_t = ω + α * r²_{t-1} + β * σ²_{t-1}

    More sophisticated than EWMA — captures mean reversion in vol.
    Parameters are estimated offline and fed in, or use defaults
    calibrated to BTC historical data.

    Typical BTC GARCH(1,1) parameters (daily):
        ω ≈ 0.000005, α ≈ 0.08, β ≈ 0.91

    Note: omega is specified in daily terms and auto-scaled to match
    the actual observation frequency once enough data is collected.
    """

    DAILY_SECONDS = 86400.0

    def __init__(
        self,
        omega: float = 5e-6,
        alpha: float = 0.08,
        beta: float = 0.91,
        max_prices: int = 10000,
    ):
        self._omega_daily = omega  # Store as daily reference
        self.omega = omega
        self.alpha = alpha
        self.beta = beta
        self._omega_scaled = False
        self.prices: deque = deque(maxlen=max_prices)
        self.timestamps: deque = deque(maxlen=max_prices)
        self.returns: deque = deque(maxlen=max_prices)
        self.variance: Optional[float] = None
        self._last_price: Optional[float] = None

    def update(self, price: float, timestamp: Optional[float] = None) -> Optional[VolEstimate]:
        """Feed a new price and update GARCH vol."""
        ts = timestamp or time.time()
        self.prices.append(price)
        self.timestamps.append(ts)

        if self._last_price is None or self._last_price <= 0:
            self._last_price = price
            return None

        ret = np.log(price / self._last_price)
        self._last_price = price
        self.returns.append(ret)

        if self.variance is None:
            # Initialize: use sample variance of available returns
            if len(self.returns) < 5:
                return None
            self.variance = np.var(list(self.returns))
            return None

        # Auto-scale omega to observation frequency (once we have enough timestamps)
        if not self._omega_scaled and len(self.timestamps) >= 10:
            ts_list = list(self.timestamps)
            intervals = [ts_list[i+1] - ts_list[i] for i in range(len(ts_list)-1) if ts_list[i+1] > ts_list[i]]
            if intervals:
                avg_dt = np.mean(intervals[-20:])
                scale = avg_dt / self.DAILY_SECONDS
                self.omega = self._omega_daily * scale
                self._omega_scaled = True

        # GARCH(1,1) update
        self.variance = self.omega + self.alpha * ret**2 + self.beta * self.variance

        ann_vol = self._annualize()

        return VolEstimate(
            annualized_vol=ann_vol,
            method="GARCH(1,1)",
            n_observations=len(self.prices),
            last_updated=ts,
        )

    def _annualize(self) -> float:
        """Annualize using observation frequency."""
        if len(self.timestamps) < 3 or self.variance is None:
            return np.sqrt(self.variance * SECONDS_PER_YEAR)

        ts_list = list(self.timestamps)
        intervals = []
        for i in range(max(0, len(ts_list) - 50), len(ts_list) - 1):
            dt = ts_list[i + 1] - ts_list[i]
            if dt > 0:
                intervals.append(dt)

        if not intervals:
            return np.sqrt(self.variance * SECONDS_PER_YEAR)

        avg_interval = np.mean(intervals)
        obs_per_year = SECONDS_PER_YEAR / avg_interval

        return np.sqrt(self.variance * obs_per_year)

    def get_current_vol(self) -> Optional[float]:
        if self.variance is None:
            return None
        return self._annualize()

    def forecast_vol(self, horizon_days: int = 1) -> Optional[float]:
        """
        Forecast vol over a given horizon using GARCH variance term structure.

        For GARCH(1,1), the h-step ahead forecast is:
        σ²_h = ω/(1-α-β) + (α+β)^h * (σ²_current - ω/(1-α-β))

        Returns annualized vol for the forecast horizon.
        """
        if self.variance is None:
            return None

        persistence = self.alpha + self.beta
        if persistence >= 1.0:
            # Integrated GARCH — vol doesn't mean-revert
            return self.get_current_vol()

        long_run_var = self.omega / (1 - persistence)

        # Average variance over horizon
        total_var = 0.0
        current_var = self.variance
        for _ in range(horizon_days):
            current_var = self.omega + persistence * current_var
            total_var += current_var

        avg_var = total_var / horizon_days
        # This is per-observation variance; annualize
        return np.sqrt(avg_var * 365.0)  # Assuming daily steps


class CombinedVolEstimator:
    """
    Combines EWMA and GARCH estimates with configurable weighting.

    Uses EWMA for fast real-time updates and GARCH for more accurate
    medium-term estimates. Blends them based on data availability.
    """

    def __init__(
        self,
        ewma_decay: float = 0.94,
        garch_omega: float = 5e-6,
        garch_alpha: float = 0.08,
        garch_beta: float = 0.91,
        ewma_weight: float = 0.4,
    ):
        self.ewma = EWMAVolEstimator(decay=ewma_decay)
        self.garch = GARCHVolEstimator(omega=garch_omega, alpha=garch_alpha, beta=garch_beta)
        self.ewma_weight = ewma_weight

    def update(self, price: float, timestamp: Optional[float] = None) -> Optional[VolEstimate]:
        """Update both estimators and return blended estimate."""
        ts = timestamp or time.time()
        ewma_est = self.ewma.update(price, ts)
        garch_est = self.garch.update(price, ts)

        ewma_vol = self.ewma.get_current_vol()
        garch_vol = self.garch.get_current_vol()

        if ewma_vol is None and garch_vol is None:
            return None

        if garch_vol is None:
            # GARCH not ready yet, use EWMA only
            return ewma_est

        if ewma_vol is None:
            return garch_est

        # Blend
        blended = self.ewma_weight * ewma_vol + (1 - self.ewma_weight) * garch_vol

        return VolEstimate(
            annualized_vol=blended,
            method="EWMA+GARCH blend",
            n_observations=len(self.ewma.prices),
            last_updated=ts,
        )

    def get_current_vol(self) -> Optional[float]:
        ewma_vol = self.ewma.get_current_vol()
        garch_vol = self.garch.get_current_vol()

        if ewma_vol is None and garch_vol is None:
            return None
        if garch_vol is None:
            return ewma_vol
        if ewma_vol is None:
            return garch_vol

        return self.ewma_weight * ewma_vol + (1 - self.ewma_weight) * garch_vol
