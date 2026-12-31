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
EMA_PERIOD = 200
SUPERTREND_PERIOD = 10
SUPERTREND_MULTIPLIER = 2.0

# >= 600 warm-up candles protects both EMA 200 and Wilder RMA Supertrend(10, 2)
WARMUP_CANDLES = 600
CHUNK_CANDLES = 450
MAX_PAGINATION_PAGES = 45
REQUEST_SLEEP_SEC = 0.35

CAPITAL_PER_TRADE_INR = 100_000.0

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
    """Comment/uncomment any coin below to include or exclude it from backtesting."""
    selected_coins: List[str] = [
        "SOL",
         "HYPE",
         "WLD",
        "ZCASH",
        "SUI",
         "PEPE",
        "XRP",
        "BTC",
        "ETH",
    ]
    return {c: SYMBOL_CANDIDATES[c] for c in selected_coins if c in SYMBOL_CANDIDATES}


def get_active_timeframes() -> Tuple[str, ...]:
    """Comment/uncomment any timeframe below to include or exclude it from backtesting."""
    selected_tfs: List[str] = [
        #"5m",
        "15m",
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
    trend: str          # "BULLISH_ST_EMA" or "BEARISH_ST_EMA"
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    exit_reason: str
    pnl_pct: float
    pnl_inr: float
    hold_hours: float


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

        chunks: List[pd.DataFrame] = []
        for _ in range(MAX_PAGINATION_PAGES):
            df_chunk = self.fetch_candles_chunk(symbol, api_resolution, start_ts, end_ts)
            if not df_chunk.empty:
                chunks.append(df_chunk)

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


def compute_indicators(
    df: pd.DataFrame,
    ema_period: int = EMA_PERIOD,
    st_period: int = SUPERTREND_PERIOD,
    st_multiplier: float = SUPERTREND_MULTIPLIER,
) -> pd.DataFrame:
    """Computes EMA(ema_period) and Supertrend(st_period, st_multiplier) using Wilder RMA."""
    out = df.copy().reset_index(drop=True)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    close = out["close"].astype(float)

    out["ema_200"] = close.ewm(span=ema_period, adjust=False, min_periods=ema_period).mean()

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr = tr.ewm(alpha=1.0 / st_period, adjust=False, min_periods=st_period).mean()
    hl2 = (high + low) / 2.0

    basic_upper = hl2 + (st_multiplier * atr)
    basic_lower = hl2 - (st_multiplier * atr)

    n = len(out)
    final_upper = np.full(n, np.nan, dtype=float)
    final_lower = np.full(n, np.nan, dtype=float)
    direction = np.zeros(n, dtype=int)
    st_line = np.full(n, np.nan, dtype=float)

    start = st_period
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


# Context dict: {"open", "high", "low", "close", "st", "ema", "st_dir"}
RuleFn = Callable[[Dict[str, float]], bool]


def _bull_entry_aligned(ctx: Dict[str, float]) -> bool:
    """Bullish entry: ema_200 < supertrend(10, 2) < close."""
    return (ctx["ema"] < ctx["st"]) and (ctx["st"] < ctx["close"])


def _bear_entry_aligned(ctx: Dict[str, float]) -> bool:
    """Bearish entry: ema_200 > supertrend(10, 2) > close."""
    return (ctx["ema"] > ctx["st"]) and (ctx["st"] > ctx["close"])


def _bull_exit_ema_gt_st(ctx: Dict[str, float]) -> bool:
    return ctx["ema"] > ctx["st"]


def _bull_exit_ema_gt_close(ctx: Dict[str, float]) -> bool:
    return ctx["ema"] > ctx["close"]


def _bull_exit_st_gt_close(ctx: Dict[str, float]) -> bool:
    return ctx["st"] > ctx["close"]


def _bear_exit_ema_lt_st(ctx: Dict[str, float]) -> bool:
    return ctx["ema"] < ctx["st"]


def _bear_exit_ema_lt_close(ctx: Dict[str, float]) -> bool:
    return ctx["ema"] < ctx["close"]


def _bear_exit_st_lt_close(ctx: Dict[str, float]) -> bool:
    return ctx["st"] < ctx["close"]


def get_strategy_rules() -> Dict[str, List[Tuple[str, RuleFn]]]:
    """
    Modular entry/exit rule registry.
    - Entry lists combine with ALL (every active rule must pass).
    - Exit lists combine with ANY (any triggered rule exits the trade).
    """
    return {
        "BULLISH_ENTRY": [
            ("bull_ema_lt_st_lt_close", _bull_entry_aligned),
        ],
        "BEARISH_ENTRY": [
            ("bear_ema_gt_st_gt_close", _bear_entry_aligned),
        ],
        "BULLISH_EXIT": [
            ("ema_gt_st", _bull_exit_ema_gt_st),
            ("ema_gt_close", _bull_exit_ema_gt_close),
            ("st_gt_close", _bull_exit_st_gt_close),
        ],
        "BEARISH_EXIT": [
            ("ema_lt_st", _bear_exit_ema_lt_st),
            ("ema_lt_close", _bear_exit_ema_lt_close),
            ("st_lt_close", _bear_exit_st_lt_close),
        ],
    }


def _rules_match_all(ctx: Dict[str, float], rules: List[Tuple[str, RuleFn]]) -> bool:
    if not rules:
        return False
    return all(fn(ctx) for _, fn in rules)


def _rules_match_any(ctx: Dict[str, float], rules: List[Tuple[str, RuleFn]]) -> Optional[str]:
    triggered = [name for name, fn in rules if fn(ctx)]
    return "|".join(triggered) if triggered else None


def backtest_coin_timeframe(
    coin: str,
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    window_start_ts: int,
    capital_inr: float = CAPITAL_PER_TRADE_INR,
    rules: Optional[Dict[str, List[Tuple[str, RuleFn]]]] = None,
) -> List[TradeRecord]:
    if df.empty or len(df) < max(EMA_PERIOD, SUPERTREND_PERIOD) + 2:
        return []

    active_rules = rules if rules is not None else get_strategy_rules()
    data = compute_indicators(df)
    trades: List[TradeRecord] = []

    window_indices = data.index[data["ts"] >= int(window_start_ts)].tolist()
    if not window_indices:
        return []

    start_idx = max(window_indices[0], max(EMA_PERIOD, SUPERTREND_PERIOD))
    in_position: Optional[Dict[str, object]] = None

    for i in range(start_idx, len(data)):
        close_curr = float(data["close"].iloc[i])
        st_curr = float(data["supertrend"].iloc[i])
        ema_curr = float(data["ema_200"].iloc[i])
        st_dir = int(data["st_dir"].iloc[i])
        ts_val = int(data["ts"].iloc[i])
        ts_str = data["timestamp_ist"].iloc[i].strftime("%Y-%m-%d %H:%M IST")

        if np.isnan(st_curr) or np.isnan(ema_curr) or close_curr <= 0:
            continue

        ctx: Dict[str, float] = {
            "open": float(data["open"].iloc[i]),
            "high": float(data["high"].iloc[i]),
            "low": float(data["low"].iloc[i]),
            "close": close_curr,
            "st": st_curr,
            "ema": ema_curr,
            "st_dir": float(st_dir),
        }

        if in_position is None:
            bull_ok = _rules_match_all(ctx, active_rules.get("BULLISH_ENTRY", []))
            bear_ok = _rules_match_all(ctx, active_rules.get("BEARISH_ENTRY", []))
            if bull_ok and not bear_ok:
                in_position = {
                    "trend": "BULLISH_ST_EMA",
                    "entry_time": ts_str,
                    "entry_ts": ts_val,
                    "entry_price": close_curr,
                }
            elif bear_ok and not bull_ok:
                in_position = {
                    "trend": "BEARISH_ST_EMA",
                    "entry_time": ts_str,
                    "entry_ts": ts_val,
                    "entry_price": close_curr,
                }
        else:
            trend = str(in_position["trend"])
            entry_price = float(in_position["entry_price"])
            exit_key = "BULLISH_EXIT" if trend == "BULLISH_ST_EMA" else "BEARISH_EXIT"
            exit_reason = _rules_match_any(ctx, active_rules.get(exit_key, []))

            if exit_reason:
                if trend == "BULLISH_ST_EMA":
                    pnl_pct = ((close_curr - entry_price) / entry_price) * 100.0
                else:
                    pnl_pct = ((entry_price - close_curr) / entry_price) * 100.0

                pnl_inr = capital_inr * (pnl_pct / 100.0)
                hold_hours = (ts_val - int(in_position["entry_ts"])) / 3600.0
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
                        exit_reason=exit_reason,
                        pnl_pct=round(pnl_pct, 2),
                        pnl_inr=round(pnl_inr, 2),
                        hold_hours=round(hold_hours, 2),
                    )
                )
                in_position = None

    return trades


