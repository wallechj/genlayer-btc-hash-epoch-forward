# BTCHashEpochForward — Dual-Source Bitcoin L1 Difficulty Oracle & Bilateral Linear Collar Desk on GenLayer

**BTCHashEpochForward** is a two-contract Bitcoin L1 mining-difficulty derivative primitive (`BTCEpochOracle` + `HashrateCollarDesk`) built for GenLayer. It cross-verifies confirmed Bitcoin mainnet block headers across two independent infrastructure providers (**Blockstream Esplora** and **BlockCypher Mainnet API**), derives exact integer-scaled mining difficulty directly from compact `nBits`, and settles **bilateral symmetric-collateral linear collar forwards** between miners (SHORT) and hashpower hedgers (LONG).

## Two-Contract Architecture

1. **`contracts/btc_epoch_oracle.py` (`BTCEpochOracle`)**:
   - **Monotonic Fresh Tip Tracking (`refresh_chain_tip`)**: Queries live Bitcoin tip height from Blockstream Esplora under `gl.eq_principle.strict_eq`, storing monotonic `last_verified_tip_height` and `last_tip_updated_at_epoch` (trusted chain time).
   - **Dual-Provider Cryptographic Cross-Verification (`seal_epoch_target`)**:
     - Enforces `tip_height >= target_height + min_confirmations` (remains retryable `PENDING` until confirmation depth is met).
     - Fetches block `target_height` independently from **Blockstream Esplora** (`/block-height/{H}` + `/block/{hash}`) and **BlockCypher** (`/v1/btc/main/blocks/{H}`).
     - Requires exact equality across both providers on `block_hash`, `height`, compact `bits`, `timestamp`, and `size`. Any discrepancy fails closed as `SOURCE_DISAGREEMENT`; any API/parse error fails closed as `ORACLE_UNAVAILABLE`.
     - Computes exact pure-integer difficulty in Trillions × 10⁶ directly from compact `nBits` (`(BTC_MAX_TARGET * 1_000_000) // (target * 10**12)` — zero floating-point drift across validators).

2. **`contracts/hashrate_collar_desk.py` (`HashrateCollarDesk`)**:
   - **Fresh-Tip Anti-Retroactive Guard**: Both `open_offer` and `accept_offer` verify that `BTCEpochOracle`'s tip snapshot is fresh (`<= 3600s` under trusted chain time) and that `target_height >= tip_height + 6`, blocking retroactive or near-tip sniping.
   - **Bilateral Linear Collar Settlement (`[floor, strike, cap]`)**:
     - Maker posts `LONG` or `SHORT` offer locking `collateral_wei`; distinct Taker matches exact `collateral_wei` (`accept_offer`); self-matching is blocked; unmatched offers can be cancelled by Maker (`cancel_offer`) or cleanly expired at maturity.
     - `settle_forward` computes exact piecewise-linear payoff conserving `long_payout_wei + short_payout_wei == 2 * collateral_wei`.
     - `ORACLE_UNAVAILABLE` / `SOURCE_DISAGREEMENT` executes a safe no-fault 100% collateral refund to both counterparties.
   - Pull-payment `withdraw()` via `@gl.evm.contract_interface class _Wallet` (`emit_transfer`) and `get_accounting_invariant()`.

## Live Deployment (GenLayer StudioNet · Chain ID 61999)

- **BTCEpochOracle**: `0x4ee47D4d6371c2C2A698745Df0DA97Caf7cAB148` ([Explorer](https://explorer-studio.genlayer.com/address/0x4ee47D4d6371c2C2A698745Df0DA97Caf7cAB148))
- **HashrateCollarDesk**: `0xfa06D634ff1202B0096a3690bE403897E1dC725D` ([Explorer](https://explorer-studio.genlayer.com/address/0xfa06D634ff1202B0096a3690bE403897E1dC725D))

### Verified Live StudioNet Execution (14/14 `MAJORITY_AGREE`)
- **Deployments & Live Tip**: Deployed `BTCEpochOracle` (`0x7ca4e8a3...`) and `HashrateCollarDesk` (`0x44ca3f9c...`); refreshed live Bitcoin tip height to `#980096` (`0x4bf86bcd...`).
- **Dual-Source Block Verification (`BTC-0001`, Block `#880000`)**: Past-height `open_offer` strictly rejected (`0x3fc39081...`, `ERROR`); live Blockstream + BlockCypher consensus verified exact header match & difficulty `110,451,907` (`110.451907 T`, `0x18ae80f6...`, `VERIFIED`).
- **Future Difficulty Epoch Collar (`BTC-0002`, Block `#982112` / `FWD-0001`)**: Maker opened `LONG` collar (`0.50 GEN`, `0x22cf2520...`), self-match rejected (`0xc7cc93f5...`, `ERROR`), Taker matched `SHORT` (`0.50 GEN`, `0xca58e078...`), premature `settle_forward` rejected (`0x2659c70b...`, `ERROR`).
- **Cancel & Pull-Payment Withdraw (`FWD-0002`)**: Opened (`0x1f63c531...`), cancelled (`0x18d534b0...`), withdrew `0.25 GEN` (`0xac6b51ef...`).
- **Final Invariant**: `invariant_balanced: true` (`1.25 GEN` deposited = `0.25 GEN` withdrawn + `1.00 GEN` locked).

## Local Regression Tests

```bash
python3 tests/test_btc_hash_epoch_forward.py   # 6/6 tests passing
```

## License
MIT
