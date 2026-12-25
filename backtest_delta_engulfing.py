def print_tables_by_coin_and_timeframe(
    results: Dict[str, Dict[str, List[TradeRecord]]],
) -> None:
    """Prints a separate table for each coin, grouped by timeframe, with per-timeframe totals."""
    for coin, tf_map in results.items():
        print(f"\n{'=' * 96}")
        print(f"COIN: {coin}")
        print(f"{'=' * 96}")

        rows: List[Dict[str, object]] = []
        all_trades: List[TradeRecord] = []

        for tf in TIMEFRAMES:
            tf_trades = tf_map.get(tf) or []
            for tr in tf_trades:
                all_trades.append(tr)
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

        # Per-timeframe summary rows at the end of this coin's table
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
