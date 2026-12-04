
import base64
import os
import requests
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

RPC_URL = "https://api.mainnet-beta.solana.com"
DEST_ADDRESS = input("Paste your main Phantom Solana address: ").strip()

kp = Keypair.from_base58_string(os.environ["SOLANA_PRIVATE_KEY"].strip())
dest = Pubkey.from_string(DEST_ADDRESS)

# 1. Check current exact balance in lamports
bal_resp = requests.post(
    RPC_URL,
    json={"jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [str(kp.pubkey())]},
    timeout=15
).json()
lamports = bal_resp["result"]["value"]
fee_lamports = 5000  # Standard 0.000005 SOL network fee

if lamports <= fee_lamports:
    raise RuntimeError(f"Balance too low to cover fee: {lamports} lamports")

send_lamports = lamports - fee_lamports
print(f"Sweeping {send_lamports / 1e9:.6f} SOL to {DEST_ADDRESS}...")

# 2. Build and sign transfer
bh_resp = requests.post(
    RPC_URL,
    json={"jsonrpc": "2.0", "id": 1, "method": "getLatestBlockhash", "params": [{"commitment": "finalized"}]},
    timeout=15
).json()
recent_blockhash = Hash.from_string(bh_resp["result"]["value"]["blockhash"])

ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=send_lamports))
msg = MessageV0.try_compile(payer=kp.pubkey(), instructions=[ix], address_lookup_table_accounts=[], recent_blockhash=recent_blockhash)
tx = VersionedTransaction(msg, [kp])

# 3. Broadcast
send_resp = requests.post(
    RPC_URL,
    json={
        "jsonrpc": "2.0",
        "id": 1,
        "method": "sendTransaction",
        "params": [base64.b64encode(bytes(tx)).decode("utf-8"), {"encoding": "base64"}]
    },
    timeout=15
).json()
print("Transaction Signature:", send_resp.get("result", send_resp))

