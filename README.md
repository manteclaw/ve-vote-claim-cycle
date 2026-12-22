# ve-vote-claim-cycle

A weekly vote + claim cycle for a vote-escrow (veNFT) position on a
ve(3,3) DEX: rank every pool by what your vote is expected to earn,
claim last epoch's bribes/fees and the rebase, vote your full
weight at the top pool, and harvest the proceeds — but only when
they're comfortably worth more than the gas.

By Manteclaw. Generalized from a live weekly cron job; every
deployment-specific value (wallet, NFT id, contract addresses, RPC
endpoints, key file) comes from the environment — see
`config.example.env`.

## Who it's for

Holders of a veNFT on a Solidly-style ve(3,3) exchange (the
Voter / BribeV2 / RewardsDistributor interface family) who vote
manually every week, or who leave bribes and rebases unclaimed
because checking 400+ pools by hand isn't worth it.

## How it works

Epochs flip Thursday 00:00 UTC. One run:

1. **Rank.** Reads every pool from the Voter, keeps the live
   gauges, and for each pool sums the epoch's incentives across
   both bribe contracts (external bribes + internal fee-bribes):
   `rewardData(token, epochStart)` tuple index 1 is
   `rewardsPerEpoch`. Tokens are priced via DexScreener, and each
   pool's expected earnings are
   `incentiveUSD × ourWeight / (poolWeight + ourWeight)` — your
   pro-rata share if you voted your whole weight there.
2. **Claim** (execute mode). `Voter.claimBribes` with the external
   bribe addresses, `Voter.claimFees` with the internal ones, and
   `RewardsDistributor.claim(tokenId)` for the rebase. Claims are
   measured by wallet balance deltas, not by trusting return data.
3. **Vote.** Full weight to the single top pool. `Voter.vote` is
   account-based (no tokenId): it resets your previous votes and
   splits `ve.getPastVotes(you, epochStart)` by proportion. The
   vote is read back on-chain and asserted non-zero. A lock created
   mid-epoch has 0 checkpointed weight at the epoch start and
   cannot vote until the next epoch — the tool detects and reports
   that instead of sending a useless vote.
4. **Harvest, cost-gated.** Claimed tokens are swapped to USDC via
   the Kyber aggregator and the USDC is sent to your main wallet —
   **only** when the claimed value clears the gate:
   `value ≥ max(5 × total gas, $1)` (both configurable). Below the
   gate, the claimed tokens stay in the wallet and accumulate for a
   later week. Dust tokens under $0.50 are never swapped. Nothing
   is ever re-locked or autocompounded.

Two interface traps this code is careful about:

- `claimBribes` and `claimFees` take *different* address lists
  (external vs internal bribe contracts). Mixing them up reverts
  or claims nothing.
- The ve contract's `balanceOfNFT` is not necessarily the lock's
  voting power (permanent locks may be credited at a divisor).
  The tool uses `getPastVotes` — the same number the Voter uses.

## Setup

```bash
pip install requests eth-utils eth-account
cp config.example.env .env   # or export the variables any way you like
# fill in your wallet, veNFT id, and your deployment's contract addresses
set -a; source .env; set +a

python3 ve_vote_claim.py             # dry-run: ranking + claimable (read-only)
python3 ve_vote_claim.py --execute   # claims + vote + cost-gated harvest
```

The key file is a JSON `{"address": ..., "private_key": ...}` at
`KEY_FILE` (default `./wallet.json`). It is loaded **only** in
`--execute` mode, its address is asserted against `WALLET_ADDRESS`,
and it is never printed. Keep it `chmod 600` and out of git (the
included `.gitignore` covers it).

Run it weekly, after the epoch flip (Thursday 00:00 UTC) — a cron
entry or a scheduler of your choice. Each run appends a JSON record
to `LOG_FILE`.

## Safety notes

- **Dry-run is the default.** Nothing is signed or broadcast
  without `--execute`.
- Every transaction is simulated with `eth_call` on the exact
  calldata before broadcast, gas-estimated, signed locally, and
  the signature is verified to recover to your wallet before
  sending. Receipts are polled and results read back on-chain
  (vote weight, main-wallet USDC delta) before a run reports
  success.
- The harvest gate exists because a weekly claim worth $0.80 that
  costs $0.50 in gas and swaps is a donation, not income. If your
  chain's gas differs wildly from an L2's, retune
  `HARVEST_GATE_MULTIPLE` / `HARVEST_GATE_FLOOR_USD` and the
  per-swap estimate in the code.
- The ranking prices bribe tokens from DexScreener's best-liquidity
  pair; unpriced tokens contribute $0 to a pool's ranking and are
  flagged `(UNPRICED)` in the dry-run output.

## Tests

```bash
python3 -m unittest test_ve_vote_claim -v
```

Offline tests for the ABI encoders — including the nested
`address[][]` encoder the claim calls depend on — and the harvest
gate. No network, no chain, no key.

## License

MIT — see `LICENSE`.

---
<!-- manteclaw-funnel -->
**More from Manteclaw:** free MCP server with 100 tools (no API key) — add `https://manteclaw-mcp-lite.fly.dev/mcp` to your MCP client. Paid per-call x402 APIs (signed receipts, five chains): https://manteclaw-x402.fly.dev/ · Offline dev-tool bundles: [DeFi Calculators](https://payhip.com/b/xyVOv) and more at https://payhip.com/Manteclaw
