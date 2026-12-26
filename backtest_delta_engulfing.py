from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import requests

DELTA_BASE_URL = "https://api.india.delta.exchange"

# Display label -> Delta Exchange /v2/history/candles `resolution` query param
RESOLUTION_MAP: Dict[str, str] = {
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "60m": "1h",
    "2h": "2h",
    "4h": "4h",
}

TF_SECONDS: Dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "60m": 3600,
    "2h": 7200,
    "4h": 14400,
}

LOOKBACK_DAYS = 360
WARMUP_CANDLES = 300
CHUNK_CANDLES = 450
MAX_PAGINATION_PAGES = 45
REQUEST_SLEEP_SEC = 0.35

CAPITAL_PER_TRADE_INR = 100_000.0
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 1.0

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


def get_active_symbol_candidates() -> Dict[str, List[str]]:
    """Comment/uncomment any coin below to include or exclude it from scanning."""
    selected_coins: List[str] = [
        "SOL",
        # "HYPE",
        # "WLD",
        # "ZCASH",
        # "SUI",
        # "PEPE",
        "XRP",
        "BTC",
        "ETH",
    ]
    return {coin: SYMBOL_CANDIDATES[coin] for coin in selected_coins if coin in SYMBOL_CANDIDATES}


def get_active_timeframes() -> Tuple[str, ...]:
    """Comment/uncomment any timeframe below to include or exclude it from backtesting."""
    selected_tfs: List[str] = [
        # "5m",
        # "15m",
        "30m",
        "60m",
        "2h",
        "4h",
    ]
    return tuple(tf for tf in selected_tfs if tf in RESOLUTION_MAP and tf in TF_SECONDS)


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
    exit_reason: str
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
                    wait = min(30.0, 2.5 * attempt)
                    print(f"[WARN] Delta 429 rate limit on {path}. Sleeping {wait:.1f}s...")
                    time.sleep(wait)
                    continue
                if 500 <= resp.status_code < 600:
                    wait = 1.5 * attempt
                    print(f"[WARN] Delta {resp.status_code} on {path} (attempt {attempt}/{self.max_retries}).")
                    time.sleep(wait)
                    continue
                if resp.status_code == 400:
                    body = resp.text[:350].replace("\n", " ")
                    print(f"[WARN] Delta 400 Bad Request on {path} params={params}: {body}")
                    return None
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else None
            except requests.exceptions.Timeout:
                print(f"[WARN] Timeout on {path} (attempt {attempt}/{self.max_retries}).")
            except requests.exceptions.RequestException as exc:
                print(f"[WARN] Request error on {path} (attempt {attempt}/{self.max_retries}): {exc}")
            except ValueError as exc:
                print(f"[WARN] JSON decode error on {path} (attempt {attempt}/{self.max_retries}): {exc}")
            time.sleep(1.0 * attempt)
        return None

    def get_active_perpetual_symbols(self) -> Set[str]:
        payload = self._get_json("/v2/products")
        if not payload:
            return set()
        rows = payload.get("result") or []
        if not isinstance(rows, list):
            return set()

        active: Set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol", "")).upper()
            contract_type = str(row.get("contract_type", "")).lower()
            state = str(row.get("state", "live")).lower()
            if sym and "perpetual" in contract_type and state in ("live", "active", ""):
                active.add(sym)
        return active

    def fetch_candles_chunk(
        self,
        symbol: str,
        resolution: str,
        start_ts: int,
        end_ts: int,
    ) -> pd.DataFrame:
        if start_ts >= end_ts:
            return pd.DataFrame()

        payload = self._get_json(
            "/v2/history/candles",
            params={
                "symbol": symbol,
                "resolution": resolution,
                "start": int(start_ts),
                "end": int(end_ts),
            },
        )
        if not payload or payload.get("success") is False:
            return pd.DataFrame()

        rows = payload.get("result") or []
        if not isinstance(rows, list) or not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows)
        if "time" in df.columns and "ts" not in df.columns:
            df = df.rename(columns={"time": "ts"})
        required = {"ts", "open", "high", "low", "close"}
        if not required.issubset(df.columns):
            return pd.DataFrame()

        for col in ("ts", "open", "high", "low", "close", "volume"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["ts", "open", "high", "low", "close"]).copy()
        if df.empty:
            return pd.DataFrame()

        df["ts"] = df["ts"].astype("int64")
        return df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)

    def fetch_history(
        self,
        symbol: str,
        timeframe: str,
        days: int = LOOKBACK_DAYS,
        warmup_candles: int = WARMUP_CANDLES,
    ) -> Tuple[pd.DataFrame, int]:
        """Paginates backwards to cover `days` plus warm-up candles for Supertrend."""
        api_resolution = RESOLUTION_MAP.get(timeframe)
        tf_seconds = TF_SECONDS.get(timeframe)
        if not api_resolution or not tf_seconds:
            print(f"[WARN] Unsupported timeframe: {timeframe}")
            return pd.DataFrame(), 0

        now_ts = int(datetime.now(timezone.utc).timestamp())
        window_start_ts = now_ts - (days * 24 * 3600)
        fetch_start_ts = max(0, window_start_ts - (warmup_candles * tf_seconds))

        chunk_span = tf_seconds * CHUNK_CANDLES
        end_ts = now_ts
        start_ts = max(fetch_start_ts, end_ts - chunk_span)

        total_needed = ((days * 24 * 3600) // tf_seconds) + warmup_candles
        max_pages = max(MAX_PAGINATION_PAGES, (total_needed // CHUNK_CANDLES) + 8)

        chunks: List[pd.DataFrame] = []
        empty_streak = 0

        for _ in range(max_pages):
            df_chunk = self.fetch_candles_chunk(symbol, api_resolution, start_ts, end_ts)
            if not df_chunk.empty:
                chunks.append(df_chunk)
                empty_streak = 0
            else:
                empty_streak += 1
                if empty_streak >= 3:
                    break

            if start_ts <= fetch_start_ts:
                break

            end_ts = start_ts - tf_seconds
            if end_ts <= fetch_start_ts:
                break
            start_ts = max(fetch_start_ts, end_ts - chunk_span)
            time.sleep(REQUEST_SLEEP_SEC)

        if not chunks:
            return pd.DataFrame(), window_start_ts

        df = (
            pd.concat(chunks, ignore_index=True)
            .sort_values("ts")
            .drop_duplicates("ts", keep="last")
            .reset_index(drop=True)
        )
        df["timestamp_ist"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
        return df, window_start_ts


def compute_supertrend(
    df: pd.DataFrame,
    period: int = SUPERTREND_PERIOD,
    multiplier: float = SUPERTREND_MULTIPLIER,
) -> pd.DataFrame:
    """
    Computes Supertrend(period, multiplier) using Wilder's RMA ATR and
    ratcheted upper/lower bands.
    """
    out = df.copy().reset_index(drop=True)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    close = out["close"].astype(float)

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    hl2 = (high + low) / 2.0

    basic_upper = hl2 + (multiplier * atr)
    basic_lower = hl2 - (multiplier * atr)

    n = len(out)
    final_upper = np.full(n, np.nan, dtype=float)
    final_lower = np.full(n, np.nan, dtype=float)
    direction = np.zeros(n, dtype=int)  # 1 = bullish, -1 = bearish
    st_line = np.full(n, np.nan, dtype=float)

    start = period
    if n <= start:
        out["supertrend"] = st_line
        out["st_dir"] = direction
        return out

    final_upper[start] = basic_upper.iloc[start]
    final_lower[start] = basic_lower.iloc[start]
    direction[start] = 1 if close.iloc[start] > final_upper[start] else -1
    st_line[start] = final_lower[start] if direction[start] == 1 else final_upper[start]

    for i in range(start + 1, n):
        bu = basic_upper.iloc[i]
        bl = basic_lower.iloc[i]
        c_prev = close.iloc[i - 1]
        c_curr = close.iloc[i]
        fu_prev = final_upper[i - 1]
        fl_prev = final_lower[i - 1]

        final_upper[i] = bu if (bu < fu_prev or c_prev > fu_prev) else fu_prev
        final_lower[i] = bl if (bl > fl_prev or c_prev < fl_prev) else fl_prev

        prev_dir = direction[i - 1]
        if prev_dir == -1 and c_curr > final_upper[i]:
            curr_dir = 1
        elif prev_dir == 1 and c_curr < final_lower[i]:
            curr_dir = -1
        else:
            curr_dir = prev_dir

        direction[i] = curr_dir
        st_line[i] = final_lower[i] if curr_dir == 1 else final_upper[i]

    out["supertrend"] = st_line
    out["st_dir"] = direction
    return out


# Filter signature: (prev_o, prev_c, curr_o, curr_c, curr_h, curr_l) -> bool
EngulfingFilter = Callable[[float, float, float, float, float, float], bool]


def _filter_strong_body(
    prev_o: float, prev_c: float, curr_o: float, curr_c: float, curr_h: float, curr_l: float
) -> bool:
    candle_range = curr_h - curr_l
    if candle_range <= 0:
        return False
    return abs(curr_c - curr_o) >= 0.60 * candle_range


def _filter_clear_dominance(
    prev_o: float, prev_c: float, curr_o: float, curr_c: float, curr_h: float, curr_l: float
) -> bool:
    prev_body = abs(prev_c - prev_o)
    if prev_body <= 0:
        return False
    return abs(curr_c - curr_o) > 1.50 * prev_body


def _filter_meaningful_move(
    prev_o: float, prev_c: float, curr_o: float, curr_c: float, curr_h: float, curr_l: float
) -> bool:
    if curr_o <= 0:
        return False
    return (abs(curr_c - curr_o) / curr_o) > 0.005


def get_active_filters() -> List[Tuple[str, EngulfingFilter]]:
    """Comment/uncomment any engulfing filter line below to A/B test."""
    return [
        # ("strong_body", _filter_strong_body),
        # ("clear_dominance", _filter_clear_dominance),
         ("meaningful_move", _filter_meaningful_move),
    ]


# Exit rule signature:
# (open_curr, high_curr, low_curr, close_curr, open_prev, high_prev, low_prev, close_prev, st_val, st_dir) -> bool
ExitRule = Callable[[float, float, float, float, float, float, float, float, float, int], bool]


def _exit_bull_close_lt_prev_close(
    o_c: float, h_c: float, l_c: float, c_c: float,
    o_p: float, h_p: float, l_p: float, c_p: float,
    st_val: float, st_dir: int,
) -> bool:
    return c_c < c_p


def _exit_bull_high_lt_prev_high(
    o_c: float, h_c: float, l_c: float, c_c: float,
    o_p: float, h_p: float, l_p: float, c_p: float,
    st_val: float, st_dir: int,
) -> bool:
    return h_c < h_p


def _exit_bull_supertrend_flip(
    o_c: float, h_c: float, l_c: float, c_c: float,
    o_p: float, h_p:
