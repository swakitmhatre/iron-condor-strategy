import base64
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
import json
import os
import time
from typing import Any, Dict, Optional

import requests
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

# --- KEYLESS JUPITER TEST CONFIG ---
JUPITER_ORDER_URL = "https://api.jup.ag/swap/v2/order"
JUPITER_EXECUTE_URL = "https://api.jup.ag/swap/v2/execute"
SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = Decimal("1000000000")

TEST_TOKEN_SYMBOL = "BONK"
TEST_TOKEN_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"

LIVE_TRADING = True
TEST_BUY_SOL = Decimal("0.005")
MAX_TEST_BUY_SOL = Decimal("0.02")
SLIPPAGE_BPS = 150
MAX_PRICE_IMPACT_PCT = Decimal("10.0")
KEYLESS_PACE_SEC = 2.3
MAX_RETRIES = 3
RETRY_BACKOFF_SEC = 2.0
CONFIRM_TIMEOUT_SEC = 20.0
TRADE_LOG_FILE = "keyless_test_trades.json"


def sol_to_lamports(sol_amt: Decimal) -> int:
    clean = max(Decimal("0"), sol_amt.quantize(Decimal("0.000000001"), rounding=ROUND_DOWN))
    return int((clean * LAMPORTS_PER_SOL).to_integral_value(rounding=ROUND_DOWN))


def get_sol_balance(pubkey: str) -> Decimal:
    resp = requests.post(
        SOLANA_RPC_URL,
        json={"jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [pubkey]},
        timeout=15,
    )
    resp.raise_for_status()
    lamports = int(((resp.json().get("result") or {}).get("value")) or 0)
    return Decimal(lamports) / LAMPORTS_PER_SOL


def confirm_signature(sig: str, timeout_sec: float = CONFIRM_TIMEOUT_SEC) -> Dict[str, Any]:
    if not sig or sig in ("PAPER_SIMULATED_SIG", "SUBMITTED_TX"):
        return {"confirmed": False, "err": None, "status": "UNVERIFIED"}

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        resp = requests.post(
            SOLANA_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getSignatureStatuses",
                "params": [[sig], {"searchTransactionHistory": True}],
            },
            timeout=15,
        )
        resp.raise_for_status()
        statuses = ((resp.json().get("result") or {}).get("value")) or []
        st = statuses[0] if statuses else None
        if st is not None:
            err = st.get("err")
            conf_status = st.get("confirmationStatus") or "processed"
            if err is not None:
                return {"confirmed": False, "err": err, "status": "ONCHAIN_ERR"}
            if conf_status in ("confirmed", "finalized"):
                return {"confirmed": True, "err": None, "status": conf_status}
        time.sleep(1.5)

    return {"confirmed": False, "err": None, "status": "TIMEOUT"}


def append_trade_log(record: Dict[str, Any], path: str = TRADE_LOG_FILE) -> None:
    record = {"ts_utc": datetime.now(timezone.utc).isoformat(), **record}
    existing = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing = loaded
        except Exception:
            existing = []
    existing.append(record)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2)
    os.replace(tmp, path)


