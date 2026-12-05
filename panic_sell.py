#how to run on ec2 prompt
#cd ~/iron-condor-strategy
#set -a && source .env && set +a
#python3 panic_sell.py
#Custom slippage without code edits (optional): Set export PANIC_SLIPPAGE_BPS=1000 (for 10%) in .env or your shell before running if a thin meme coin needs higher slippage.

import base64
import os
import requests
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
SOL_MINT = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAMS = [
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",      # SPL Token
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",      # Token-2022
]
DEFAULT_SLIPPAGE_BPS = int(os.environ.get("PANIC_SLIPPAGE_BPS", "500"))  # 5%


def get_all_non_sol_holdings(owner: str) -> list[tuple[str, int]]:
    holdings: dict[str, int] = {}
    for prog in TOKEN_PROGRAMS:
        resp = requests.post(
            RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getTokenAccountsByOwner",
                "params": [owner, {"programId": prog}, {"encoding": "jsonParsed"}],
            },
            timeout=15,
        ).json()
        for acct in (resp.get("result") or {}).get("value") or []:
            info = acct["account"]["data"]["parsed"]["info"]
            mint = info["mint"]
            raw_amt = int(info["tokenAmount"]["amount"])
            if mint != SOL_MINT and raw_amt > 0:
                holdings[mint] = holdings.get(mint, 0) + raw_amt
    return list(holdings.items())


def panic_sell_all(slippage_bps: int = DEFAULT_SLIPPAGE_BPS):
    kp = Keypair.from_base58_string(os.environ["SOLANA_PRIVATE_KEY"].strip())
    pubkey = str(kp.pubkey())
    holdings = get_all_non_sol_holdings(pubkey)

    if not holdings:
        print(f"No non-SOL token balances found in {pubkey}.")
        return

    for mint, raw_amount in holdings:
        print(f"[*] Selling {raw_amount} raw units of {mint} -> SOL (slippage: {slippage_bps} bps)...")
        try:
            quote = requests.get(
                "https://lite-api.jup.ag/swap/v1/quote",
                params={
                    "inputMint": mint,
                    "outputMint": SOL_MINT,
                    "amount": str(raw_amount),
                    "slippageBps": str(slippage_bps),
                },
                timeout=15,
            ).json()

            if "error" in quote or not quote.get("outAmount"):
                print(f"[!] Quote failed for {mint}: {quote}")
                continue

            swap_req = requests.post(
                "https://lite-api.jup.ag/swap/v1/swap",
                json={
                    "quoteResponse": quote,
                    "userPublicKey": pubkey,
                    "wrapAndUnwrapSol": True,
                    "dynamicComputeUnitLimit": True,
                    "prioritizationFeeLamports": "auto",
                },
                timeout=15,
            ).json()

            swap_tx_b64 = swap_req.get("swapTransaction")
            if not swap_tx_b64:
                print(f"[!] Swap build failed for {mint}: {swap_req}")
                continue

            unsigned_tx = VersionedTransaction.from_bytes(base64.b64decode(swap_tx_b64))
            signed_tx = VersionedTransaction(unsigned_tx.message, [kp])

            send_resp = requests.post(
                RPC_URL,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "sendTransaction",
                    "params": [base64.b64encode(bytes(signed_tx)).decode("utf-8"), {"encoding": "base64"}],
                },
                timeout=15,
            ).json()

            print(f"[+] Broadcast result for {mint}: {send_resp}")
        except Exception as exc:
            print(f"[!] Error selling {mint}: {exc}")


if __name__ == "__main__":
    panic_sell_all()
