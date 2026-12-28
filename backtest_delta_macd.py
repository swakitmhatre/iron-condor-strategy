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
}

TF_SECONDS: Dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "60m": 3600,
}

# Lookback & indicator warmup configuration
LOOKBACK_DAYS = 360
WARMUP_CANDLES = 600          # Enough for MACD(8,17,9), MACD(17,26,9), and ATR(14)
CHUNK_CANDLES = 1000          # Conservative chunk size for /v2/history/candles
MIN_PAGINATION_PAGES = 20
REQUEST_SLEEP_SEC = 0.25

# Capital & indicator parameters (swap to 17, 26, 9 whenever needed)
CAPITAL_PER_TRADE_INR = 100_000.0
MACD_FAST = 8
MACD_SLOW = 17
MACD_SIGNAL = 9
ATR_PERIOD = 14

# Volatility filter mode:
#   "atr_ratio" -> (|hist| / ATR(14)) > 1.0
#   "hist_pct"  -> (|hist| / close) * 100 > 0.05% for <= 15m, > 0.10% for <= 60m
ENTRY_VOL_FILTER_MODE = "atr_ratio"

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
       # "SOL",
       # "HYPE",
       # "WLD",
       # "ZCASH",
       # "SUI",
       # "PEPE",
       #"XRP",
        "BTC",
        "ETH",
    ]
    return {coin: SYMBOL_CANDIDATES[coin] for coin in selected_coins if coin in SYMBOL_CANDIDATES}


def get_active_timeframes() -> Tuple[str, ...]:
    """Comment/uncomment any timeframe below to include or exclude it from backtesting."""
    selected_tfs: List[str] = [
        #"5m",
        "15m",
        "30m",
        "60m",
    ]
    return tuple(tf for tf in selected_tfs if tf in RESOLUTION_MAP and tf in TF_SECONDS)


@dataclass
class TradeRecord:
    coin: str
    symbol: str
    timeframe: str
    trend: str          # "BULLISH_MACD" or "BEARISH_MACD"
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    exit_reason: str
    pnl_pct: float
    pnl_inr: float


