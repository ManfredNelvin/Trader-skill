import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# API Keys
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

# Database
DB_PATH = os.getenv("GOLD_DB_PATH", str(BASE_DIR / "data" / "gold_smc.db"))
if not os.path.isabs(DB_PATH):
    DB_PATH = str(BASE_DIR / DB_PATH)

# Symbols
GOLD_SYMBOL = os.getenv("GOLD_SYMBOL", "XAU/USD")
BENCHMARK_SYMBOL = os.getenv("BENCHMARK_SYMBOL", "XAG/USD")

# Server
WEB_HOST = os.getenv("GOLD_WEB_HOST", os.getenv("HOST", "0.0.0.0"))
WEB_PORT = int(os.getenv("PORT", os.getenv("GOLD_WEB_PORT", "8060")))

# Risk & Trading Configuration
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "10000.0"))
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.0")) / 100.0  # 0.01
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "2"))
MAX_LEVERAGE = float(os.getenv("MAX_LEVERAGE", "10.0"))
GOLD_SPREAD_USD = float(os.getenv("GOLD_SPREAD_USD", "0.25"))  # 25 cents spread
SL_BUFFER_ATR_MULT = float(os.getenv("SL_BUFFER_ATR_MULT", "0.3"))
MIN_RR_RATIO = float(os.getenv("MIN_RR_RATIO", "1.8"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.0")) / 100.0  # 2% max daily desk drawdown
MAX_DAILY_LOSSES = int(os.getenv("MAX_DAILY_LOSSES", "2"))  # 2 consecutive losses halts desk
PENDING_ORDER_TTL_BARS = int(os.getenv("PENDING_ORDER_TTL_BARS", "16"))  # 16 5M bars = 80 min TTL
FOREX_OUNCES_PER_LOT = float(os.getenv("FOREX_OUNCES_PER_LOT", "100.0"))

# Sessions / Killzones (UTC)
USE_KILLZONES = os.getenv("USE_KILLZONES", "true").lower() in ("1", "true", "yes")
LONDON_KZ_START = os.getenv("LONDON_KILLZONE_START", "07:00")
LONDON_KZ_END = os.getenv("LONDON_KILLZONE_END", "10:00")
NY_KZ_START = os.getenv("NY_KILLZONE_START", "12:30")
NY_KZ_END = os.getenv("NY_KILLZONE_END", "15:30")

# Backtest execution realism
# Spread is taken from real historical BID/ASK quotes; these cover what quotes do not show.
COMMISSION_PER_LOT_RT = float(os.getenv("COMMISSION_PER_LOT_RT", "7.0"))  # USD per 100 oz lot, round turn
STOP_SLIPPAGE_USD = float(os.getenv("STOP_SLIPPAGE_USD", "0.10"))  # extra adverse fill on stop orders
MIN_LOT = float(os.getenv("MIN_LOT", "0.01"))  # smallest tradable lot (0.01 lot = 1 oz)
BACKTEST_DAYS = int(os.getenv("BACKTEST_DAYS", "365"))
# Paper-trading fills: live candles are treated as BID, ASK = BID + this spread.
# 0.60 is the median XAUUSD spread at fill measured on a year of Dukascopy quotes.
EXECUTION_SPREAD_USD = float(os.getenv("EXECUTION_SPREAD_USD", "0.60"))

# true: the web server also runs the price collector (single-process hosts like Render).
# false: run `python -m app.main run-collector` as its own service (VPS), so dashboard restarts never pause trading.
RUN_COLLECTOR_IN_WEB = os.getenv("RUN_COLLECTOR_IN_WEB", "true").lower() in ("1", "true", "yes")
