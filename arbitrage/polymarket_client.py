"""
Polymarket CLOB (Central Limit Order Book) client.

Polymarket runs on Polygon (L2) with an off-chain orderbook (CLOB).
The API exposes the orderbook, market data, and order placement.

Key latency characteristics:
- REST API orderbook polling: ~200-500ms round trip
- WebSocket updates: ~100-300ms from on-chain event
- Order placement: ~500-2000ms (signature + relay + matching)

This structural latency vs Binance (~1-5ms) is the core edge.
"""

import asyncio
import json
import time
import logging
from typing import Optional, Callable, Awaitable
from dataclasses import dataclass, field

import aiohttp
import websockets

from config import (
    POLYMARKET_API_URL,
    POLYMARKET_WS_URL,
    POLYMARKET_API_KEY,
    POLYMARKET_API_SECRET,
    POLYMARKET_API_PASSPHRASE,
)

logger = logging.getLogger(__name__)


@dataclass
class PolymarketMarket:
    """A Polymarket binary market."""
    condition_id: str
    question: str
    token_id_yes: str
    token_id_no: str
    end_date: Optional[str] = None
    description: str = ""


@dataclass
class OrderBookLevel:
    price: float
    size: float


@dataclass
class PolymarketOrderBook:
    """Polymarket CLOB orderbook snapshot."""
    market_id: str
    bids: list[OrderBookLevel] = field(default_factory=list)
    asks: list[OrderBookLevel] = field(default_factory=list)
    timestamp: float = 0.0

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    @property
    def spread(self) -> Optional[float]:
        if self.best_bid is not None and self.best_ask is not None:
            return self.best_ask - self.best_bid
        return None

    @property
    def mid(self) -> Optional[float]:
        if self.best_bid is not None and self.best_ask is not None:
            return (self.best_bid + self.best_ask) / 2.0
        return None

    @property
    def best_bid_size(self) -> Optional[float]:
        return self.bids[0].size if self.bids else None

    @property
    def best_ask_size(self) -> Optional[float]:
        return self.asks[0].size if self.asks else None


