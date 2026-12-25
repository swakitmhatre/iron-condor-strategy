from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

DELTA_BASE_URL = "https://api.india.delta.exchange"
TIMEFRAMES = ("5m", "15m", "30m", "60m")
CAPITAL_PER_TRADE_INR = 100_000.0
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 1.0
WARMUP_CANDLES = 300          # Recommended >= 250-300 for RMA/Supertrend convergence
BACKTEST_CANDLES = 400        # Evaluated window after warmup
REQUEST_SLEEP_SEC = 0.25

# Requested coin aliases -> Delta India candidate symbols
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
    """Fetches active Delta India perpetual symbols and historical OHLCV candles."""

    def __init__(self, base_url: str = DELTA_BASE_URL, timeout: int = 20) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def get_active_perpetual_symbols(self) -> set[str]:
        url = f"{self.base_url}/v2/products"
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("result") or []
        active: set[str] = set()
        for row in rows:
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
        url = f"{self.base_url}/v2/history/candles"
        params = {
            "symbol": symbol,
            "resolution": resolution,
            "start": int(start_ts),
            "end": int(end_ts),
        }
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        rows = (resp.json() or {}).get("result") or []
        if not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows)
        rename_map = {"time": "ts"}
        df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})
        required = {"ts", "open", "high", "low", "close"}
        if not required.issubset(df.columns):
            return pd.DataFrame()

        for col in ("ts", "open", "high", "low", "close", "volume"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["ts", "open", "high", "low", "close"]).copy()
        df["ts"] = df["ts"].astype("int64")
        return df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)

    def fetch_history(
        self,
        symbol: str,
        timeframe: str,
        total_candles: int = WARMUP_CANDLES + BACKTEST_CANDLES,
    ) -> pd.DataFrame:
        """Paginates backwards from now so Supertrend has full warm-up history."""
        tf_seconds = {"5m": 300, "15m": 900, "30m": 1800, "60m": 3600}[timeframe]
        now_ts = int(datetime.now(timezone.utc).timestamp())
        chunk_span = tf_seconds * 1500
        end_ts = now_ts
        start_ts = end_ts - chunk_span

        chunks: List[pd.DataFrame] = []
        for _ in range(4):
            df_chunk = self.fetch_candles_chunk(symbol, timeframe, start_ts, end_ts)
            if not df_chunk.empty:
                chunks.append(df_chunk)
            end_ts = start_ts - tf_seconds
            start_ts = end_ts - chunk_span
            time.sleep(REQUEST_SLEEP_SEC)

            merged_len = len(pd.concat(chunks, ignore_index=True).drop_duplicates("ts")) if chunks else 0
            if merged_len >= total_candles:
                break

        if not chunks:
            return pd.DataFrame()

        df = (
            pd.concat(chunks, ignore_index=True)
            .sort_values("ts")
            .drop_duplicates("ts", keep="last")
            .tail(total_candles)
            .reset_index(drop=True)
        )
        df["timestamp_ist"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
        return df


def compute_supertrend(
    df: pd.DataFrame,
    period: int = SUPERTREND_PERIOD,
    multiplier: float = SUPERTREND_MULTIPLIER,
) -> pd.DataFrame:
    """
    Computes Supertrend(period, multiplier) using Wilder's RMA ATR and
    TradingView/Delta-style band ratcheting.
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

    # Wilder's RMA (alpha = 1 / period), matching Pine Script ta.atr()
    atr = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    hl2 = (high + low) / 2.0

    basic_upper = hl2 + (multiplier * atr)
    basic_lower = hl2 - (multiplier * atr)

    n = len(out)
    final_upper = np.full(n, np.nan, dtype=float)
    final_lower = np.full(n, np.nan, dtype=float)
    direction = np.zeros(n, dtype=int)  # 1 = bullish (uptrend), -1 = bearish (downtrend)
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


def detect_engulfing(df: pd.DataFrame, idx: int) -> Optional[str]:
    """
    Returns 'BULLISH_ENGULFING', 'BEARISH_ENGULFING', or None at candle `idx`
    using `idx - 1` as the prior candle.
    """
    if idx < 1:
        return None
    prev_o, prev_c = float(df["open"].iloc[idx - 1]), float(df["close"].iloc[idx - 1])
    curr_o, curr_c = float(df["open"].iloc[idx]), float(df["close"].iloc[idx])

    prev_bear = prev_c < prev_o
    prev_bull = prev_c > prev_o
    curr_bull = curr_c > curr_o
    curr_bear = curr_c < curr_o

    if prev_bear and curr_bull and curr_o <= prev_c and curr_c >= prev_o and (curr_c - curr_o) > (prev_o - prev_c):
        return "BULLISH_ENGULFING"
    if prev_bull and curr_bear and curr_o >= prev_c and curr_c <= prev_o and (curr_o - curr_c) > (prev_c - prev_o):
        return "BEARISH_ENGULFING"
    return None


def backtest_coin_timeframe(
    coin: str,
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    capital_inr: float = CAPITAL_PER_TRADE_INR,
) -> List[TradeRecord]:
    min_needed = SUPERTREND_PERIOD + WARMUP_CANDLES + 2
    if df.empty or len(df) < min_needed:
        return []

    data = compute_supertrend(df, SUPERTREND_PERIOD, SUPERTREND_MULTIPLIER)
    trades: List[TradeRecord] = []

    in_position: Optional[Dict[str, object]] = None
    start_eval_idx = max(WARMUP_CANDLES, SUPERTREND_PERIOD + 1)

    for i in range(start_eval_idx, len(data)):
        close_curr = float(data["close"].iloc[i])
        close_prev = float(data["close"].iloc[i - 1])
        st_curr = data["supertrend"].iloc[i]
        ts_str = data["timestamp_ist"].iloc[i].strftime("%Y-%m-%d %H:%M IST")

        if np.isnan(st_curr):
            continue

        if in_position is None:
            pattern = detect_engulfing(data, i)
            if pattern == "BULLISH_ENGULFING" and close_curr > float(st_curr):
                in_position = {
                    "trend": "BULLISH_ENGULFING",
                    "entry_idx": i,
                    "entry_time": ts_str,
                    "entry_price": close_curr,
                }
            elif pattern == "BEARISH_ENGULFING" and close_curr < float(st_curr):
                in_position = {
                    "trend": "BEARISH_ENGULFING",
                    "entry_idx": i,
                    "entry_time": ts_str,
                    "entry_price": close_curr,
                }
        else:
            trend = str(in_position["trend"])
            entry_price = float(in_position["entry_price"])
            should_exit = (
                (trend == "BULLISH_ENGULFING" and close_curr < close_prev)
                or (trend == "BEARISH_ENGULFING" and close_curr > close_prev)
            )
            if should_exit:
                if trend == "BULLISH_ENGULFING":
                    pnl_pct = ((close_curr - entry_price) / entry_price) * 100.0
                else:
                    pnl_pct = ((entry_price - close_curr) / entry_price) * 100.0

                pnl_inr = capital_inr * (pnl_pct / 100.0)
                trades.append(
                    TradeRecord(
                        coin=coin,
                        symbol=symbol,
                        timeframe=timeframe,
                        trend=trend,
                        entry_time=str(in_position["entry_time"]),
                        exit_time=ts_str,
                        entry_price=entry_price,
                        exit_price=close_curr,
                        pnl_pct=round(pnl_pct, 2),
                        pnl_inr=round(pnl_inr, 2),
                    )
                )
                in_position = None

    return trades


def print_tables_by_coin_and_timeframe(
    results: Dict[str, Dict[str, List[TradeRecord]]],
) -> None:
    """Prints a separate table for each coin, grouped by timeframe sequence (5m -> 15m -> 30m -> 60m)."""
    for coin, tf_map in results.items():
        print(f"\n{'=' * 96}")
        print(f"COIN: {coin}")
        print(f"{'=' * 96}")

        rows: List[Dict[str, object]] = []
        for tf in TIMEFRAMES:
            for tr in tf_map.get(tf, []):
                rows.append(
                    {
                        "timeframe": tr.timeframe,
                        "coin": tr.coin,
                        "trend": tr.trend,
                        "entry_time": tr.entry_time,
                        "exit_time": tr.exit_time,
                        "pnl_%": f"{tr.pnl_pct:+.2f}%",
                        "pnl_inr": f"{tr.pnl_inr:+,.2f}",
                    }
                )

        if not rows:
            print("No completed trades in the evaluated window.")
            continue

        table_df = pd.DataFrame(rows)
        table_df["tf_order"] = table_df["timeframe"].map({tf: idx for idx, tf in enumerate(TIMEFRAMES)})
        table_df = table_df.sort_values(["tf_order", "entry_time"]).drop(columns=["tf_order"])
        print(table_df.to_string(index=False))


def run_backtest() -> None:
    client = DeltaDataClient()
    active_symbols = client.get_active_perpetual_symbols()
    all_results: Dict[str, Dict[str, List[TradeRecord]]] = {}

    for coin, candidates in SYMBOL_CANDIDATES.items():
        matched_symbol = next((s for s in candidates if s in active_symbols), None)
        if not matched_symbol:
            print(f"[SKIP] {coin}: no active perpetual symbol found on Delta India ({candidates}).")
            continue

        all_results[coin] = {}
        for tf in TIMEFRAMES:
            df = client.fetch_history(
                symbol=matched_symbol,
                timeframe=tf,
                total_candles=WARMUP_CANDLES + BACKTEST_CANDLES,
            )
            trades = backtest_coin_timeframe(
                coin=coin,
                symbol=matched_symbol,
                timeframe=tf,
                df=df,
                capital_inr=CAPITAL_PER_TRADE_INR,
            )
            all_results[coin][tf] = trades

    print_tables_by_coin_and_timeframe(all_results)


if __name__ == "__main__":
    run_backtest()
