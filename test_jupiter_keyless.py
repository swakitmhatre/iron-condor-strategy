import base64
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

# Pick a liquid Solana coin to test (example: BONK)
TEST_TOKEN_SYMBOL = "BONK"
TEST_TOKEN_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"

# Start False to check logic, then set True with a small TEST_BUY_SOL amount
LIVE_TRADING = False
TEST_BUY_SOL = Decimal("0.005")
SLIPPAGE_BPS = 150
KEYLESS_PACE_SEC = 2.1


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

    def swap(self, input_mint: str, output_mint: str, amount_raw: int) -> Dict[str, Any]:
        if amount_raw <= 0:
            raise ValueError("amount_raw must be > 0")

        if not self.live:
            return {
                "status": "PAPER_OK",
                "signature": "PAPER_SIMULATED_SIG",
                "outAmount": str(amount_raw),
            }

        # 1. Request unsigned swap transaction from /order
        time.sleep(KEYLESS_PACE_SEC)
        order_resp = requests.get(
            JUPITER_ORDER_URL,
            headers=self._headers(),
            params={
                "inputMint": input_mint,
                "outputMint": output_mint,
                "amount": str(amount_raw),
                "slippageBps": str(SLIPPAGE_BPS),
                "taker": self.taker,
            },
            timeout=20,
        )
        order_resp.raise_for_status()
        order_data = order_resp.json()

        raw_tx_b64 = order_data.get("transaction")
        request_id = order_data.get("requestId")
        if not raw_tx_b64:
            raise RuntimeError(f"No transaction returned by /order: {json.dumps(order_data)[:300]}")

        # 2. Sign transaction locally with Keypair
        unsigned_tx = VersionedTransaction.from_bytes(base64.b64decode(raw_tx_b64))
        signed_tx = VersionedTransaction(unsigned_tx.message, [self.keypair])
        signed_b64 = base64.b64encode(bytes(signed_tx)).decode("utf-8")

        # 3. Submit signed transaction to /execute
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
        return exec_resp.json()


def run_entry_exit_test() -> None:
    tester = KeylessJupiterTester(live=LIVE_TRADING)

    # --- COMMENTED OUT: GeckoTerminal pool filtering & MACD crossover logic ---
    # raw_pools = fetch_candidate_pools()
    # filtered_pools = filter_pools(raw_pools)
    # df = calculate_indicators(fetch_ohlcv(...))
    # if check_positive_crossover(curr, prev): ...
    # if check_negative_crossover(curr, prev_rows): ...
    # ------------------------------------------------------------------------

    if LIVE_TRADING:
        bal_sol = get_sol_balance(tester.taker)
        print(f"[*] Wallet {tester.taker} SOL balance: {bal_sol}")
        if bal_sol < TEST_BUY_SOL + Decimal("0.01"):
            raise RuntimeError("Insufficient SOL balance for test buy + tx fees.")

    # Test 1: BUY Entry (SOL -> TEST_TOKEN_MINT)
    buy_lamports = sol_to_lamports(TEST_BUY_SOL)
    print(f"[*] Placing BUY entry: {TEST_BUY_SOL} SOL ({buy_lamports} lamports) -> {TEST_TOKEN_SYMBOL}...")
    buy_res = tester.swap(SOL_MINT, TEST_TOKEN_MINT, buy_lamports)
    print("[+] BUY result:", json.dumps(buy_res, indent=2))

    tokens_received_raw = int(buy_res.get("outAmount") or buy_res.get("outputAmountResult") or 0)
    if tokens_received_raw <= 0:
        print("[!] No outAmount returned in paper/test mode; skipping SELL exit.")
        return

    time.sleep(3)

    # Test 2: SELL Exit (TEST_TOKEN_MINT -> SOL)
    print(f"[*] Placing SELL exit: {tokens_received_raw} raw units of {TEST_TOKEN_SYMBOL} -> SOL...")
    sell_res = tester.swap(TEST_TOKEN_MINT, SOL_MINT, tokens_received_raw)
    print("[+] SELL result:", json.dumps(sell_res, indent=2))


if __name__ == "__main__":
    run_entry_exit_test()