class PolymarketClient:
    """
    Async client for Polymarket CLOB API.

    Supports:
    - Market discovery and metadata
    - Orderbook polling and WebSocket streaming
    - Order placement (requires API credentials)
    """

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None
        self._headers = {}
        if POLYMARKET_API_KEY:
            self._headers = {
                "POLY_API_KEY": POLYMARKET_API_KEY,
                "POLY_API_SECRET": POLYMARKET_API_SECRET,
                "POLY_PASSPHRASE": POLYMARKET_API_PASSPHRASE,
            }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers=self._headers)
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    # ── Market Discovery ──

    async def search_markets(self, query: str) -> list[dict]:
        """
        Search for markets matching a query string.
        E.g., search_markets("BTC above 100k")
        """
        session = await self._get_session()
        url = f"{POLYMARKET_API_URL}/markets"
        params = {"next_cursor": "MA=="}

        try:
            async with session.get(url, params=params) as resp:
                if resp.status != 200:
                    logger.error(f"Polymarket market search failed: {resp.status}")
                    return []
                data = await resp.json()

            # Filter by query in question text
            query_lower = query.lower()
            matches = []
            for market in data.get("data", data) if isinstance(data, dict) else data:
                question = market.get("question", "").lower()
                if query_lower in question:
                    matches.append(market)

            return matches

        except Exception as e:
            logger.error(f"Market search failed: {e}")
            return []

    async def get_market(self, condition_id: str) -> Optional[dict]:
        """Get detailed market info by condition ID."""
        session = await self._get_session()
        url = f"{POLYMARKET_API_URL}/markets/{condition_id}"

        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
        except Exception as e:
            logger.error(f"Get market failed: {e}")
            return None

    # ── Orderbook ──

    async def get_orderbook(self, token_id: str) -> PolymarketOrderBook:
        """
        Fetch the current CLOB orderbook for a token.

        token_id is the YES or NO token for the market.
        """
        session = await self._get_session()
        url = f"{POLYMARKET_API_URL}/book"
        params = {"token_id": token_id}

        try:
            async with session.get(url, params=params) as resp:
                if resp.status != 200:
                    logger.error(f"Orderbook fetch failed: {resp.status}")
                    return PolymarketOrderBook(market_id=token_id, timestamp=time.time())

                data = await resp.json()

            bids = [
                OrderBookLevel(price=float(b["price"]), size=float(b["size"]))
                for b in data.get("bids", [])
            ]
            asks = [
                OrderBookLevel(price=float(a["price"]), size=float(a["size"]))
                for a in data.get("asks", [])
            ]

            # Sort: bids descending, asks ascending
            bids.sort(key=lambda x: x.price, reverse=True)
            asks.sort(key=lambda x: x.price)

            return PolymarketOrderBook(
                market_id=token_id,
                bids=bids,
                asks=asks,
                timestamp=time.time(),
            )

        except Exception as e:
            logger.error(f"Orderbook fetch error: {e}")
            return PolymarketOrderBook(market_id=token_id, timestamp=time.time())

    async def get_midpoint(self, token_id: str) -> Optional[float]:
        """Fetch the midpoint price for a token."""
        session = await self._get_session()
        url = f"{POLYMARKET_API_URL}/midpoint"
        params = {"token_id": token_id}

        try:
            async with session.get(url, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                return float(data.get("mid", 0))
        except Exception as e:
            logger.error(f"Midpoint fetch failed: {e}")
            return None

    # ── Order Placement ──

    async def place_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
    ) -> Optional[dict]:
        """
        Place a limit order on Polymarket CLOB.

        Parameters
        ----------
        token_id : str
            The YES/NO token ID.
        side : str
            "BUY" or "SELL".
        price : float
            Limit price (0 to 1).
        size : float
            Number of shares.

        Returns
        -------
        dict or None
            Order response, or None on failure.

        Note: In production, this requires proper EIP-712 signing
        with the private key. This is a simplified version.
        """
        if not POLYMARKET_API_KEY:
            logger.error("Cannot place order: no API credentials configured")
            return None

        session = await self._get_session()
        url = f"{POLYMARKET_API_URL}/order"

        order_payload = {
            "tokenID": token_id,
            "side": side.upper(),
            "price": str(price),
            "size": str(size),
            "type": "GTC",  # Good-til-cancelled
        }

        try:
            async with session.post(url, json=order_payload) as resp:
                if resp.status != 200:
                    error_text = await resp.text()
                    logger.error(f"Order placement failed ({resp.status}): {error_text}")
                    return None
                return await resp.json()
        except Exception as e:
            logger.error(f"Order placement error: {e}")
            return None

    async def cancel_order(self, order_id: str) -> bool:
        """Cancel an open order."""
        if not POLYMARKET_API_KEY:
            return False

        session = await self._get_session()
        url = f"{POLYMARKET_API_URL}/order/{order_id}"

        try:
            async with session.delete(url) as resp:
                return resp.status == 200
        except Exception as e:
            logger.error(f"Cancel order error: {e}")
            return False


class PolymarketBookPoller:
    """
    Continuously polls the Polymarket orderbook at a fixed interval.

    Since Polymarket doesn't offer reliable WS for orderbook updates,
    polling at 200-500ms is the practical approach.
    """

    def __init__(
        self,
        client: PolymarketClient,
        token_id: str,
        poll_interval: float = 0.5,
    ):
        self.client = client
        self.token_id = token_id
        self.poll_interval = poll_interval
        self.on_update: Optional[Callable[[PolymarketOrderBook], Awaitable[None]]] = None
        self._running = False
        self._last_book: Optional[PolymarketOrderBook] = None

    @property
    def last_book(self) -> Optional[PolymarketOrderBook]:
        return self._last_book

    async def start(self):
        """Start polling loop."""
        self._running = True
        logger.info(f"Starting Polymarket book poller for {self.token_id} (interval={self.poll_interval}s)")

        while self._running:
            try:
                book = await self.client.get_orderbook(self.token_id)
                self._last_book = book

                if self.on_update:
                    await self.on_update(book)

            except Exception as e:
                logger.error(f"Polymarket poll error: {e}")

            await asyncio.sleep(self.poll_interval)

    async def stop(self):
        self._running = False
