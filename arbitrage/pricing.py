"""
Digital (binary) option pricing engine.

Prices cash-or-nothing digital options using Black-Scholes framework
with extensions for crypto-specific adjustments (no dividends, continuous trading).

A Polymarket market "BTC above $K by date T" is economically equivalent
to a European cash-or-nothing call paying $1 if S_T > K.
"""

import numpy as np
from scipy.stats import norm
from dataclasses import dataclass
from typing import Optional


@dataclass
class DigitalPriceResult:
    """Result of digital option pricing."""
    fair_value: float       # P(S_T > K) under risk-neutral measure
    delta: float            # dP/dS — sensitivity to spot
    gamma: float            # d²P/dS² — convexity
    vega: float             # dP/dσ — sensitivity to vol
    theta: float            # dP/dT — time decay (per day)
    d2: float               # d2 parameter for diagnostics


def price_digital_call(
    S: float,
    K: float,
    T: float,
    sigma: float,
    r: float = 0.0,
) -> DigitalPriceResult:
    """
    Price a European cash-or-nothing digital call.

    The payoff is $1 if S_T > K, $0 otherwise.
    Fair value = N(d2) where d2 = [ln(S/K) + (r - σ²/2)T] / (σ√T)

    Parameters
    ----------
    S : float
        Current spot price.
    K : float
        Strike price (the threshold in the Polymarket market).
    T : float
        Time to expiry in years. Must be > 0.
    sigma : float
        Annualized volatility (e.g., 0.60 for 60%).
    r : float
        Risk-free rate (default 0, reasonable for crypto).

    Returns
    -------
    DigitalPriceResult
        Fair value and Greeks.
    """
    if T <= 0:
        # At or past expiry — binary payoff
        value = 1.0 if S > K else 0.0
        return DigitalPriceResult(
            fair_value=value, delta=0.0, gamma=0.0,
            vega=0.0, theta=0.0, d2=float('inf') if S > K else float('-inf'),
        )

    if sigma <= 0:
        raise ValueError(f"Volatility must be positive, got {sigma}")

    sqrt_T = np.sqrt(T)
    d2 = (np.log(S / K) + (r - 0.5 * sigma**2) * T) / (sigma * sqrt_T)

    # Fair value: N(d2)
    fair_value = norm.cdf(d2)

    # Greeks
    pdf_d2 = norm.pdf(d2)

    # Delta: dP/dS = n(d2) / (S * σ * √T)
    delta = pdf_d2 / (S * sigma * sqrt_T)

    # Gamma: d²P/dS² = -n(d2) * d2 / (S² * σ² * T)  -  n(d2) / (S² * σ * √T)
    gamma = -pdf_d2 * (d2 / (S**2 * sigma**2 * T) + 1.0 / (S**2 * sigma * sqrt_T))

    # Vega: dP/dσ = -n(d2) * (d2/σ + √T)
    # More precisely: dP/dσ = -n(d2) * [ln(S/K)/(σ²√T) + √T/2]
    vega = -pdf_d2 * (np.log(S / K) / (sigma**2 * sqrt_T) + sqrt_T / 2.0)

    # Theta: dP/dT (per year), we convert to per day at the end
    # dP/dT = n(d2) * [ln(S/K)/(2σT^(3/2)) + (r - σ²/2)/(2σ√T) - (r-σ²/2)d2/(2σ²T)]
    # Simpler via chain rule: dP/dT = n(d2) * dd2/dT
    # dd2/dT = -(ln(S/K))/(2σT^(3/2)) + (r - σ²/2)/(2σ√T)
    dd2_dT = -np.log(S / K) / (2.0 * sigma * T * sqrt_T) + (r - 0.5 * sigma**2) / (2.0 * sigma * sqrt_T)
    theta_per_year = pdf_d2 * dd2_dT
    theta_per_day = theta_per_year / 365.0

    return DigitalPriceResult(
        fair_value=fair_value,
        delta=delta,
        gamma=gamma,
        vega=vega,
        theta=theta_per_day,
        d2=d2,
    )


def price_digital_put(
    S: float,
    K: float,
    T: float,
    sigma: float,
    r: float = 0.0,
) -> DigitalPriceResult:
    """
    Price a European cash-or-nothing digital put.

    Payoff is $1 if S_T < K. Fair value = 1 - digital_call.
    Greeks are negated.
    """
    call = price_digital_call(S, K, T, sigma, r)
    return DigitalPriceResult(
        fair_value=1.0 - call.fair_value,
        delta=-call.delta,
        gamma=-call.gamma,
        vega=-call.vega,
        theta=-call.theta,
        d2=call.d2,
    )


def implied_vol_from_market_price(
    market_price: float,
    S: float,
    K: float,
    T: float,
    r: float = 0.0,
    tol: float = 1e-6,
    max_iter: int = 100,
) -> Optional[float]:
    """
    Extract implied volatility from a Polymarket price using bisection.

    Given a market price for "BTC > K by T", find sigma such that
    N(d2(sigma)) = market_price.

    Parameters
    ----------
    market_price : float
        Observed Polymarket price (0 to 1).
    S, K, T, r : float
        Standard BS parameters.

    Returns
    -------
    float or None
        Implied vol, or None if no solution found.
    """
    if market_price <= 0.0 or market_price >= 1.0:
        return None
    if T <= 0:
        return None

    lo, hi = 0.01, 5.0  # 1% to 500% vol range

    for _ in range(max_iter):
        mid = (lo + hi) / 2.0
        result = price_digital_call(S, K, T, mid, r)
        model_price = result.fair_value

        if abs(model_price - market_price) < tol:
            return mid

        # N(d2) is not monotonic in sigma for all S/K combos,
        # but for typical crypto ranges it decreases with sigma when S < K
        # and increases when S > K near ATM. Use vega sign to guide.
        if result.vega > 0:
            # Price increases with vol
            if model_price < market_price:
                lo = mid
            else:
                hi = mid
        else:
            # Price decreases with vol
            if model_price > market_price:
                lo = mid
            else:
                hi = mid

    return mid  # Best approximation after max_iter


def compute_hedge_ratio(
    S: float,
    K: float,
    T: float,
    sigma: float,
    notional_usd: float,
    r: float = 0.0,
) -> float:
    """
    Compute the perp hedge size in USD to delta-neutralize a digital position.

    If you're long 1 digital call with notional N, your dollar delta is:
        delta_usd = digital_delta * S * N

    You need to short that amount in perps to be delta-neutral.

    Returns
    -------
    float
        Number of USD-worth of perp to short (positive = short).
    """
    result = price_digital_call(S, K, T, sigma, r)
    # Dollar delta of the digital position
    delta_usd = result.delta * S * notional_usd
    return delta_usd
