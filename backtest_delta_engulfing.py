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
    o_p: float, h_p: float, l_p: float, c_p: float,
    st_val: float, st_dir: int,
) -> bool:
    if np.isnan(st_val):
        return False
    return st_dir == -1 or c_c < st_val


def _exit_bear_close_gt_prev_close(
    o_c: float, h_c: float, l_c: float, c_c: float,
    o_p: float, h_p: float, l_p: float, c_p: float,
    st_val: float, st_dir: int,
) -> bool:
    return c_c > c_p


def _exit_bear_low_gt_prev_low(
    o_c: float, h_c: float, l_c: float, c_c: float,
    o_p: float, h_p: float, l_p: float, c_p: float,
    st_val: float, st_dir: int,
) -> bool:
    return l_c > l_p


def _exit_bear_supertrend_flip(
    o_c: float, h_c: float, l_c: float, c_c: float,
    o_p: float, h_p: float, l_p: float, c_p: float,
    st_val: float, st_dir: int,
) -> bool:
    if np.isnan(st_val):
        return False
    return st_dir == 1 or c_c > st_val


def get_active_exit_rules() -> Dict[str, List[Tuple[str, ExitRule]]]:
    """
    Comment/uncomment any exit rule below to compare:
      1. Close-based exits
      2. High/Low-based exits
      3. Supertrend-based exits
    Within each side, active rules combine with OR (any triggered rule exits).
    """
    return {
        "BULLISH_ENGULFING": [
            ("close_lt_prev_close", _exit_bull_close_lt_prev_close),
            # ("high_lt_prev_high", _exit_bull_high_lt_prev_high),
            # ("supertrend_bearish_flip", _exit_bull_supertrend_flip),
        ],
        "BEARISH_ENGULFING": [
            ("close_gt_prev_close", _exit_bear_close_gt_prev_close),
            # ("low_gt_prev_low", _exit_bear_low_gt_prev_low),
            # ("supertrend_bullish_flip", _exit_bear_supertrend_flip),
        ],
    }


def detect_engulfing(
    df: pd.DataFrame,
    idx: int,
    active_filters: Optional[List[Tuple[str, EngulfingFilter]]] = None,
) -> Optional[str]:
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


def evaluate_exit(
    trend: str,
    bar: Tuple[float, float, float, float, float, float, float, float, float, int],
    exit_rules: Dict[str, List[Tuple[str, ExitRule]]],
) -> Optional[str]:
    triggered: List[str] = []
    for name, rule_fn in exit_rules.get(trend, []):
        if rule_fn(*bar):
            triggered.append(name)
    return "|".join(triggered) if triggered else None


def backtest_coin_timeframe(
    coin: str,
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    window_start_ts: int,
    capital_inr: float = CAPITAL_PER_TRADE_INR,
    active_filters: Optional[List[Tuple[str, EngulfingFilter]]] = None,
    exit_rules: Optional[Dict[str, List[Tuple[str, ExitRule]]]] = None,
) -> List[TradeRecord]:
    if df.empty or len(df) < SUPERTREND_PERIOD + 2:
        return []

    rules = exit_rules if exit_rules is not None else get_active_exit_rules()
    data = compute_supertrend(df, SUPERTREND_PERIOD, SUPERTREND_MULTIPLIER)
    trades: List[TradeRecord] = []

    window_indices = data.index[data["ts"] >= int(window_start_ts)].tolist()
    if not window_indices:
        return []

    start_eval_idx = max(window_indices[0], SUPERTREND_PERIOD + 1)
    in_position: Optional[Dict[str, object]] = None

    for i in range(start_eval_idx, len(data)):
        o_c = float(data["open"].iloc[i])
        h_c = float(data["high"].iloc[i])
        l_c = float(data["low"].iloc[i])
        c_c = float(data["close"].iloc[i])

        o_p = float(data["open"].iloc[i - 1])
        h_p = float(data["high"].iloc[i - 1])
        l_p = float(data["low"].iloc[i - 1])
        c_p = float(data["close"].iloc[i - 1])

        st_curr = float(data["supertrend"].iloc[i])
        st_dir = int(data["st_dir"].iloc[i])
        ts_str = data["timestamp_ist"].iloc[i].strftime("%Y-%m-%d %H:%M IST")

        if np.isnan(st_curr) or c_c <= 0:
            continue

        if in_position is None:
            pattern = detect_engulfing(data, i, active_filters=active_filters)
            if pattern == "BULLISH_ENGULFING" and c_c > st_curr:
                in_position = {
                    "trend": "BULLISH_ENGULFING",
                    "entry_time": ts_str,
                    "entry_price": c_c,
                }
            elif pattern == "BEARISH_ENGULFING" and c_c < st_curr:
                in_position = {
                    "trend": "BEARISH_ENGULFING",
                    "entry_time": ts_str,
                    "entry_price": c_c,
                }
        else:
            trend = str(in_position["trend"])
            entry_price = float(in_position["entry_price"])
            if entry_price <= 0:
                in_position = None
                continue

            bar = (o_c, h_c, l_c, c_c, o_p, h_p, l_p, c_p, st_curr, st_dir)
            exit_reason = evaluate_exit(trend, bar, rules)
            if exit_reason:
                if trend == "BULLISH_ENGULFING":
                    pnl_pct = ((c_c - entry_price) / entry_price) * 100.0
                else:
                    pnl_pct = ((entry_price - c_c) / entry_price) * 100.0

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
                        exit_price=c_c,
                        exit_reason=exit_reason,
                        pnl_pct=round(pnl_pct, 2),
                        pnl_inr=round(pnl_inr, 2),
                    )
                )
                in_position = None

    return trades