class KeylessJupiterTester:
    def __init__(self, live: bool = LIVE_TRADING) -> None:
        self.live = live
        self.api_key = os.getenv("JUPITER_API_KEY", "").strip()
        self.priv_key = os.getenv("SOLANA_PRIVATE_KEY", "").strip()
        self.keypair: Optional[Keypair] = None

        if self.live:
            if not self.priv_key:
                raise RuntimeError("Set SOLANA_PRIVATE_KEY (base58) for live keyless swap testing.")
            self.keypair = Keypair.from_base58_string(self.priv_key)

    @property
    def taker(self) -> str:
        return str(self.keypair.pubkey()) if self.keypair else "PAPER_TEST_WALLET"

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers

    def swap(
        self,
        input_mint: str,
        output_mint: str,
        amount_raw: int,
        slippage_bps: int = SLIPPAGE_BPS,
        max_impact_pct: Decimal = MAX_PRICE_IMPACT_PCT,
    ) -> Dict[str, Any]:
        if amount_raw <= 0:
            raise ValueError("amount_raw must be > 0")

        if not self.live:
            return {
                "status": "PAPER_OK",
                "signature": "PAPER_SIMULATED_SIG",
                "outAmount": str(amount_raw),
                "confirm": {"confirmed": True, "err": None, "status": "PAPER"},
            }

        last_err: Optional[Exception] = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                time.sleep(KEYLESS_PACE_SEC)
                order_resp = requests.get(
                    JUPITER_ORDER_URL,
                    headers=self._headers(),
                    params={
                        "inputMint": input_mint,
                        "outputMint": output_mint,
                        "amount": str(amount_raw),
                        "slippageBps": str(slippage_bps),
                        "taker": self.taker,
                    },
                    timeout=20,
                )
                order_resp.raise_for_status()
                order_data = order_resp.json()

                impact_raw = order_data.get("priceImpactPct") or order_data.get("priceImpact")
                if impact_raw is not None:
                    impact_val = abs(Decimal(str(impact_raw)))
                    # Jupiter sometimes reports fraction (e.g. 0.015) or percent (e.g. 1.5); normalize if <= 1
                    impact_pct = impact_val * Decimal("100") if impact_val <= Decimal("1") else impact_val
                    if impact_pct > max_impact_pct:
                        raise RuntimeError(f"Price impact {impact_pct:.2f}% exceeds limit {max_impact_pct:.2f}%")

                raw_tx_b64 = order_data.get("transaction")
                request_id = order_data.get("requestId")
                if not raw_tx_b64:
                    raise RuntimeError(f"No transaction returned by /order: {json.dumps(order_data)[:300]}")

                unsigned_tx = VersionedTransaction.from_bytes(base64.b64decode(raw_tx_b64))
                signed_tx = VersionedTransaction(unsigned_tx.message, [self.keypair])
                signed_b64 = base64.b64encode(bytes(signed_tx)).decode("utf-8")

                time.sleep(KEYLESS_PACE_SEC)
                exec_payload: Dict[str, Any] = {"signedTransaction": signed_b64}
                if request_id:
                    exec_payload["requestId"] = request_id

                exec_resp = requests.post(
                    JUPITER_EXECUTE_URL,
                    headers=self._headers(),
                    json=exec_payload,
                    timeout=30,
                )
                exec_resp.raise_for_status()
                exec_data = exec_resp.json()

                sig = exec_data.get("signature") or exec_data.get("txid") or ""
                confirm_info = confirm_signature(sig)
                if confirm_info.get("err") is not None:
                    raise RuntimeError(f"On-chain tx error for {sig}: {confirm_info['err']}")

                merged = {
                    **exec_data,
                    "outAmount": exec_data.get("outputAmountResult") or order_data.get("outAmount"),
                    "confirm": confirm_info,
                }
                return merged
            except Exception as exc:
                last_err = exc
                print(f"[!] Swap attempt {attempt}/{MAX_RETRIES} failed: {exc}")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF_SEC * attempt)

        raise RuntimeError(f"Swap failed after {MAX_RETRIES} attempts: {last_err}")


def run_entry_exit_test() -> None:
    if TEST_BUY_SOL > MAX_TEST_BUY_SOL:
        raise ValueError(f"TEST_BUY_SOL ({TEST_BUY_SOL}) exceeds MAX_TEST_BUY_SOL ({MAX_TEST_BUY_SOL}).")

    tester = KeylessJupiterTester(live=LIVE_TRADING)

    if LIVE_TRADING:
        bal_sol = get_sol_balance(tester.taker)
        print(f"[*] Wallet {tester.taker} SOL balance: {bal_sol}")
        if bal_sol < TEST_BUY_SOL + Decimal("0.01"):
            raise RuntimeError("Insufficient SOL balance for test buy + tx fees.")

    buy_lamports = sol_to_lamports(TEST_BUY_SOL)
    print(f"[*] Placing BUY entry: {TEST_BUY_SOL} SOL ({buy_lamports} lamports) -> {TEST_TOKEN_SYMBOL}...")
    buy_res = tester.swap(SOL_MINT, TEST_TOKEN_MINT, buy_lamports)
    print("[+] BUY result:", json.dumps(buy_res, indent=2))

    tokens_received_raw = int(buy_res.get("outputAmountResult") or buy_res.get("outAmount") or 0)
    append_trade_log({
        "side": "BUY",
        "symbol": TEST_TOKEN_SYMBOL,
        "mint": TEST_TOKEN_MINT,
        "in_lamports": buy_lamports,
        "tokens_raw": tokens_received_raw,
        "signature": buy_res.get("signature"),
        "confirm": buy_res.get("confirm"),
    })

    if tokens_received_raw <= 0:
        print("[!] No outAmount returned in paper/test mode; skipping SELL exit.")
        return

    time.sleep(3)

    print(f"[*] Placing SELL exit: {tokens_received_raw} raw units of {TEST_TOKEN_SYMBOL} -> SOL...")
    sell_res = tester.swap(TEST_TOKEN_MINT, SOL_MINT, tokens_received_raw)
    print("[+] SELL result:", json.dumps(sell_res, indent=2))
    append_trade_log({
        "side": "SELL",
        "symbol": TEST_TOKEN_SYMBOL,
        "mint": TEST_TOKEN_MINT,
        "tokens_raw": tokens_received_raw,
        "signature": sell_res.get("signature"),
        "confirm": sell_res.get("confirm"),
    })


if __name__ == "__main__":
    run_entry_exit_test()
