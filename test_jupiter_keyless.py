import base64
from decimal import Decimal, ROUND_DOWN
import json
import os
import time
from typing import Any, Dict, Optional

import requests
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

GECKO_BASE_URL = "https://api.geckoterminal.com/api/v2"
GECKO_HEADERS = {"Accept": "application/json;version=20230302"}

JUPITER_ORDER_URL = "https://api.jup.ag/swap/v2/order"
JUPITER_EXECUTE_URL = "https://api.jup.ag/swap/v2/execute"
SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = Decimal("1000000000")

LIVE_TRADING = True
TEST_BUY_SOL = Decimal("0.005")
MAX_TEST_BUY_SOL = Decimal("0.02")
TARGET_LIQ_MCAP_RATIO = 0.05     # 5% liquidity-to-market-cap target
MIN_LIQ_USD = 15000.0            # Minimum pool depth so 0.005 SOL exits cleanly
SLIPPAGE_BPS = 800               # 8% tolerance for thin liquidity
MAX_PRICE_IMPACT_PCT = Decimal("15.0")
KEYLESS_PACE_SEC = 2.4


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


def find_live_thin_liquidity_token() -> Dict[str, Any]:
    candidates = []
    for endpoint in ("networks/solana/trending_pools", "networks/solana/new_pools"):
        for page in (1, 2):
            resp = requests.get(
                f"{GECKO_BASE_URL}/{endpoint}",
                headers=GECKO_HEADERS,
                params={"page": page},
                timeout=20,
            )
            resp.raise_for_status()
            for pool in resp.json().get("data") or []:
                attr = pool.get("attributes") or {}
                name = str(attr.get("name", "")).upper()
                if "/ SOL" not in name and not name.endswith("SOL"):
                    continue

                liq = float(attr.get("reserve_in_usd") or 0)
                mcap = float(attr.get("market_cap_usd") or attr.get("fdv_usd") or 0)
                vol_24h = float((attr.get("volume_usd") or {}).get("h24") or 0)
                if liq < MIN_LIQ_USD or mcap <= 0 or vol_24h < 25000:
                    continue

                ratio = liq / mcap
                if 0.03 <= ratio <= 0.08:
                    base_id = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
                    mint = base_id.split("_")[-1] if base_id else ""
                    if mint and mint != SOL_MINT:
                        candidates.append({
                            "symbol": name.split("/")[0].strip(),
                            "mint": mint,
                            "pool_name": attr.get("name"),
                            "liq_usd": liq,
                            "mcap_usd": mcap,
                            "ratio_pct": ratio * 100.0,
                            "diff": abs(ratio - TARGET_LIQ_MCAP_RATIO),
                        })
            time.sleep(1.1)

    if not candidates:
        raise RuntimeError("No active SOL pool found in the 3%–8% liquidity/mcap band right now.")
    candidates.sort(key=lambda x: x["diff"])
    return candidates[0]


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
            return {"status": "PAPER_OK", "signature": "PAPER_SIMULATED_SIG", "outAmount": str(amount_raw)}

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

        impact_raw = order_data.get("priceImpactPct") or order_data.get("priceImpact")
        if impact_raw is not None:
            impact_val = abs(Decimal(str(impact_raw)))
            impact_pct = impact_val * Decimal("100") if impact_val <= Decimal("1") else impact_val
            print(f"[*] Quoted price impact: {impact_pct:.2f}%")
            if impact_pct > MAX_PRICE_IMPACT_PCT:
                raise RuntimeError(f"Price impact {impact_pct:.2f}% exceeds {MAX_PRICE_IMPACT_PCT:.2f}% limit")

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
        return exec_resp.json()


def run_entry_exit_test() -> None:
    if TEST_BUY_SOL > MAX_TEST_BUY_SOL:
        raise ValueError(f"TEST_BUY_SOL ({TEST_BUY_SOL}) exceeds MAX_TEST_BUY_SOL ({MAX_TEST_BUY_SOL}).")

    token = find_live_thin_liquidity_token()
    print(
        f"[*] Selected live pool: {token['pool_name']} | Mint: {token['mint']} | "
        f"Liq: ${token['liq_usd']:,.0f} | MCap: ${token['mcap_usd']:,.0f} | "
        f"Liq/MCap: {token['ratio_pct']:.2f}%"
    )

    tester = KeylessJupiterTester(live=LIVE_TRADING)
    if LIVE_TRADING:
        bal_sol = get_sol_balance(tester.taker)
        print(f"[*] Wallet {tester.taker} SOL balance: {bal_sol}")
        if bal_sol < TEST_BUY_SOL + Decimal("0.01"):
            raise RuntimeError("Insufficient SOL balance for test buy + tx fees.")

    buy_lamports = sol_to_lamports(TEST_BUY_SOL)
    print(f"[*] BUY {TEST_BUY_SOL} SOL ({buy_lamports} lamports) -> {token['symbol']}...")
    buy_res = tester.swap(SOL_MINT, token["mint"], buy_lamports)
    print("[+] BUY result:", json.dumps(buy_res, indent=2))

    tokens_received_raw = int(buy_res.get("outputAmountResult") or buy_res.get("outAmount") or 0)
    if tokens_received_raw <= 0:
        print("[!] No outAmount returned; skipping SELL exit.")
        return

    time.sleep(3)

    print(f"[*] SELL {tokens_received_raw} raw units of {token['symbol']} -> SOL...")
    sell_res = tester.swap(token["mint"], SOL_MINT, tokens_received_raw)
    print("[+] SELL result:", json.dumps(sell_res, indent=2))


if __name__ == "__main__":
    run_entry_exit_test()
