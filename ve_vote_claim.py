#!/usr/bin/env python3
"""Weekly vote + claim cycle for a ve(3,3) vote-escrow position.

For holders of a vote-escrow NFT (veNFT) on a Solidly-style ve(3,3)
DEX (the interface family used by Velodrome/Aerodrome forks and
similar): every epoch (weekly, flipping Thursday 00:00 UTC) the
lock's voting weight should be pointed at the pool that pays the
most for it, and the previous epoch's bribes/fees plus the rebase
should be claimed.

What one run does:
  1. RANK every live pool by expected earnings:
       expected = incentiveUSD * ourWeight / (poolWeight + ourWeight)
     where incentiveUSD sums both bribe contracts (external bribes
     and internal fee-bribes) over rewardData(token, epochStart),
     priced via DexScreener. rewardData's tuple index 1 is
     rewardsPerEpoch — the total of that token deposited for the
     epoch.
  2. CLAIM (in --execute mode) the prior votes' bribes and fees
     (Voter.claimBribes takes the EXTERNAL bribe addresses,
     Voter.claimFees the INTERNAL ones) and the rebase
     (RewardsDistributor.claim(tokenId) — a separate claim that pays
     the ve token itself).
  3. VOTE the lock's full weight to the single top pool.
     Voter.vote(address[], uint256[]) is ACCOUNT-based (no tokenId):
     it first resets the caller's previous votes, then splits
     ve.getPastVotes(caller, epochStart) across pools by proportion.
     Note the weight that counts is the checkpointed weight at the
     epoch's start: a lock created mid-epoch reads 0 there and
     cannot vote until the next epoch.
  4. HARVEST, behind a cost gate: swap claimed tokens to USDC via a
     DEX aggregator and send the USDC to your main wallet — ONLY
     when the claimed value is comfortably worth more than the total
     gas: value >= max(GATE_MULTIPLE x total gas, GATE_FLOOR_USD)
     (defaults 5x and $1). Below the gate the claimed tokens stay
     put and accumulate. This tool never re-locks and never
     autocompounds; harvesting is the point.

Interface notes (the parts that are easy to get wrong):
  - Voter is a proxy (VoterV5-style): length(), pools(i),
    gauges(pool), isAlive(gauge), external_bribes(gauge),
    internal_bribes(gauge), weights(pool), totalWeight(),
    _epochTimestamp() (= minter.active_period()), VOTE_DELAY().
  - Bribes are BribeV2-style contracts: rewardsListLength(),
    rewardTokens(i), rewardData(token, epoch) -> tuple,
    earned(tokenId, token).
  - The ve contract's balanceOfNFT can differ from the lock's
    earning/voting power (e.g. permanent locks credited at a
    divisor). Never use balanceOfNFT as the voting weight — use
    getPastVotes, which is what the Voter itself uses.

Every send follows the same discipline: eth_call simulation of the
exact calldata -> gas estimate -> sign locally -> verify the signed
transaction recovers to the wallet -> broadcast -> poll the receipt
-> read the result back on-chain before trusting it.

Usage:
  ve_vote_claim.py            # dry-run (read-only): ranking + claimable
  ve_vote_claim.py --execute  # claims + vote + cost-gated harvest

Configuration: environment variables (see config.example.env).
Nothing personal is baked into this file: wallet, NFT id, contract
addresses, RPC endpoints, key file and log path all come from the
environment. The key file is a JSON {"address": ..., "private_key":
...} loaded only in --execute mode and never printed.

Dependencies: requests, eth-utils, eth-account.
"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from eth_utils import keccak

# ---------------------------------------------------------------- config
# Every deployment-specific value comes from the environment. The
# zero-address / empty defaults are placeholders: a dry-run against
# them fails loudly on the first read instead of touching anything
# real. See config.example.env for the full list.
def _addr(name):
    return os.environ.get(name, "0x0000000000000000000000000000000000000000")


def _rpcs():
    raw = os.environ.get("RPC_URLS", "")
    urls = [u.strip() for u in raw.split(",") if u.strip()]
    # Public Base RPCs as a convenience default; set RPC_URLS for
    # your chain / your own endpoints.
    return urls or ["https://base-rpc.publicnode.com",
                    "https://mainnet.base.org"]


RPCS = _rpcs()
CHAIN = int(os.environ.get("CHAIN_ID", "8453"))          # default: Base
WALLET = _addr("WALLET_ADDRESS")                          # veNFT owner
MAIN = _addr("MAIN_WALLET_ADDRESS")                       # harvest destination
VOTER = _addr("VOTER_ADDRESS")
VE = _addr("VE_ADDRESS")
DISTRIBUTOR = _addr("REWARDS_DISTRIBUTOR_ADDRESS")
USDC = _addr("USDC_ADDRESS")
WETH = os.environ.get("WETH_ADDRESS",
                      "0x4200000000000000000000000000000000000006")
TOKEN_ID = int(os.environ.get("VE_TOKEN_ID", "0"))
KEY_FILE = os.environ.get("KEY_FILE", "./wallet.json")
LOG = os.environ.get("LOG_FILE", "./ve-vote-claim-log.jsonl")
DEX_CHAIN = os.environ.get("DEXSCREENER_CHAIN", "base")
KYBER_API_BASE = os.environ.get(
    "KYBER_API_BASE", "https://aggregator-api.kyberswap.com/base/api/v1")
KYBER_CLIENT_ID = os.environ.get("KYBER_CLIENT_ID", "ve-vote-claim-cycle")
GATE_MULTIPLE = float(os.environ.get("HARVEST_GATE_MULTIPLE", "5"))
GATE_FLOOR_USD = float(os.environ.get("HARVEST_GATE_FLOOR_USD", "1"))
WAD = 10**18


def harvest_gate(gas_usd, est_more_usd):
    """The cost gate: harvest only when the claimed value is at least
    max(GATE_MULTIPLE x total gas, GATE_FLOOR_USD). est_more_usd is
    the estimated cost of the remaining harvest steps (swaps + the
    final send), counted before deciding."""
    return max(GATE_MULTIPLE * (gas_usd + est_more_usd), GATE_FLOOR_USD)


# ---------------------------------------------------------------- RPC layer
import requests as _requests
import threading
_tls = threading.local()  # one pooled session per thread; batches run 10-wide


def _session():
    s = getattr(_tls, "s", None)
    if s is None:
        s = _requests.Session(); _tls.s = s
    return s


def _post(url, payload):
    r = _session().post(url, data=payload,
                        headers={"Content-Type": "application/json"},
                        timeout=45)
    r.raise_for_status()
    return r.json()


def rpc(method, params):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params})
    last = None
    for url in RPCS:
        for _ in range(2):
            try:
                r = _post(url, payload)
                if "error" in r:
                    raise RuntimeError(str(r["error"]))
                return r["result"]
            except Exception as e:
                last = e; time.sleep(1)
    raise RuntimeError(f"all RPCs failed: {last}")


def _batch_chunk(arg):
    start, chunk = arg
    payload = json.dumps([{"jsonrpc": "2.0", "id": i, "method": "eth_call",
                           "params": [{"to": to, "data": data}, "latest"]}
                          for i, (to, data) in enumerate(chunk)])
    for url in (RPCS[start % len(RPCS)], RPCS[(start + 1) % len(RPCS)]):
        for _ in range(2):
            try:
                rs = _post(url, payload)
                if isinstance(rs, list):
                    return start, {r["id"]: r.get("result") for r in rs
                                   if isinstance(r, dict)}
            except Exception:
                time.sleep(0.5)
    return start, {}


def batch_calls(calls):
    """calls: list of (to, data). Returns list of hex results or None
    (revert/dropped)."""
    results = [None] * len(calls)
    if not calls:
        return results
    chunks = [(s, calls[s:s + 50]) for s in range(0, len(calls), 50)]
    with ThreadPoolExecutor(max_workers=10) as ex:
        for start, got in ex.map(_batch_chunk, chunks):
            for i, res in got.items():
                if res is not None:
                    results[start + i] = res
    missing = [i for i, r in enumerate(results) if r is None]
    if missing:  # one retry round in smaller batches (a revert stays None)
        sub = [calls[i] for i in missing]
        chunks2 = [(s, sub[s:s + 25]) for s in range(0, len(sub), 25)]
        with ThreadPoolExecutor(max_workers=10) as ex:
            for start, got in ex.map(_batch_chunk, chunks2):
                for i, res in got.items():
                    if res is not None:
                        results[missing[start + i]] = res
    return results


# ---------------------------------------------------------------- ABI helpers
def sel(sig): return "0x" + keccak(text=sig)[:4].hex()
def enc_addr(a): return a[2:].lower().rjust(64, "0")
def enc_u256(n): return hex(n)[2:].rjust(64, "0")


def enc_addr_arr(addrs):
    out = enc_u256(len(addrs))
    for a in addrs:
        out += enc_addr(a)
    return out


def enc_u256_arr(nums):
    out = enc_u256(len(nums))
    for n in nums:
        out += enc_u256(n)
    return out


def enc_addr_arr2(rows):
    """address[][] — head offsets then tails."""
    heads, tails, off = "", "", 32 * len(rows)
    for row in rows:
        heads += enc_u256(off)
        t = enc_addr_arr(row)
        tails += t
        off += (len(t) // 2)
    return enc_u256(len(rows)) + heads + tails


def call(to, data, frm=None, value=0):
    tx = {"to": to, "data": data}
    if frm:
        tx["from"] = frm
    if value:
        tx["value"] = hex(value)
    return rpc("eth_call", [tx, "latest"])


def u256(h): return int(h, 16) if h and h not in ("0x",) else 0


def addr_of(h):
    return "0x" + h[-40:] if h and h != "0x" and int(h, 16) != 0 else None


def bal(tok, who=None):
    return u256(call(tok, sel("balanceOf(address)") + enc_addr(who or WALLET)))


def allow(tok, spender):
    return u256(call(tok, sel("allowance(address,address)")
                     + enc_addr(WALLET) + enc_addr(spender)))


def token_meta(tokens):
    """symbol + decimals for a list of tokens, batched."""
    calls = []
    for t in tokens:
        calls.append((t, sel("symbol()")))
        calls.append((t, sel("decimals()")))
    rs = batch_calls(calls)
    meta = {}
    for i, t in enumerate(tokens):
        sym = None
        h = rs[2 * i]
        if h and h != "0x":
            try:
                b = bytes.fromhex(h[2:])
                ln = int.from_bytes(b[32:64], "big")
                sym = b[64:64 + ln].decode("utf-8", "replace")
            except Exception:
                try:
                    sym = bytes.fromhex(h[2:]).rstrip(b"\x00").decode(
                        "utf-8", "replace")
                except Exception:
                    sym = None
        dec = u256(rs[2 * i + 1]) if rs[2 * i + 1] else 18
        meta[t.lower()] = {"symbol": sym or t[:8],
                           "decimals": dec if 0 < dec <= 36 else 18}
    return meta


def prices(tokens):
    """USD prices via DexScreener (best pair by liquidity on
    DEX_CHAIN). USDC = 1."""
    out = {USDC.lower(): 1.0}
    todo = [t for t in tokens if t.lower() not in out]
    for i in range(0, len(todo), 30):
        chunk = todo[i:i + 30]
        url = "https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk)
        try:
            r = json.loads(subprocess.run(
                ["curl", "-s", "-m", "30", url],
                capture_output=True, text=True).stdout)
        except Exception:
            continue
        best = {}
        for p in r.get("pairs") or []:
            if p.get("chainId") != DEX_CHAIN:
                continue
            bt = (p.get("baseToken") or {}).get("address", "").lower()
            if bt not in [c.lower() for c in chunk]:
                continue
            liq = ((p.get("liquidity") or {}).get("usd") or 0)
            if bt not in best or liq > best[bt][0]:
                best[bt] = (liq, float(p.get("priceUsd") or 0))
        for a, (_, px) in best.items():
            if px > 0:
                out[a] = px
        time.sleep(0.3)
    return out


# ---------------------------------------------------------------- ranking
def rank_pools():
    epoch = u256(call(VOTER, sel("_epochTimestamp()")))
    n = u256(call(VOTER, sel("length()")))
    pools = [addr_of(h) for h in batch_calls(
        [(VOTER, sel("pools(uint256)") + enc_u256(i)) for i in range(n)])]
    gauges = [addr_of(h) for h in batch_calls(
        [(VOTER, sel("gauges(address)") + enc_addr(p)) for p in pools])]
    alive = [u256(h) == 1 for h in batch_calls(
        [(VOTER, sel("isAlive(address)") + enc_addr(g)) if g
         else (VOTER, sel("isAlive(address)") + enc_addr("0x" + "0" * 40))
         for g in gauges])]
    live = [(p, g) for p, g, a in zip(pools, gauges, alive) if g and a]
    eb = [addr_of(h) for h in batch_calls(
        [(VOTER, sel("external_bribes(address)") + enc_addr(g))
         for _, g in live])]
    ib = [addr_of(h) for h in batch_calls(
        [(VOTER, sel("internal_bribes(address)") + enc_addr(g))
         for _, g in live])]
    wts = [u256(h) for h in batch_calls(
        [(VOTER, sel("weights(address)") + enc_addr(p)) for p, _ in live])]
    bribes = []  # (pool, gauge, ext, int, weight)
    for (p, g), e, i2, w in zip(live, eb, ib, wts):
        bribes.append({"pool": p, "gauge": g, "ext": e, "int": i2,
                       "weight": w})
    # reward tokens per bribe
    all_bribes = [b["ext"] for b in bribes if b["ext"]] \
        + [b["int"] for b in bribes if b["int"]]
    lens = [u256(h) for h in batch_calls(
        [(b, sel("rewardsListLength()")) for b in all_bribes])]
    tok_calls, tok_index = [], []
    for b, ln in zip(all_bribes, lens):
        for i in range(ln):
            tok_calls.append((b, sel("rewardTokens(uint256)") + enc_u256(i)))
            tok_index.append(b)
    tok_rs = batch_calls(tok_calls)
    bribe_tokens = {}
    for b, h in zip(tok_index, tok_rs):
        t = addr_of(h)
        if t:
            bribe_tokens.setdefault(b, []).append(t)
    # rewardsPerEpoch for current epoch
    rd_calls, rd_keys = [], []
    for b, toks in bribe_tokens.items():
        for t in toks:
            rd_calls.append((b, sel("rewardData(address,uint256)")
                             + enc_addr(t) + enc_u256(epoch)))
            rd_keys.append((b, t))
    rd_rs = batch_calls(rd_calls)
    epoch_amounts = {}
    for (b, t), h in zip(rd_keys, rd_rs):
        if h and h != "0x":
            words = [int(h[2 + 64 * i: 2 + 64 * (i + 1)] or "0", 16)
                     for i in range(3)]
            if words[1] > 0:
                epoch_amounts[(b, t.lower())] = words[1]
    all_tokens = list({t for (_, t) in epoch_amounts.keys()})
    meta = token_meta(all_tokens)
    px = prices(all_tokens + [WETH])
    for b in bribes:
        total_usd, detail = 0.0, []
        for kind in ("ext", "int"):
            bc = b[kind]
            if not bc:
                continue
            for t in bribe_tokens.get(bc, []):
                amt = epoch_amounts.get((bc, t.lower()), 0)
                if amt <= 0:
                    continue
                m = meta[t.lower()]
                human = amt / (10 ** m["decimals"])
                usd = human * px.get(t.lower(), 0.0)
                total_usd += usd
                detail.append({"kind": kind, "token": t,
                               "symbol": m["symbol"], "amount": human,
                               "usd": usd, "priced": t.lower() in px})
        b["incentive_usd"] = total_usd
        b["detail"] = detail
    # our weight: at epoch start; if 0 (lock created mid-epoch), project
    w_epoch = u256(call(VE, sel("getPastVotes(address,uint256)")
                        + enc_addr(WALLET) + enc_u256(epoch)))
    w_proj = w_epoch
    if w_epoch == 0:
        w_proj = u256(call(VE, sel("getPastVotes(address,uint256)")
                           + enc_addr(WALLET)
                           + enc_u256(int(time.time()) - 120)))
    for b in bribes:
        denom = b["weight"] + w_proj
        b["expected_usd"] = b["incentive_usd"] * (w_proj / denom) \
            if denom > 0 and w_proj > 0 else 0.0
        b["per_unit"] = (b["incentive_usd"] / (b["weight"] / WAD)) \
            if b["weight"] > 0 else None
    bribes.sort(key=lambda b: b["expected_usd"], reverse=True)
    return {"epoch": epoch, "pools_total": n, "pools_live": len(bribes),
            "weight_at_epoch_start": w_epoch,
            "weight_projected": w_proj,
            "eth_usd": px.get(WETH.lower(), 0.0), "ranking": bribes}


def claimable():
    """Claimable bribes/fees for the configured NFT from the pools we
    voted for, plus the rebase distributor. Read-only."""
    n = u256(call(VOTER, sel("poolVoteLength(address)") + enc_addr(WALLET)))
    pools = [addr_of(h) for h in batch_calls(
        [(VOTER, sel("poolVote(address,uint256)") + enc_addr(WALLET)
          + enc_u256(i)) for i in range(n)])] if n else []
    out = {"voted_pools": pools, "bribes": [], "fees": [], "rebase_raw": 0}
    if pools:
        gauges = [addr_of(h) for h in batch_calls(
            [(VOTER, sel("gauges(address)") + enc_addr(p)) for p in pools])]
        for kind, getter, key in (("ext", "external_bribes(address)", "bribes"),
                                  ("int", "internal_bribes(address)", "fees")):
            bcs = [addr_of(h) for h in batch_calls(
                [(VOTER, sel(getter) + enc_addr(g)) for g in gauges])]
            lens = [u256(h) for h in batch_calls(
                [(b, sel("rewardsListLength()")) for b in bcs if b])]
            calls, keys = [], []
            valid = [b for b in bcs if b]
            for b, ln in zip(valid, lens):
                for i in range(ln):
                    calls.append((b, sel("rewardTokens(uint256)")
                                  + enc_u256(i)))
                    keys.append(b)
            rs = batch_calls(calls)
            bt = {}
            for b, h in zip(keys, rs):
                t = addr_of(h)
                if t:
                    bt.setdefault(b, []).append(t)
            ecalls, ekeys = [], []
            for b, toks in bt.items():
                for t in toks:
                    ecalls.append((b, sel("earned(uint256,address)")
                                   + enc_u256(TOKEN_ID) + enc_addr(t)))
                    ekeys.append((b, t))
            ers = batch_calls(ecalls)
            for b in valid:
                toks = [t for t in bt.get(b, [])]
                amounts = {}
                for (bb, t), h in zip(ekeys, ers):
                    if bb == b and u256(h) > 0:
                        amounts[t] = u256(h)
                if amounts:
                    out[key].append({"bribe": b, "amounts": amounts})
    reb = u256(call(DISTRIBUTOR, sel("claimable(uint256)")
                    + enc_u256(TOKEN_ID)))
    out["rebase_raw"] = reb
    return out


# ---------------------------------------------------------------- sending
def load_key():
    with open(KEY_FILE) as f:
        d = json.load(f)
    assert d["address"].lower() == WALLET.lower(), \
        "key file address does not match WALLET_ADDRESS"
    return d["private_key"]


def send(to, data, value=0, label="tx"):
    from eth_account import Account
    call(to, data, frm=WALLET, value=value)  # simulate; raises on revert
    nonce = u256(rpc("eth_getTransactionCount", [WALLET, "pending"]))
    gas_price = u256(rpc("eth_gasPrice", []))
    est = u256(rpc("eth_estimateGas", [{"from": WALLET, "to": to,
                                        "data": data, "value": hex(value)}]))
    gas = int(est * 1.3) + 3000
    eth = u256(rpc("eth_getBalance", [WALLET, "latest"]))
    cost = gas * (gas_price * 12 // 10)
    if eth < cost + value:
        raise RuntimeError(
            f"{label}: ETH too low ({eth/1e18:.6f}) for gas (~{cost/1e18:.6f})")
    tx = {"to": to, "value": value, "gas": gas,
          "gasPrice": gas_price * 12 // 10,
          "nonce": nonce, "chainId": CHAIN, "data": data}
    signed = Account.sign_transaction(tx, load_key())
    recovered = Account.recover_transaction(
        "0x" + signed.raw_transaction.hex())
    assert recovered.lower() == WALLET.lower(), \
        f"{label}: signature recovery mismatch"
    txhash = rpc("eth_sendRawTransaction",
                 ["0x" + signed.raw_transaction.hex()])
    print(f"  {label}: broadcast {txhash} (gas limit {gas}, est {est})",
          flush=True)
    for _ in range(40):
        time.sleep(3)
        rcpt = rpc("eth_getTransactionReceipt", [txhash])
        if rcpt:
            status = int(rcpt["status"], 16)
            if status != 1:
                raise RuntimeError(f"{label} reverted on-chain: {txhash}")
            return {"hash": txhash,
                    "gas_used": int(rcpt["gasUsed"], 16),
                    "gas_price": int(rcpt.get(
                        "effectiveGasPrice", hex(gas_price * 12 // 10)), 16),
                    "block": int(rcpt["blockNumber"], 16)}
    raise RuntimeError(f"{label}: no receipt after 120s: {txhash}")


def kyber_route(token_in, token_out, amount_in):
    url = (f"{KYBER_API_BASE}/routes?tokenIn={token_in}"
           f"&tokenOut={token_out}&amountIn={amount_in}")
    out = subprocess.run(["curl", "-s", "-m", "30", url,
                          "-H", f"X-Client-Id: {KYBER_CLIENT_ID}"],
                         capture_output=True, text=True).stdout
    return json.loads(out)


def kyber_build(route_summary):
    body = json.dumps({"routeSummary": route_summary, "sender": WALLET,
                       "recipient": WALLET, "slippageTolerance": 150,
                       "deadline": int(time.time()) + 900,
                       "source": KYBER_CLIENT_ID})
    out = subprocess.run(["curl", "-s", "-m", "30", "-X", "POST",
                          f"{KYBER_API_BASE}/route/build",
                          "-H", "Content-Type: application/json",
                          "-H", f"X-Client-Id: {KYBER_CLIENT_ID}",
                          "-d", body], capture_output=True, text=True).stdout
    return json.loads(out)


def log_run(record):
    record["ts"] = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime())
    with open(LOG, "a") as f:
        f.write(json.dumps(record) + "\n")


# ---------------------------------------------------------------- main flows
def fmt_ranking(r, topn=15):
    lines = [f"Epoch start (UTC ts): {r['epoch']} | pools: {r['pools_live']} live of {r['pools_total']} | "
             f"our weight at epoch start: {r['weight_at_epoch_start']/WAD:,.2f} | projected current weight: {r['weight_projected']/WAD:,.2f}"]
    lines.append(f"{'#':>3} {'pool':<44} {'votes':>14} {'incentive$':>11} {'$/1k votes':>11} {'our expected $':>14}")
    for i, b in enumerate(r["ranking"][:topn], 1):
        pu = f"{b['per_unit']*1000:,.4f}" if b["per_unit"] is not None else "n/a (0 votes)"
        lines.append(f"{i:>3} {b['pool']:<44} {b['weight']/WAD:>14,.0f} {b['incentive_usd']:>11,.2f} {pu:>11} {b['expected_usd']:>14,.2f}")
        for d in b["detail"]:
            lines.append(f"      [{d['kind']}] {d['symbol']} {d['amount']:,.4f} = ${d['usd']:,.2f}" + ("" if d["priced"] else " (UNPRICED)"))
    return "\n".join(lines)


def dry_run():
    r = rank_pools()
    print(fmt_ranking(r))
    c = claimable()
    meta = token_meta([t for grp in (c["bribes"], c["fees"])
                       for e in grp for t in e["amounts"]])
    print("\nClaimable now:")
    any_claim = False
    for grp, name in ((c["bribes"], "bribes"), (c["fees"], "fees")):
        for e in grp:
            for t, amt in e["amounts"].items():
                m = meta[t.lower()]
                print(f"  {name} via {e['bribe']}: {amt/(10**m['decimals']):,.6f} {m['symbol']} ({t})")
                any_claim = True
    ve_token = addr_of(call(VE, sel("token()")))
    print(f"  rebase (RewardsDistributor): {c['rebase_raw']/WAD:,.6f} ve-token ({ve_token})")
    if not any_claim and c["rebase_raw"] == 0:
        print("  (nothing claimable — expected before the first voted epoch completes)")
    top = r["ranking"][0] if r["ranking"] else None
    log_run({"mode": "dry-run", "epoch": r["epoch"],
             "top_pool": top["pool"] if top else None,
             "top_expected_usd": top["expected_usd"] if top else 0,
             "weight_at_epoch_start": r["weight_at_epoch_start"] / WAD,
             "weight_projected": r["weight_projected"] / WAD})
    return r, c


def execute():
    r = rank_pools()
    c = claimable()
    report = {"mode": "execute", "epoch": r["epoch"], "txs": {}, "gas_eth": 0.0}
    eth_usd = r["eth_usd"]

    def spent(rc):
        g = rc["gas_used"] * rc["gas_price"] / WAD
        report["gas_eth"] += g
        return g

    # ---- 1) claims first (poolVote list still holds last epoch's votes)
    claimed_tokens = {}
    for grp, fn in ((c["bribes"], "claimBribes(address[],address[][],uint256)"),
                    (c["fees"], "claimFees(address[],address[][],uint256)")):
        if not grp:
            continue
        bribes = [e["bribe"] for e in grp]
        toks = [[t for t in e["amounts"]] for e in grp]
        # encode manually: head = [off_bribes, off_tokens, tokenId]
        bribes_enc = enc_addr_arr(bribes)
        toks_enc = enc_addr_arr2(toks)
        data = (sel(fn) + enc_u256(96)
                + enc_u256(96 + len(bribes_enc) // 2) + enc_u256(TOKEN_ID)
                + bribes_enc + toks_enc)
        before = {t: bal(t) for e in grp for t in e["amounts"]}
        rc = send(VOTER, data,
                  label=f"Voter.{fn.split('(')[0]} ({len(bribes)} bribes)")
        spent(rc); report["txs"][fn.split("(")[0]] = rc["hash"]
        for t, b0 in before.items():
            d = bal(t) - b0
            if d > 0:
                claimed_tokens[t] = claimed_tokens.get(t, 0) + d
    if c["rebase_raw"] > 0:
        ve_token = addr_of(call(VE, sel("token()")))
        b0 = bal(ve_token)
        rc = send(DISTRIBUTOR, sel("claim(uint256)") + enc_u256(TOKEN_ID),
                  label="RewardsDistributor.claim (rebase)")
        spent(rc); report["txs"]["rebase_claim"] = rc["hash"]
        d = bal(ve_token) - b0
        if d > 0:
            claimed_tokens[ve_token] = claimed_tokens.get(ve_token, 0) + d
    # ---- 2) vote full weight to top pool
    top = r["ranking"][0] if r["ranking"] else None
    w_epoch = r["weight_at_epoch_start"]
    if top is None or top["incentive_usd"] <= 0:
        report["vote"] = "skipped — no pool carries incentives this epoch"
    elif w_epoch == 0:
        report["vote"] = ("skipped — getPastVotes at this epoch's start is 0 "
                          "(lock created after the epoch began); first votable epoch is the next one")
    else:
        vdata = (sel("vote(address[],uint256[])") + enc_u256(64)
                 + enc_u256(64 + len(enc_addr_arr([top["pool"]])) // 2)
                 + enc_addr_arr([top["pool"]]) + enc_u256_arr([1]))
        rc = send(VOTER, vdata, label=f"Voter.vote -> {top['pool']}")
        spent(rc); report["txs"]["vote"] = rc["hash"]
        got = u256(call(VOTER, sel("votes(address,address)")
                        + enc_addr(WALLET) + enc_addr(top["pool"])))
        report["vote"] = {"pool": top["pool"], "weight_voted": got / WAD,
                          "expected_usd_at_vote_time": top["expected_usd"]}
        assert got > 0, "vote read-back shows 0 weight — investigate"
    # ---- 3) cost-gated harvest
    report["claimed"] = {}
    total_usd = 0.0
    if claimed_tokens:
        toks = list(claimed_tokens.keys())
        meta = token_meta(toks)
        px = prices(toks + [WETH])
        eth_usd = px.get(WETH.lower(), eth_usd)
        for t, amt in claimed_tokens.items():
            m = meta[t.lower()]
            usd = amt / (10 ** m["decimals"]) * px.get(t.lower(), 0.0)
            total_usd += usd
            report["claimed"][m["symbol"]] = {
                "token": t, "amount": amt / (10 ** m["decimals"]), "usd": usd}
    gas_usd = report["gas_eth"] * eth_usd
    # estimated remaining cost: one swap per non-USDC token + one USDC
    # send (a few cents on an L2; scale the estimate to your chain)
    est_more_usd = 0.05 * max(1, len([t for t in claimed_tokens
                                      if t.lower() != USDC.lower()]) + 1)
    gate = harvest_gate(gas_usd, est_more_usd)
    if claimed_tokens and total_usd >= gate:
        usdc_before_main = bal(USDC, MAIN)
        for t, amt in list(claimed_tokens.items()):
            if t.lower() == USDC.lower():
                continue
            m = token_meta([t])[t.lower()]
            if amt / (10 ** m["decimals"]) * prices([t]).get(t.lower(), 0.0) < 0.50:
                continue  # dust token: leave it, not worth a swap
            route = None
            for attempt in range(3):
                if attempt:
                    time.sleep(70)  # aggregator rate limit on shared IPs
                rr = kyber_route(t, USDC, amt)
                cand = (rr.get("data") or {}).get("routeSummary") or {}
                if int(cand.get("amountOut") or 0) > 0:
                    route = cand; break
            if not route:
                report.setdefault("harvest_notes", []).append(
                    f"no aggregator route for {m['symbol']} — left in wallet")
                continue
            bd = kyber_build(route).get("data") or {}
            if not (bd.get("routerAddress") and bd.get("data")):
                report.setdefault("harvest_notes", []).append(
                    f"aggregator build failed for {m['symbol']} — left in wallet")
                continue
            if allow(t, bd["routerAddress"]) < amt:
                rc = send(t, sel("approve(address,uint256)")
                          + enc_addr(bd["routerAddress"]) + enc_u256(amt),
                          label=f"approve {m['symbol']}->aggregator")
                spent(rc)
            rc = send(bd["routerAddress"], bd["data"],
                      label=f"swap {m['symbol']}->USDC")
            spent(rc)
        usdc_bal = bal(USDC)
        if usdc_bal > 0:
            rc = send(USDC, sel("transfer(address,uint256)")
                      + enc_addr(MAIN) + enc_u256(usdc_bal),
                      label="send USDC -> main wallet")
            spent(rc); report["txs"]["usdc_to_main"] = rc["hash"]
            delta = bal(USDC, MAIN) - usdc_before_main
            report["harvest"] = {"usdc_sent": delta / 1e6,
                                 "verified_main_delta": delta == usdc_bal}
            assert delta == usdc_bal, "main wallet USDC delta mismatch"
    elif claimed_tokens:
        report["harvest"] = {"held": total_usd, "gate": gate,
                             "note": "claimed value not comfortably above total gas — tokens held to accumulate"}
    report["claimed_usd_total"] = total_usd
    report["gas_usd"] = report["gas_eth"] * eth_usd
    log_run(report)
    print(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    if "--execute" in sys.argv:
        execute()
    else:
        dry_run()
