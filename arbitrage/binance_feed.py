"""
Binance real-time price feed via WebSocket.

Subscribes to the trade stream for ultra-low-latency price updates.
The trade stream (~1-5ms) is faster than the ticker or kline streams.

Also provides REST fallback for initial price + historical klines
for vol estimation bootstrap.
"""

import asyncio
import json
import time
import logging
import hashlib
import hmac
from typing import Callable, Optional, Awaitable
from dataclasses import dataclass

import aiohttp
import websockets

from config import BINANCE_WS_URL, BINANCE_REST_URL, BINANCE_API_KEY, BINANCE_SECRET_KEY

logger = logging.getLogger(__name__)


@dataclass
class TradeUpdate:
    """A single trade from Binance."""
    symbol: str
    price: float
    quantity: float
    timestamp: float        # Exchange timestamp (ms → s)
    local_timestamp: float  # Local receipt time
    is_buyer_maker: bool


@dataclass
class OrderBookSnapshot:
    """Top-of-book from Binance."""
    symbol: str
    best_bid: float
    best_ask: float
    bid_qty: float
    ask_qty: float
    timestamp: float


class BinanceFeed:
    """
    Async Binance WebSocket feed for real-time trades.

    Usage:
        feed = BinanceFeed("btcusdt")
        feed.on_trade = my_callback
        await feed.start()
    """

    def __init__(self, symbol: str = "btcusdt"):
        self.symbol = symbol.lower()
        self.on_trade: Optional[Callable[[TradeUpdate], Awaitable[None]]] = None
        self._ws = None
        self._running = False
        self._last_price: Optional[float] = None
        self._reconnect_delay = 1.0

    @property
    def last_price(self) -> Optional[float]:
        return self._last_price

    async def start(self):
        """Connect to Binance trade stream and start receiving updates."""
        self._running = True
        while self._running:
            try:
                url = f"{BINANCE_WS_URL}/{self.symbol}@trade"
                logger.info(f"Connecting to Binance WS: {url}")

                async with websockets.connect(url, ping_interval=20) as ws:
                    self._ws = ws
                    self._reconnect_delay = 1.0
                    logger.info(f"Connected to Binance trade stream for {self.symbol}")

                    async for message in ws:
                        if not self._running:
                            break
                        await self._handle_message(message)

            except (websockets.ConnectionClosed, ConnectionError, OSError) as e:
                if not self._running:
                    break
                logger.warning(
                    f"Binance WS disconnected: {e}. "
                    f"Reconnecting in {self._reconnect_delay}s..."
                )
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(self._reconnect_delay * 2, 30.0)

    async def stop(self):
        """Gracefully stop the feed."""
        self._running = False
        if self._ws:
            await self._ws.close()

    async def _handle_message(self, raw: str):
        """Parse a trade message and invoke callback."""
        try:
            data = json.loads(raw)
            local_ts = time.time()

            trade = TradeUpdate(
                symbol=data["s"],
                price=float(data["p"]),
                quantity=float(data["q"]),
                timestamp=data["T"] / 1000.0,  # ms → s
                local_timestamp=local_ts,
                is_buyer_maker=data["m"],
            )

            self._last_price = trade.price

            if self.on_trade:
                await self.on_trade(trade)

        except (KeyError, ValueError, json.JSONDecodeError) as e:
            logger.error(f"Failed to parse Binance trade message: {e}")

    async def get_orderbook_snapshot(self, limit: int = 5) -> Optional[OrderBookSnapshot]:
        """Fetch current orderbook via REST for initial state."""
        url = f"{BINANCE_REST_URL}/api/v3/depth"
        params = {"symbol": self.symbol.upper(), "limit": limit}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, params=params) as resp:
                    if resp.status != 200:
                        logger.error(f"Binance orderbook request failed: {resp.status}")
                        return None
                    data = await resp.json()

            return OrderBookSnapshot(
                symbol=self.symbol.upper(),
                best_bid=float(data["bids"][0][0]),
                best_ask=float(data["asks"][0][0]),
                bid_qty=float(data["bids"][0][1]),
                ask_qty=float(data["asks"][0][1]),
                timestamp=time.time(),
            )
        except Exception as e:
            logger.error(f"Failed to fetch orderbook: {e}")
            return None


async def fetch_klines(
    symbol: str = "BTCUSDT",
    interval: str = "1m",
    limit: int = 500,
) -> list[dict]:
    """
    Fetch historical klines for vol estimation bootstrap.

    Returns list of dicts with keys: open_time, open, high, low, close, volume, close_time.
    """
    url = f"{BINANCE_REST_URL}/api/v3/klines"
    params = {"symbol": symbol, "interval": interval, "limit": limit}

    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Binance klines request failed: {resp.status}")
            data = await resp.json()

    klines = []
    for k in data:
        klines.append({
            "open_time": k[0] / 1000.0,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "close_time": k[6] / 1000.0,
        })

    return klines


class BinancePerpFeed:
    """
    Binance Futures (USDT-M) WebSocket feed.

    Used for:
    1. Perp price for hedging execution
    2. Funding rate monitoring
    3. Basis (spot-perp spread) as additional signal
    """

    FUTURES_WS_URL = "wss://fstream.binance.com/ws"
    FUTURES_REST_URL = "https://fapi.binance.com"

    def __init__(self, symbol: str = "btcusdt"):
        self.symbol = symbol.lower()
        self.on_trade: Optional[Callable[[TradeUpdate], Awaitable[None]]] = None
        self._ws = None
        self._running = False
        self._last_price: Optional[float] = None
        self._last_funding_rate: Optional[float] = None

    @property
    def last_price(self) -> Optional[float]:
        return self._last_price

    @property
    def last_funding_rate(self) -> Optional[float]:
        return self._last_funding_rate

    async def start(self):
        """Connect to Binance Futures trade stream."""
        self._running = True
        reconnect_delay = 1.0

        while self._running:
            try:
                url = f"{self.FUTURES_WS_URL}/{self.symbol}@trade"
                logger.info(f"Connecting to Binance Futures WS: {url}")

                async with websockets.connect(url, ping_interval=20) as ws:
                    self._ws = ws
                    reconnect_delay = 1.0

                    async for message in ws:
                        if not self._running:
                            break
                        await self._handle_message(message)

            except (websockets.ConnectionClosed, ConnectionError, OSError) as e:
                if not self._running:
                    break
                logger.warning(f"Futures WS disconnected: {e}. Reconnecting in {reconnect_delay}s...")
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, 30.0)

    async def stop(self):
        self._running = False
        if self._ws:
            await self._ws.close()

    async def _handle_message(self, raw: str):
        try:
            data = json.loads(raw)
            local_ts = time.time()

            trade = TradeUpdate(
                symbol=data["s"],
                price=float(data["p"]),
                quantity=float(data["q"]),
                timestamp=data["T"] / 1000.0,
                local_timestamp=local_ts,
                is_buyer_maker=data["m"],
            )

            self._last_price = trade.price

            if self.on_trade:
                await self.on_trade(trade)

        except (KeyError, ValueError, json.JSONDecodeError) as e:
            logger.error(f"Failed to parse Futures trade: {e}")

    async def fetch_funding_rate(self) -> Optional[float]:
        """Fetch current funding rate for the perp."""
        url = f"{self.FUTURES_REST_URL}/fapi/v1/premiumIndex"
        params = {"symbol": self.symbol.upper()}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, params=params) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()

            self._last_funding_rate = float(data["lastFundingRate"])
            return self._last_funding_rate
        except Exception as e:
            logger.error(f"Failed to fetch funding rate: {e}")
            return None