def print_tables_by_coin_and_timeframe(
    results: Dict[str, Dict[str, List[TradeRecord]]],
    timeframes: Tuple[str, ...],
    active_filter_names: List[str],
    exit_rules: Dict[str, List[Tuple[str, ExitRule]]],
) -> None:
    filter_label = ", ".join(active_filter_names) if active_filter_names else "NONE (baseline)"
    bull_rules = ", ".join(n for n, _ in exit_rules.get("BULLISH_ENGULFING", [])) or "NONE"
    bear_rules = ", ".join(n for n, _ in exit_rules.get("BEARISH_ENGULFING", [])) or "NONE"
    print(f"\nLOOKBACK WINDOW: Last {LOOKBACK_DAYS} days (warmup: {WARMUP_CANDLES} candles)")
    print(f"ACTIVE TIMEFRAMES: {', '.join(timeframes) if timeframes else 'NONE'}")
    print(f"ACTIVE ENGULFING FILTERS: {filter_label}")
    print(f"ACTIVE EXIT RULES -> BULL: [{bull_rules}] | BEAR: [{bear_rules}]")

    for coin, tf_map in results.items():
        print(f"\n{'=' * 112}")
        print(f"COIN: {coin}")
        print(f"{'=' * 112}")

        rows: List[Dict[str, object]] = []
        for tf in timeframes:
            tf_trades = tf_map.get(tf) or []
            for tr in tf_trades:
                rows.append(
                    {
                        "timeframe": tr.timeframe,
                        "coin": tr.coin,
                        "trend": tr.trend,
                        "entry_time": tr.entry_time,
                        "exit_time": tr.exit_time,
                        "exit_rule": tr.exit_reason,
                        "pnl_%": f"{tr.pnl_pct:+.2f}%",
                        "pnl_inr": f"{tr.pnl_inr:+,.2f}",
                    }
                )

        if not rows:
            print("No completed trades in the evaluated window.")
        else:
            table_df = pd.DataFrame(rows)
            table_df["tf_order"] = table_df["timeframe"].map({tf: idx for idx, tf in enumerate(timeframes)})
            table_df = table_df.sort_values(["tf_order", "entry_time"]).drop(columns=["tf_order"])
            print(table_df.to_string(index=False))

        summary_rows: List[Dict[str, object]] = []
        grand_trades = 0
        grand_pnl_pct = 0.0
        grand_pnl_inr = 0.0

        for tf in timeframes:
            tf_trades = tf_map.get(tf) or []
            tf_count = len(tf_trades)
            tf_pnl_pct = sum(float(tr.pnl_pct) for tr in tf_trades)
            tf_pnl_inr = sum(float(tr.pnl_inr) for tr in tf_trades)

            grand_trades += tf_count
            grand_pnl_pct += tf_pnl_pct
            grand_pnl_inr += tf_inr = tf_pnl_inr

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

        print(f"{'-' * 112}")
        print(f"SUMMARY BY TIMEFRAME ({coin}):")
        print(pd.DataFrame(summary_rows).to_string(index=False))


def run_backtest() -> None:
    try:
        symbol_candidates = get_active_symbol_candidates()
        timeframes = get_active_timeframes()
        if not symbol_candidates:
            print("[WARN] No symbols enabled in get_active_symbol_candidates().")
            return
        if not timeframes:
            print("[WARN] No timeframes enabled in get_active_timeframes().")
            return

        active_filters = get_active_filters()
        active_filter_names = [name for name, _ in active_filters]
        exit_rules = get_active_exit_rules()

        client = DeltaDataClient()
        active_symbols = client.get_active_perpetual_symbols()
        if not active_symbols:
            print("[WARN] No active perpetual symbols returned by Delta India API.")
            return

        all_results: Dict[str, Dict[str, List[TradeRecord]]] = {}

        for coin, candidates in symbol_candidates.items():
            matched_symbol = next((s for s in candidates if s in active_symbols), None)
            if not matched_symbol:
                print(f"[SKIP] {coin}: no active perpetual symbol found on Delta India ({candidates}).")
                continue

            all_results[coin] = {}
            for tf in timeframes:
                try:
                    df, window_start_ts = client.fetch_history(
                        symbol=matched_symbol,
                        timeframe=tf,
                        days=LOOKBACK_DAYS,
                        warmup_candles=WARMUP_CANDLES,
                    )
                    trades = backtest_coin_timeframe(
                        coin=coin,
                        symbol=matched_symbol,
                        timeframe=tf,
                        df=df,
                        window_start_ts=window_start_ts,
                        capital_inr=CAPITAL_PER_TRADE_INR,
                        active_filters=active_filters,
                        exit_rules=exit_rules,
                    )
                    all_results[coin][tf] = trades
                except Exception as exc:
                    print(f"[ERROR] {coin} ({matched_symbol}) {tf} failed: {exc}")
                    all_results[coin][tf] = []

        print_tables_by_coin_and_timeframe(
            all_results,
            timeframes=timeframes,
            active_filter_names=active_filter_names,
            exit_rules=exit_rules,
        )
    except Exception as exc:
        print(f"[FATAL] Backtest run aborted safely: {exc}")


if __name__ == "__main__":
    run_backtest()