def print_tables_by_coin_and_timeframe(
    results: Dict[str, Dict[str, List[TradeRecord]]],
    timeframes: Tuple[str, ...],
) -> None:
    for coin, tf_map in results.items():
        print(f"\n{'=' * 116}")
        print(f"COIN: {coin}")
        print(f"{'=' * 116}")

        rows: List[Dict[str, object]] = []
        for tf in timeframes:
            for tr in tf_map.get(tf) or []:
                trend_label = (
                    "bullish supertrend(10,2)+ema 200"
                    if tr.trend == "BULLISH_ST_EMA"
                    else "bearish supertrend(10,2)+ema 200"
                )
                rows.append(
                    {
                        "timeframe": tr.timeframe,
                        "coin": tr.coin,
                        "trend": trend_label,
                        "entry_time": tr.entry_time,
                        "exit_time": tr.exit_time,
                        "exit_reason": tr.exit_reason,
                        "hold_hrs": f"{tr.hold_hours:.2f}",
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
            #print(table_df.to_string(index=False))

        summary_rows: List[Dict[str, object]] = []
        total_trades = 0
        total_pnl_pct = 0.0
        total_pnl_inr = 0.0
        total_hold_hours = 0.0

        for tf in timeframes:
            tf_trades = tf_map.get(tf) or []
            tf_count = len(tf_trades)
            tf_pct = sum(float(tr.pnl_pct) for tr in tf_trades)
            tf_inr = sum(float(tr.pnl_inr) for tr in tf_trades)
            tf_hold_hours = sum(float(tr.hold_hours) for tr in tf_trades)
            total_trades += tf_count
            total_pnl_pct += tf_pct
            total_pnl_inr += tf_inr
            total_hold_hours += tf_hold_hours
            summary_rows.append(
                {
                    "coin": coin,
                    "timeframe": tf,
                    "total_trades": tf_count,
                    "trading_hours": f"{tf_hold_hours:.2f}",
                    "total_pnl_%": f"{tf_pct:+.2f}%",
                    "total_pnl_inr": f"{tf_inr:+,.2f}",
                }
            )

        summary_rows.append(
            {
                "coin": coin,
                "timeframe": "ALL",
                "total_trades": total_trades,
                "trading_hours": f"{total_hold_hours:.2f}",
                "total_pnl_%": f"{total_pnl_pct:+.2f}%",
                "total_pnl_inr": f"{total_pnl_inr:+,.2f}",
            }
        )

        print(f"{'-' * 116}")
        print(f"SUMMARY BY TIMEFRAME ({coin}):")
        print(pd.DataFrame(summary_rows).to_string(index=False))


def run_backtest() -> None:
    try:
        symbol_candidates = get_active_symbol_candidates()
        timeframes = get_active_timeframes()
        if not symbol_candidates or not timeframes:
            print("[WARN] Enable at least one symbol and one timeframe.")
            return

        rules = get_strategy_rules()
        client = DeltaDataClient()
        active_symbols = client.get_active_perpetual_symbols()
        if not active_symbols:
            print("[WARN] No active perpetual symbols returned by Delta India API.")
            return

        all_results: Dict[str, Dict[str, List[TradeRecord]]] = {}
        for coin, candidates in symbol_candidates.items():
            matched = next((s for s in candidates if s in active_symbols), None)
            if not matched:
                print(f"[SKIP] {coin}: no active perpetual symbol found ({candidates}).")
                continue

            all_results[coin] = {}
            for tf in timeframes:
                try:
                    df, window_start_ts = client.fetch_history(
                        symbol=matched,
                        timeframe=tf,
                        days=LOOKBACK_DAYS,
                        warmup_candles=WARMUP_CANDLES,
                    )
                    all_results[coin][tf] = backtest_coin_timeframe(
                        coin=coin,
                        symbol=matched,
                        timeframe=tf,
                        df=df,
                        window_start_ts=window_start_ts,
                        capital_inr=CAPITAL_PER_TRADE_INR,
                        rules=rules,
                    )
                except Exception as exc:
                    print(f"[ERROR] {coin} ({matched}) {tf} failed: {exc}")
                    all_results[coin][tf] = []

        print_tables_by_coin_and_timeframe(all_results, timeframes)
    except Exception as exc:
        print(f"[FATAL] Backtest run aborted safely: {exc}")


if __name__ == "__main__":
    run_backtest()