class DeltaDataClient:
    """Fetches active Delta India perpetual symbols and historical OHLCV candles."""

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
                    body = resp.text[:300].replace("\n", " ")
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
        """Paginates backwards to cover `days` plus `warmup_candles` without truncation."""
        api_resolution = RESOLUTION_MAP.get(timeframe)
        tf_seconds = TF_SECONDS.get(timeframe)
        if not api_resolution or not tf_seconds:
            return pd.DataFrame(), 0

        now_ts = int(datetime.now(timezone.utc).timestamp())
        window_start_ts = now_ts - (days * 24 * 3600)
        fetch_start_ts = max(0, window_start_ts - (warmup_candles * tf_seconds))

        chunk_span = tf_seconds * CHUNK_CANDLES
        end_ts = now_ts
        start_ts = max(fetch_start_ts, end_ts - chunk_span)

        total_needed = ((days * 24 * 3600) // tf_seconds) + warmup_candles
        max_pages = max(MIN_PAGINATION_PAGES, (total_needed // CHUNK_CANDLES) + 10)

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


def compute_macd_and_atr(
    df: pd.DataFrame,
    fast: int = MACD_FAST,
    slow: int = MACD_SLOW,
    signal: int = MACD_SIGNAL,
    atr_period: int = ATR_PERIOD,
) -> pd.DataFrame:
    """Computes MACD(fast, slow, signal) and Wilder's RMA ATR(atr_period)."""
    out = df.copy().reset_index(drop=True)
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)

    ema_fast = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
    ema_slow = close.ewm(span=slow, adjust=False, min_periods=slow).mean()

    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    histogram = macd_line - signal_line

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / atr_period, adjust=False, min_periods=atr_period).mean()

    out["macd_line"] = macd_line
    out["signal_line"] = signal_line
    out["histogram"] = histogram
    out["atr"] = atr
    return out


# Predicate signature: (data, idx, timeframe) -> Optional[str] returning rule failure name or None
ConditionCheck = Callable[[pd.DataFrame, int, str], Optional[str]]


def passes_volatility_filter(
    hist: float,
    atr: float,
    close_price: float,
    timeframe: str,
    mode: str = ENTRY_VOL_FILTER_MODE,
) -> bool:
    """
    Modular entry/exit volatility filter:
      - atr_ratio: (|hist| / ATR(14)) > 0.8
      - hist_pct:  (|hist| / close) * 100 > 0.05% for <= 15m, > 0.10% for <= 60m
    """
    abs_hist = abs(hist)
    if mode == "hist_pct":
        if close_price <= 0:
            return False
        hist_pct = (abs_hist / close_price) * 100.0
        threshold = 0.05 if TF_SECONDS.get(timeframe, 3600) <= 900 else 0.10
        return hist_pct > threshold

    if np.isnan(atr) or atr <= 0:
        return False
    return (abs_hist / atr) > 0.8


def check_bearish_macd_conditions(df: pd.DataFrame, idx: int, timeframe: str) -> List[str]:
    """Returns list of failed condition names for Bearish MACD. Empty list = ALL passed."""
    if idx < 2:
        return ["insufficient_history"]

    macd_curr = float(df["macd_line"].iloc[idx])
    sig_curr = float(df["signal_line"].iloc[idx])
    h0 = float(df["histogram"].iloc[idx])
    h1 = float(df["histogram"].iloc[idx - 1])
    h2 = float(df["histogram"].iloc[idx - 2])
    atr = float(df["atr"].iloc[idx])
    close_curr = float(df["close"].iloc[idx])

    if any(np.isnan(v) for v in (macd_curr, sig_curr, h0, h1, h2)):
        return ["nan_indicator"]

    failed: List[str] = []
    if not (macd_curr < sig_curr):
        failed.append("macd_lt_signal")
    if not (macd_curr < 0.0):
        failed.append("macd_lt_zero")
    if not (h0 < 0.0):
        failed.append("hist_negative")
    if not passes_volatility_filter(h0, atr, close_curr, timeframe):
        failed.append("vol_filter")
    if not (h0 < h1 < h2):
        failed.append("hist_falling_3bars")
    return failed


def check_bullish_macd_conditions(df: pd.DataFrame, idx: int, timeframe: str) -> List[str]:
    """Returns list of failed condition names for Bullish MACD. Empty list = ALL passed."""
    if idx < 2:
        return ["insufficient_history"]

    macd_curr = float(df["macd_line"].iloc[idx])
    sig_curr = float(df["signal_line"].iloc[idx])
    h0 = float(df["histogram"].iloc[idx])
    h1 = float(df["histogram"].iloc[idx - 1])
    h2 = float(df["histogram"].iloc[idx - 2])
    atr = float(df["atr"].iloc[idx])
    close_curr = float(df["close"].iloc[idx])

    if any(np.isnan(v) for v in (macd_curr, sig_curr, h0, h1, h2)):
        return ["nan_indicator"]

    failed: List[str] = []
    if not (macd_curr > sig_curr):
        failed.append("macd_gt_signal")
    if not (macd_curr > 0.0):
        failed.append("macd_gt_zero")
    if not (h0 > 0.0):
        failed.append("hist_positive")
    if not passes_volatility_filter(h0, atr, close_curr, timeframe):
        failed.append("vol_filter")
    if not (h0 > h1 > h2):
        failed.append("hist_rising_3bars")
    return failed


def backtest_coin_timeframe(
    coin: str,
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    window_start_ts: int,
    capital_inr: float = CAPITAL_PER_TRADE_INR,
) -> List[TradeRecord]:
    min_bars = max(MACD_SLOW, ATR_PERIOD) + MACD_SIGNAL + 3
    if df.empty or len(df) < min_bars:
        return []

    data = compute_macd_and_atr(df)
    window_indices = data.index[data["ts"] >= int(window_start_ts)].tolist()
    if not window_indices:
        return []

    start_idx = max(window_indices[0], 2)
    trades: List[TradeRecord] = []
    position: Optional[Dict[str, object]] = None

    for i in range(start_idx, len(data)):
        close_curr = float(data["close"].iloc[i])
        if close_curr <= 0:
            continue
        ts_str = data["timestamp_ist"].iloc[i].strftime("%Y-%m-%d %H:%M IST")

        if position is None:
            if not check_bullish_macd_conditions(data, i, timeframe):
                position = {"trend": "BULLISH_MACD", "entry_time": ts_str, "entry_price": close_curr}
            elif not check_bearish_macd_conditions(data, i, timeframe):
                position = {"trend": "BEARISH_MACD", "entry_time": ts_str, "entry_price": close_curr}
        else:
            trend = str(position["trend"])
            entry_price = float(position["entry_price"])
            failed = (
                check_bullish_macd_conditions(data, i, timeframe)
                if trend == "BULLISH_MACD"
                else check_bearish_macd_conditions(data, i, timeframe)
            )
            if failed:
                pnl_pct = (
                    ((close_curr - entry_price) / entry_price) * 100.0
                    if trend == "BULLISH_MACD"
                    else ((entry_price - close_curr) / entry_price) * 100.0
                )
                pnl_inr = capital_inr * (pnl_pct / 100.0)
                trades.append(
                    TradeRecord(
                        coin=coin,
                        symbol=symbol,
                        timeframe=timeframe,
                        trend=trend,
                        entry_time=str(position["entry_time"]),
                        exit_time=ts_str,
                        entry_price=entry_price,
                        exit_price=close_curr,
                        exit_reason="|".join(failed),
                        pnl_pct=round(pnl_pct, 2),
                        pnl_inr=round(pnl_inr, 2),
                    )
                )
                position = None

    return trades


def print_coin_tables(
    results: Dict[str, Dict[str, List[TradeRecord]]],
    timeframes: Tuple[str, ...],
) -> None:
    print(
        f"\nMACD({MACD_FAST},{MACD_SLOW},{MACD_SIGNAL}) | ATR({ATR_PERIOD}) | "
        f"Filter={ENTRY_VOL_FILTER_MODE} | Lookback={LOOKBACK_DAYS}d | Capital=INR {CAPITAL_PER_TRADE_INR:,.0f}"
    )
    tf_order = {tf: idx for idx, tf in enumerate(timeframes)}

    for coin, tf_map in results.items():
        print(f"\n{'=' * 112}")
        print(f"COIN: {coin}")
        print(f"{'=' * 112}")

        rows: List[Dict[str, object]] = []
        for tf in timeframes:
            for tr in tf_map.get(tf) or []:
                rows.append(
                    {
                        "timeframe": tr.timeframe,
                        "coin": tr.coin,
                        "trend": tr.trend,
                        "entry_time": tr.entry_time,
                        "exit_time": tr.exit_time,
                        "pnl_%": f"{tr.pnl_pct:+.2f}%",
                        "pnl_inr": f"{tr.pnl_inr:+,.2f}",
                        "exit_reason": tr.exit_reason,
                    }
                )

        if not rows:
            print("No completed trades in the evaluated window.")
        else:
            df_trades = pd.DataFrame(rows)
            df_trades["_order"] = df_trades["timeframe"].map(tf_order)
            df_trades = df_trades.sort_values(["_order", "entry_time"]).drop(columns=["_order"])
            #print(df_trades.to_string(index=False))

        summary_rows: List[Dict[str, object]] = []
        total_trades = 0
        total_pnl_pct = 0.0
        total_pnl_inr = 0.0

        for tf in timeframes:
            tf_trades = tf_map.get(tf) or []
            cnt = len(tf_trades)
            pct = sum(t.pnl_pct for t in tf_trades)
            inr = sum(t.pnl_inr for t in tf_trades)
            total_trades += cnt
            total_pnl_pct += pct
            total_pnl_inr += inr
            summary_rows.append(
                {
                    "coin": coin,
                    "timeframe": tf,
                    "total_trades": cnt,
                    "total_pnl_%": f"{pct:+.2f}%",
                    "total_pnl_inr": f"{inr:+,.2f}",
                }
            )

        summary_rows.append(
            {
                "coin": coin,
                "timeframe": "ALL",
                "total_trades": total_trades,
                "total_pnl_%": f"{total_pnl_pct:+.2f}%",
                "total_pnl_inr": f"{total_pnl_inr:+,.2f}",
            }
        )
        print(f"{'-' * 112}")
        print(f"SUMMARY BY TIMEFRAME ({coin}):")
        print(pd.DataFrame(summary_rows).to_string(index=False))


def run_backtest() -> None:
    symbol_candidates = get_active_symbol_candidates()
    timeframes = get_active_timeframes()
    if not symbol_candidates or not timeframes:
        print("[WARN] No active symbols or timeframes enabled.")
        return

    client = DeltaDataClient()
    active_symbols = client.get_active_perpetual_symbols()
    if not active_symbols:
        print("[WARN] No active perpetual symbols returned by Delta India API.")
        return

    results: Dict[str, Dict[str, List[TradeRecord]]] = {}
    for coin, candidates in symbol_candidates.items():
        matched = next((s for s in candidates if s in active_symbols), None)
        if not matched:
            print(f"[SKIP] {coin}: no active symbol matched {candidates}.")
            continue

        results[coin] = {}
        for tf in timeframes:
            try:
                df, window_start_ts = client.fetch_history(matched, tf)
                results[coin][tf] = backtest_coin_timeframe(coin, matched, tf, df, window_start_ts)
            except Exception as exc:
                print(f"[ERROR] {coin} ({matched}) {tf}: {exc}")
                results[coin][tf] = []

    print_coin_tables(results, timeframes)


if __name__ == "__main__":
    run_backtest()
