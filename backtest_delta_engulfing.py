from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import requests

DELTA_BASE_URL = "https://api.india.delta.exchange"from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import requests

DELTA_BASE_URL = "https://api.india.delta.exchange"
TIMEFRAMES: Tuple[str, ...] = ("5m", "15m", "30m", "60m")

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

CAPITAL_PER_TRADE_INR = 100_000.0
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 1.0

# Wilder RMA ATR needs warm-up history so Supertrend(10, 1) aligns with charting feeds.
WARMUP_CANDLES = 300
BACKTEST_CANDLES = 400
CHUNK_CANDLES = 450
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
        total_candles: int = WARMUP_CANDLES + BACKTEST_CANDLES,
    ) -> pd.DataFrame:
        """Paginates backwards from current UTC time using Delta's valid resolution syntax."""
        api_resolution = RESOLUTION_MAP.get(timeframe)
        tf_seconds = TF_SECONDS.get(timeframe)
        if not api_resolution or not tf_seconds:
            print(f"[WARN] Unsupported timeframe: {timeframe}")
            return pd.DataFrame()

        now_ts = int(datetime.now(timezone.utc).timestamp())
        chunk_span = tf_seconds * CHUNK_CANDLES
        end_ts = now_ts
        start_ts = max(0, end_ts - chunk_span)

        chunks: List[pd.DataFrame] = []
        max_pages = max(2, (total_candles // CHUNK_CANDLES) + 3)

        for _ in range(max_pages):
            df_chunk = self.fetch_candles_chunk(symbol, api_resolution, start_ts, end_ts)
            if not df_chunk.empty:
                chunks.append(df_chunk)

            end_ts = start_ts - tf_seconds
            if end_ts <= 0:
                break
            start_ts = max(0, end_ts - chunk_span)
            time.sleep(REQUEST_SLEEP_SEC)

            if chunks:
                merged_len = len(pd.concat(chunks, ignore_index=True).drop_duplicates("ts"))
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
    """
    Comment/uncomment any filter line below to A/B test its effect without
    changing any other code.
    """
    filters: List[Tuple[str, EngulfingFilter]] = [
        # ("strong_body", _filter_strong_body),
        # ("clear_dominance", _filter_clear_dominance),
        # ("meaningful_move", _filter_meaningful_move),
    ]
    return filters


def detect_engulfing(
    df: pd.DataFrame,
    idx: int,
    active_filters: Optional[List[Tuple[str, EngulfingFilter]]] = None,
) -> Optional[str]:
    """Detects bullish or bearish engulfing at candle `idx` relative to `idx - 1`."""
    if idx < 1:
        return None

    prev_o = float(df["open"].iloc[idx - 1])
    prev_c = float(df["close"].iloc[idx - 1])
    curr_o = float(df["open"].iloc[idx])
    curr_c = float(df["close"].iloc[idx])
    curr_h = float(df["high"].iloc[idx])
    curr_l = float(df["low"].iloc[idx])

    prev_bear = prev_c < prev_o
    prev_bull = prev_c > prev_o
    curr_bull = curr_c > curr_o
    curr_bear = curr_c < curr_o

    pattern: Optional[str] = None
    if (
        prev_bear
        and curr_bull
        and curr_o <= prev_c
        and curr_c >= prev_o
        and (curr_c - curr_o) > (prev_o - prev_c)
    ):
        pattern = "BULLISH_ENGULFING"
    elif (
        prev_bull
        and curr_bear
        and curr_o >= prev_c
        and curr_c <= prev_o
        and (curr_o - curr_c) > (prev_c - prev_o)
    ):
        pattern = "BEARISH_ENGULFING"

    if pattern is None:
        return None

    filters = active_filters if active_filters is not None else get_active_filters()
    for _, fn in filters:
        if not fn(prev_o, prev_c, curr_o, curr_c, curr_h, curr_l):
            return None

    return pattern


def backtest_coin_timeframe(
    coin: str,
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    capital_inr: float = CAPITAL_PER_TRADE_INR,
    active_filters: Optional[List[Tuple[str, EngulfingFilter]]] = None,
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

        if np.isnan(st_curr) or close_curr <= 0:
            continue

        if in_position is None:
            pattern = detect_engulfing(data, i, active_filters=active_filters)
            if pattern == "BULLISH_ENGULFING" and close_curr > float(st_curr):
                in_position = {
                    "trend": "BULLISH_ENGULFING",
                    "entry_time": ts_str,
                    "entry_price": close_curr,
                }
            elif pattern == "BEARISH_ENGULFING" and close_curr < float(st_curr):
                in_position = {
                    "trend": "BEARISH_ENGULFING",
                    "entry_time": ts_str,
                    "entry_price": close_curr,
                }
        else:
            trend = str(in_position["trend"])
            entry_price = float(in_position["entry_price"])
            if entry_price <= 0:
                in_position = None
                continue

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
    active_filter_names: List[str],
) -> None:
    """Prints a separate table for each coin, grouped by timeframe, with per-timeframe totals."""
    filter_label = ", ".join(active_filter_names) if active_filter_names else "NONE (baseline)"
    print(f"\nACTIVE ENGULFING FILTERS: {filter_label}")

    for coin, tf_map in results.items():
        print(f"\n{'=' * 96}")
        print(f"COIN: {coin}")
        print(f"{'=' * 96}")

        rows: List[Dict[str, object]] = []
        for tf in TIMEFRAMES:
            tf_trades = tf_map.get(tf) or []
            for tr in tf_trades:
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
        else:
            table_df = pd.DataFrame(rows)
            table_df["tf_order"] = table_df["timeframe"].map({tf: idx for idx, tf in enumerate(TIMEFRAMES)})
            table_df = table_df.sort_values(["tf_order", "entry_time"]).drop(columns=["tf_order"])
            print(table_df.to_string(index=False))

        summary_rows: List[Dict[str, object]] = []
        grand_trades = 0
        grand_pnl_pct = 0.0
        grand_pnl_inr = 0.0

        for tf in TIMEFRAMES:
            tf_trades = tf_map.get(tf) or []
            tf_count = len(tf_trades)
            tf_pnl_pct = sum(float(tr.pnl_pct) for tr in tf_trades)
            tf_pnl_inr = sum(float(tr.pnl_inr) for tr in tf_trades)

            grand_trades += tf_count
            grand_pnl_pct += tf_pnl_pct
            grand_pnl_inr += tf_pnl_inr

            summary_rows.append(
                {
                    "coin": coin,
                    "timeframe": tf,
                    "total_trades": tf_count,
                    "total_pnl_%": f"{tf_pnl_pct:+.2f}%",
                    "total_pnl_inr": f"{tf_pnl_inr:+,.2f}",
                }
            )

        summary_rows.append(
            {
                "coin": coin,
                "timeframe": "ALL",
                "total_trades": grand_trades,
                "total_pnl_%": f"{grand_pnl_pct:+.2f}%",
                "total_pnl_inr": f"{grand_pnl_inr:+,.2f}",
            }
        )

        print(f"{'-' * 96}")
        print(f"SUMMARY BY TIMEFRAME ({coin}):")
        print(pd.DataFrame(summary_rows).to_string(index=False))


def run_backtest() -> None:
    try:
        active_filters = get_active_filters()
        active_filter_names = [name for name, _ in active_filters]

        client = DeltaDataClient()
        active_symbols = client.get_active_perpetual_symbols()
        if not active_symbols:
            print("[WARN] No active perpetual symbols returned by Delta India API.")
            return

        all_results: Dict[str, Dict[str, List[TradeRecord]]] = {}

        for coin, candidates in SYMBOL_CANDIDATES.items():
            matched_symbol = next((s for s in candidates if s in active_symbols), None)
            if not matched_symbol:
                print(f"[SKIP] {coin}: no active perpetual symbol found on Delta India ({candidates}).")
                continue

            all_results[coin] = {}
            for tf in TIMEFRAMES:
                try:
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
                        active_filters=active_filters,
                    )
                    all_results[coin][tf] = trades
                except Exception as exc:
                    print(f"[ERROR] {coin} ({matched_symbol}) {tf} failed: {exc}")
                    all_results[coin][tf] = []

        print_tables_by_coin_and_timeframe(all_results, active_filter_names)
    except Exception as exc:
        print(f"[FATAL] Backtest run aborted safely: {exc}")


if __name__ == "__main__":
    run_backtest()

TIMEFRAMES: Tuple[str, ...] = ("5m", "15m", "30m", "60m")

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

CAPITAL_PER_TRADE_INR = 100_000.0
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 1.0

# Wilder RMA ATR needs warm-up history so Supertrend(10, 1) aligns with charting feeds.
WARMUP_CANDLES = 300
BACKTEST_CANDLES = 400
CHUNK_CANDLES = 450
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
        total_candles: int = WARMUP_CANDLES + BACKTEST_CANDLES,
    ) -> pd.DataFrame:
        """Paginates backwards from current UTC time using Delta's valid resolution syntax."""
        api_resolution = RESOLUTION_MAP.get(timeframe)
        tf_seconds = TF_SECONDS.get(timeframe)
        if not api_resolution or not tf_seconds:
            print(f"[WARN] Unsupported timeframe: {timeframe}")
            return pd.DataFrame()

        now_ts = int(datetime.now(timezone.utc).timestamp())
        chunk_span = tf_seconds * CHUNK_CANDLES
        end_ts = now_ts
        start_ts = max(0, end_ts - chunk_span)

        chunks: List[pd.DataFrame] = []
        max_pages = max(2, (total_candles // CHUNK_CANDLES) + 3)

        for _ in range(max_pages):
            df_chunk = self.fetch_candles_chunk(symbol, api_resolution, start_ts, end_ts)
            if not df_chunk.empty:
                chunks.append(df_chunk)

            end_ts = start_ts - tf_seconds
            if end_ts <= 0:
                break
            start_ts = max(0, end_ts - chunk_span)
            time.sleep(REQUEST_SLEEP_SEC)

            if chunks:
                merged_len = len(pd.concat(chunks, ignore_index=True).drop_duplicates("ts"))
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


def detect_engulfing(df: pd.DataFrame, idx: int) -> Optional[str]:
    """Detects bullish or bearish engulfing at candle `idx` relative to `idx - 1`."""
    if idx < 1:
        return None
    prev_o, prev_c = float(df["open"].iloc[idx - 1]), float(df["close"].iloc[idx - 1])
    curr_o, curr_c = float(df["open"].iloc[idx]), float(df["close"].iloc[idx])

    prev_bear = prev_c < prev_o
    prev_bull = prev_c > prev_o
    curr_bull = curr_c > curr_o
    curr_bear = curr_c < curr_o

    if (
        prev_bear
        and curr_bull
        and curr_o <= prev_c
        and curr_c >= prev_o
        and (curr_c - curr_o) > (prev_o - prev_c)
    ):
        return "BULLISH_ENGULFING"
    if (
        prev_bull
        and curr_bear
        and curr_o >= prev_c
        and curr_c <= prev_o
        and (curr_o - curr_c) > (prev_c - prev_o)
    ):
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

        if np.isnan(st_curr) or close_curr <= 0:
            continue

        if in_position is None:
            pattern = detect_engulfing(data, i)
            if pattern == "BULLISH_ENGULFING" and close_curr > float(st_curr):
                in_position = {
                    "trend": "BULLISH_ENGULFING",
                    "entry_time": ts_str,
                    "entry_price": close_curr,
                }
            elif pattern == "BEARISH_ENGULFING" and close_curr < float(st_curr):
                in_position = {
                    "trend": "BEARISH_ENGULFING",
                    "entry_time": ts_str,
                    "entry_price": close_curr,
                }
        else:
            trend = str(in_position["trend"])
            entry_price = float(in_position["entry_price"])
            if entry_price <= 0:
                in_position = None
                continue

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
    """Prints a separate table for each coin, grouped by timeframe, with per-timeframe totals."""
    for coin, tf_map in results.items():
        print(f"\n{'=' * 96}")
        print(f"COIN: {coin}")
        print(f"{'=' * 96}")

        rows: List[Dict[str, object]] = []
        for tf in TIMEFRAMES:
            tf_trades = tf_map.get(tf) or []
            for tr in tf_trades:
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
        else:
            table_df = pd.DataFrame(rows)
            table_df["tf_order"] = table_df["timeframe"].map({tf: idx for idx, tf in enumerate(TIMEFRAMES)})
            table_df = table_df.sort_values(["tf_order", "entry_time"]).drop(columns=["tf_order"])
            print(table_df.to_string(index=False))

        summary_rows: List[Dict[str, object]] = []
        grand_trades = 0
        grand_pnl_pct = 0.0
        grand_pnl_inr = 0.0

        for tf in TIMEFRAMES:
            tf_trades = tf_map.get(tf) or []
            tf_count = len(tf_trades)
            tf_pnl_pct = sum(float(tr.pnl_pct) for tr in tf_trades)
            tf_pnl_inr = sum(float(tr.pnl_inr) for tr in tf_trades)

            grand_trades += tf_count
            grand_pnl_pct += tf_pnl_pct
            grand_pnl_inr += tf_pnl_inr

            summary_rows.append(
                {
                    "coin": coin,
                    "timeframe": tf,
                    "total_trades": tf_count,
                    "total_pnl_%": f"{tf_pnl_pct:+.2f}%",
                    "total_pnl_inr": f"{tf_pnl_inr:+,.2f}",
                }
            )

        summary_rows.append(
            {
                "coin": coin,
                "timeframe": "ALL",
                "total_trades": grand_trades,
                "total_pnl_%": f"{grand_pnl_pct:+.2f}%",
                "total_pnl_inr": f"{grand_pnl_inr:+,.2f}",
            }
        )

        print(f"{'-' * 96}")
        print(f"SUMMARY BY TIMEFRAME ({coin}):")
        print(pd.DataFrame(summary_rows).to_string(index=False))


def run_backtest() -> None:
    try:
        client = DeltaDataClient()
        active_symbols = client.get_active_perpetual_symbols()
        if not active_symbols:
            print("[WARN] No active perpetual symbols returned by Delta India API.")
            return

        all_results: Dict[str, Dict[str, List[TradeRecord]]] = {}

        for coin, candidates in SYMBOL_CANDIDATES.items():
            matched_symbol = next((s for s in candidates if s in active_symbols), None)
            if not matched_symbol:
                print(f"[SKIP] {coin}: no active perpetual symbol found on Delta India ({candidates}).")
                continue

            all_results[coin] = {}
            for tf in TIMEFRAMES:
                try:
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
                except Exception as exc:
                    print(f"[ERROR] {coin} ({matched_symbol}) {tf} failed: {exc}")
                    all_results[coin][tf] = []

        print_tables_by_coin_and_timeframe(all_results)
    except Exception as exc:
        print(f"[FATAL] Backtest run aborted safely: {exc}")


if __name__ == "__main__":
    run_backtest()
