from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import requests

DELTA_BASE_URL = "https://api.india.delta.exchange"
TIMEFRAMES: Tuple[str, ...] = ("5m", "15m", "30m", "60m")
TF_SECONDS: Dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "60m": 3600,
}

CAPITAL_PER_TRADE_INR = 100_000.0
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 1.0

# Wilder RMA ATR needs warm-up history so Supertrend(10, 1) aligns with charting feeds.
WARMUP_CANDLES = 300
BACKTEST_CANDLES = 400
CHUNK_CANDLES = 500
REQUEST_SLEEP_SEC = 0.25

# Requested coin aliases -> Delta India candidate perpetual symbols
SYMBOL_CANDIDATES: Dict[str, List[str]] = {
    "SOL": ["SOLUSD"],
    "HYPE": ["HYPEUSD"],
    "WLD": ["WLDUSD"],
    "ZCASH": ["ZECUSD", "ZCASHUSD"],
    "SUI": ["SUIUSD"],
    "PEPE": ["1000PEPEUSD", "PEPEUSD"],
    "XRP": ["XRPUSD"],
    "BTC": ["BTCUSD"],
    "ETH": ["ETHUSD"],
}


@dataclass
class TradeRecord:
    coin: str
    symbol: str
    timeframe: str
    trend: str          # "BULLISH_ENGULFING" or "BEARISH_ENGULFING"
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    pnl_pct: float
    pnl_inr: float


class DeltaDataClient:
    """Fetches active Delta India perpetual symbols and historical OHLCV candles safely."""

    def __init__(
        self,
        base_url: str = DELTA_BASE_URL,
        timeout: int = 20,
        max_retries: int = 3,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def _get_json(
        self,
        path: str,
        params: Optional[Dict[str, object]] = None,
    ) -> Optional[Dict[str, object]]:
        url = f"{self.base_url}{path}"
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                if resp.status_code == 429:
                    wait = min(30.0, 2.0 * attempt)
                    print(f"[WARN] Delta 429 rate limit on {path}. Sleeping {wait:.1f}s...")
                    time.sleep(wait)
                    continue
                if 500 <= resp.status_code < 600:
                    wait = 1.5 * attempt
                    print(f"[WARN] Delta {resp.status_code} on {path} (attempt {attempt}/{self.max_retries}).")
                    time.sleep(wait)
                    continue
                if resp.status_code == 400:
                    body = resp.text[:300].replace("\n", " ")
                    print(f"[WARN] Delta 400 Bad Request on {path} params={params}: {body}")
                    return None
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else None
            except requests.exceptions.Timeout:
                print(f"[WARN] Timeout on {path
