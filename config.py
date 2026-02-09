import os
from dotenv import load_dotenv

load_dotenv()

# Binance
BINANCE_API_KEY = os.getenv("BINANCE_API_KEY", "")
BINANCE_SECRET_KEY = os.getenv("BINANCE_SECRET_KEY", "")
BINANCE_WS_URL = "wss://stream.binance.com:9443/ws"
BINANCE_REST_URL = "https://api.binance.com"

# Polymarket
POLYMARKET_API_URL = "https://clob.polymarket.com"
POLYMARKET_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
POLYMARKET_PRIVATE_KEY = os.getenv("POLYMARKET_PRIVATE_KEY", "")
POLYMARKET_API_KEY = os.getenv("POLYMARKET_API_KEY", "")
POLYMARKET_API_SECRET = os.getenv("POLYMARKET_API_SECRET", "")
POLYMARKET_API_PASSPHRASE = os.getenv("POLYMARKET_API_PASSPHRASE", "")

# Trading parameters
DEFAULT_SYMBOL = "BTCUSDT"
SPREAD_THRESHOLD = 0.03        # 3% minimum edge to trade
MIN_EDGE_AFTER_COSTS = 0.01    # 1% minimum after fees/slippage
MAX_POSITION_USD = 500         # Max position size per market
HEDGE_DELTA_THRESHOLD = 0.05   # Rehedge when delta drift > 5%

# Volatility estimation
VOL_EWMA_LAMBDA = 0.94         # EWMA decay factor
VOL_LOOKBACK_PERIODS = 100     # Number of returns for vol estimation
VOL_UPDATE_INTERVAL = 60       # Seconds between vol recalculations

# Monitoring
LOG_INTERVAL = 5               # Seconds between spread log entries
PRICE_HISTORY_MAX = 10000      # Max price history entries to keep
